"""SIGKILL a real worker at controlled boundaries against disposable PostgreSQL."""

import json
import os
import selectors
import signal
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import NamedTuple
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import psycopg
from cryptography.exceptions import InvalidTag

from app.core.field_encryption import decrypt_field, encrypt_field
from scripts.migrate import apply_migrations

# The subprocess must take the normal worker configuration path, not pytest's DSN path.
if __name__ != "__main__":
    import pytest

_API_DIR = Path(__file__).resolve().parents[1]
_FIRST_CHAT, _TARGET_CHAT, _CONTENDER_CHAT = 101, 102, 103
_BOT_TOKEN = "synthetic-crash-bot-token"
_IPC_TIMEOUT = 10
_CHILD_PAUSE = 4 * _IPC_TIMEOUT


class _State(NamedTuple):
    processed: bool
    message_id: int | None
    retries: int
    error: str | None


_PENDING = _State(False, None, 0, None)


def _payload(chat: int) -> dict[str, int | str]:
    return {"telegram_chat_id": chat, "message_text": f"synthetic-private-outbox-text-{chat}"}


def _run_child(stage: str, ledger: Path) -> None:
    from app.workers import outbox_worker, telegram

    def block(boundary: str) -> None:
        print(boundary, flush=True)
        with selectors.DefaultSelector() as selector:
            selector.register(sys.stdin, selectors.EVENT_READ)
            if not selector.select(_CHILD_PAUSE):
                raise SystemExit("test parent did not kill the paused worker")
        raise SystemExit("test parent closed or signalled the kill barrier")

    def forbid_real_http(*args, **kwargs):
        # Fail outside the retry handler, never fall through to a real transport.
        raise SystemExit("HTTP network is forbidden in the crash test")

    async def mock_bot(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.host == "api.telegram.org"
        assert request.url.path == f"/bot{_BOT_TOKEN}/sendMessage"
        body = json.loads(request.content)
        chat = body["chat_id"]
        assert chat in {_FIRST_CHAT, _TARGET_CHAT, _CONTENDER_CHAT}
        assert body == {"chat_id": chat, "text": _payload(chat)["message_text"]}
        # Simulate receiver acceptance in an append-only, fsynced file outside
        # PostgreSQL. No request content or token is written to the ledger.
        with ledger.open("a", encoding="ascii") as file:
            print(chat, file=file)
            file.flush()
            os.fsync(file.fileno())
        message_id = len(ledger.read_text(encoding="ascii").splitlines())
        return httpx.Response(200, json={"ok": True, "result": {"message_id": message_id}})

    send = partial(telegram.send_message, transport=httpx.MockTransport(mock_bot))

    target_receipt: int | None = None

    def send_offline(chat_id: int | None, text: str | None) -> int:
        nonlocal target_receipt
        if stage == "before_send" and chat_id == _TARGET_CHAT:
            block(stage)
        message_id = send(chat_id, text)
        if chat_id == _TARGET_CHAT:
            target_receipt = message_id
        return message_id

    process_claim = outbox_worker._process_claimed_event

    def process_and_pause(conn, row):
        processed = process_claim(conn, row)
        if stage == "accepted_uncommitted" and target_receipt is not None:
            # The receipt is written, but only this transaction can see it yet.
            stored = conn.execute(
                "SELECT processed_at, telegram_message_id FROM outbox_events WHERE id = %s",
                (row["id"],),
            ).fetchone()
            assert processed and stored is not None and stored["processed_at"] is not None
            assert stored["telegram_message_id"] == target_receipt
            block(stage)
        return processed

    with (
        patch.object(httpx.HTTPTransport, "handle_request", forbid_real_http),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", forbid_real_http),
        patch.object(outbox_worker, "send_message", send_offline),
        patch.object(outbox_worker, "_process_claimed_event", process_and_pause),
    ):
        processed = outbox_worker.process_pending_outbox_events(limit=2)
    if stage == "after_commit":
        assert processed == 2
        block(stage)
    print(f"processed={processed}", flush=True)


@contextmanager
def _worker(dsn: str, stage: str, ledger: Path) -> Iterator[subprocess.Popen[bytes]]:
    # Do not inherit dotenv, account configuration, provider keys or proxy settings.
    env = {
        "KUNKOR_ENV_FILE": "",
        "DATABASE_URL": dsn,
        "NINEROUTER_ENABLED": "false",
        "TELEGRAM_DELIVERY_ENABLED": "true",
        "TELEGRAM_BOT_TOKEN": _BOT_TOKEN,
        "TELEGRAM_WEBHOOK_SECRET": "synthetic-crash-webhook-secret",
        "KUNKOR_FIELD_KEYS": os.environ["KUNKOR_FIELD_KEYS"],
        "KUNKOR_FIELD_KEY_CURRENT": os.environ["KUNKOR_FIELD_KEY_CURRENT"],
        "PYTHONNOUSERSITE": "1",
    }
    child = subprocess.Popen(
        [sys.executable, "-B", "-m", "tests.test_outbox_crash_recovery", stage, str(ledger)],
        cwd=_API_DIR,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        yield child
    finally:
        if child.poll() is None:
            child.kill()
        try:
            child.wait(timeout=_IPC_TIMEOUT)
        finally:
            for pipe in (child.stdin, child.stdout, child.stderr):
                assert pipe is not None
                pipe.close()


def _await_pause(child: subprocess.Popen[bytes], stage: str) -> None:
    assert child.stdout is not None
    # The child writes exactly one short frame and then blocks. Use one bounded
    # pipe read, not readline() which could hang waiting for a newline on partial IPC.
    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)
        assert selector.select(_IPC_TIMEOUT), f"worker did not report {stage}"
        frame = os.read(child.stdout.fileno(), 128)
    if not frame:
        _, stderr = child.communicate(timeout=_IPC_TIMEOUT)
        pytest.fail(f"worker exited before {stage}: {stderr.decode(errors='replace')}")
    assert frame == f"{stage}\n".encode()
    assert child.poll() is None


def _run_poll(dsn: str, ledger: Path, expected: int) -> None:
    with _worker(dsn, "poll", ledger) as child:
        stdout, stderr = child.communicate(timeout=_IPC_TIMEOUT)
        assert child.returncode == 0, stderr.decode(errors="replace")
        assert stdout == f"processed={expected}\n".encode()
        for marker in (_BOT_TOKEN, str(_payload(_TARGET_CHAT)["message_text"])):
            assert marker.encode() not in stderr


def _seed(dsn: str) -> dict[int, UUID]:
    ids = {chat: uuid4() for chat in (_FIRST_CHAT, _TARGET_CHAT, _CONTENDER_CHAT)}
    with psycopg.connect(dsn) as conn:
        for order, (chat, event_id) in enumerate(ids.items()):
            conn.execute(
                """
                INSERT INTO outbox_events
                    (id, event_type, aggregate_type, aggregate_id, occurred_at,
                     next_attempt_at, payload_enc)
                VALUES (%s, 'TELEGRAM_MESSAGE_REQUESTED', 'test', %s,
                        NOW() - INTERVAL '1 minute' + (%s * INTERVAL '1 second'),
                        NOW() + (%s * INTERVAL '1 second'), %s)
                """,
                (event_id, str(event_id), order, 3600 if chat == _CONTENDER_CHAT else 0,
                 encrypt_field("outbox_events", "payload", event_id, _payload(chat))),
            )
    return ids


def _states(dsn: str, ids: dict[int, UUID]) -> dict[int, _State]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT id, processed_at IS NOT NULL, telegram_message_id, retry_count, last_error "
            "FROM outbox_events"
        ).fetchall()
    return {chat: next(_State(*r[1:]) for r in rows if r[0] == event_id)
            for chat, event_id in ids.items()}


def _assert_envelopes(dsn: str, ids: dict[int, UUID]) -> dict[UUID, bytes]:
    with psycopg.connect(dsn) as conn:
        assert not conn.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' "
            "AND table_name = 'outbox_events' AND column_name = 'payload'"
        ).fetchone()
        encrypted = dict(conn.execute("SELECT id, payload_enc FROM outbox_events").fetchall())
    assert set(encrypted) == set(ids.values())
    for chat, event_id in ids.items():
        payload = _payload(chat)
        envelope = encrypted[event_id]
        assert str(payload["message_text"]).encode() not in envelope
        assert decrypt_field("outbox_events", "payload", event_id, envelope) == payload
        with pytest.raises(InvalidTag):
            decrypt_field("outbox_events", "payload", uuid4(), envelope)
    return encrypted


def _acceptances(ledger: Path) -> list[int]:
    return [int(line) for line in ledger.read_text(encoding="ascii").splitlines()]


def _exercise_sigkill(private_database, tmp_path, stage):
    # Bound DB connections/queries as well as child IPC. The fixture owns and
    # drops this database after all children and parent connections have closed.
    dsn = psycopg.conninfo.make_conninfo(
        private_database, connect_timeout=3, options="-c statement_timeout=5000"
    )
    apply_migrations(dsn)
    ledger = tmp_path / "mock-acceptances.log"
    ids = _seed(dsn)
    envelopes = _assert_envelopes(dsn, ids)
    committed = stage == "after_commit"
    before_kill = [_FIRST_CHAT] + ([_TARGET_CHAT] if stage != "before_send" else [])
    with _worker(dsn, stage, ledger) as child:
        _await_pause(child, stage)
        paused_states = {
            _FIRST_CHAT: _State(True, 1, 0, None),
            _TARGET_CHAT: _State(True, 2, 0, None) if committed else _PENDING,
            _CONTENDER_CHAT: _PENDING,
        }
        assert _states(dsn, ids) == paused_states
        assert _acceptances(ledger) == before_kill

        with psycopg.connect(dsn) as conn:
            conn.execute(
                "UPDATE outbox_events SET next_attempt_at = NOW() WHERE id = %s",
                (ids[_CONTENDER_CHAT],),
            )
        # A separate worker commits the newly due event, skipping the in-flight
        # claim when present. It must not resend the first event or the target.
        _run_poll(dsn, ledger, expected=1)
        before_kill.append(_CONTENDER_CHAT)
        paused_states[_CONTENDER_CHAT] = _State(True, len(before_kill), 0, None)
        assert _states(dsn, ids) == paused_states
        assert _acceptances(ledger) == before_kill
        assert child.poll() is None
        child.kill()
        assert child.wait(timeout=_IPC_TIMEOUT) == -signal.SIGKILL

    assert _states(dsn, ids) == paused_states
    assert _acceptances(ledger) == before_kill
    with psycopg.connect(dsn) as conn:
        # Allow PostgreSQL to finish closing the killed session before restarting.
        assert conn.execute(
            "SELECT id FROM outbox_events WHERE id = %s FOR UPDATE", (ids[_TARGET_CHAT],)
        ).fetchone() == (ids[_TARGET_CHAT],)
    _run_poll(dsn, ledger, expected=0 if committed else 1)
    after_restart = before_kill if committed else [*before_kill, _TARGET_CHAT]
    if not committed:
        paused_states[_TARGET_CHAT] = _State(True, len(after_restart), 0, None)
    assert _states(dsn, ids) == paused_states
    assert _acceptances(ledger) == after_restart
    _run_poll(dsn, ledger, expected=0)
    assert _acceptances(ledger) == after_restart
    assert _assert_envelopes(dsn, ids) == envelopes


if __name__ == "__main__":
    _run_child(sys.argv[1], Path(sys.argv[2]))
else:
    @pytest.mark.parametrize("stage", ["before_send", "accepted_uncommitted", "after_commit"])
    def test_outbox_recovers_after_sigkill(private_database, tmp_path, stage):
        _exercise_sigkill(private_database, tmp_path, stage)
