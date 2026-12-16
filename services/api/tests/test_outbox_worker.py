import asyncio
import json
import logging
import os
import time
import traceback
from collections.abc import AsyncIterator
from datetime import timedelta
from threading import Event
from uuid import uuid4

import httpx
import psycopg
import pytest

from app.core.config import settings
from app.core.field_encryption import encrypt_field
from app.workers import outbox_worker, telegram
from app.workers.outbox_worker import process_pending_outbox_events

TEST_DB_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql://kunkor:kunkor_dev_password@localhost:5435/kunkor_test",
)


@pytest.fixture(autouse=True)
def isolate_synthetic_outbox(monkeypatch):
    def unexpected_request(*args, **kwargs):
        pytest.fail("the outbox suite must not make network requests")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", unexpected_request)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", unexpected_request)
    with psycopg.connect(TEST_DB_URL) as conn:
        conn.execute("DELETE FROM outbox_events")


def _seed_event(
    conn, event_type, aggregate_type, aggregate_id, payload, *, student_id=None, retry_count=0
):
    event_id = uuid4()
    conn.execute(
        "INSERT INTO outbox_events (id, event_type, aggregate_type, aggregate_id, payload_enc, "
        "student_id, retry_count) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (event_id, event_type, aggregate_type, aggregate_id,
         encrypt_field("outbox_events", "payload", event_id, payload), student_id, retry_count),
    )
    return event_id


def test_outbox_worker_processes_events():
    with psycopg.connect(TEST_DB_URL) as conn:
        event_id = _seed_event(conn, "user.registered", "user", "u-12345", {"role": "student"})

    # Process events in test database
    processed = process_pending_outbox_events(limit=10, test=True)
    assert processed >= 1

    # Verify event is marked as processed
    with psycopg.connect(TEST_DB_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT processed_at FROM outbox_events WHERE id = %s;", (event_id,))
            row = cur.fetchone()
            assert row is not None
            assert row[0] is not None


def test_outbox_worker_dead_letters_after_max_retries():
    with psycopg.connect(TEST_DB_URL) as conn:
        poison_id = _seed_event(
            conn, "poison.pill", "test", "p-999", {"invalid": True}, retry_count=5,
        )

    # Process events; event with retry_count >= MAX_RETRIES must not be processed
    process_pending_outbox_events(limit=10, test=True)

    with psycopg.connect(TEST_DB_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT processed_at, retry_count FROM outbox_events WHERE id = %s;",
                (poison_id,),
            )
            row = cur.fetchone()
            assert row is not None
            assert row[0] is None
            assert row[1] == 5


def test_telegram_transport_requires_explicit_enable(monkeypatch):
    def unexpected_client(*args, **kwargs):
        pytest.fail("disabled delivery constructed an HTTP client")

    monkeypatch.setattr(settings, "TELEGRAM_DELIVERY_ENABLED", False)
    monkeypatch.setattr(telegram.httpx, "AsyncClient", unexpected_client)
    with pytest.raises(telegram.DeliveryDisabled):
        telegram.send_message(123, "synthetic")


def test_telegram_transport_checks_api_acceptance(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_DELIVERY_ENABLED", True)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "synthetic-token")
    calls = []

    def accepted(request):
        assert request.url.host == "api.telegram.org"
        assert request.url.path == "/botsynthetic-token/sendMessage"
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})

    assert telegram.send_message(123, "synthetic", transport=httpx.MockTransport(accepted)) == 77
    assert calls == [{"chat_id": 123, "text": "synthetic"}]

    for data in ({"ok": False}, {"ok": True, "result": {"message_id": True}}, []):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=data))
        with pytest.raises(RuntimeError, match="acceptance unconfirmed"):
            telegram.send_message(123, "synthetic", transport=transport)


def test_telegram_total_deadline_cancels_and_closes_stream(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_DELIVERY_ENABLED", True)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "synthetic-token")
    # Allow multiple body chunks without hitting an idle read timeout, but never EOF.
    monkeypatch.setattr(telegram, "_SEND_DEADLINE_SECONDS", 0.15)
    steps = []

    class DrippingBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            steps.append("chunk")
            yield b'{"ok":'
            await asyncio.sleep(0.01)
            steps.append("chunk")
            yield b"true"
            try:
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                steps.append("cancelled")
                raise

        async def aclose(self):
            steps.append("body closed")

    class DrippingTransport(httpx.MockTransport):
        async def aclose(self):
            steps.append("transport closed")

    transport = DrippingTransport(lambda request: httpx.Response(200, stream=DrippingBody()))
    start = time.monotonic()
    with pytest.raises(RuntimeError, match="acceptance unconfirmed"):
        telegram.send_message(123, "synthetic", transport=transport)
    assert time.monotonic() - start < 1.5
    assert steps == ["chunk", "chunk", "cancelled", "body closed", "transport closed"]


def test_telegram_deadline_does_not_join_stalled_resolver(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_DELIVERY_ENABLED", True)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "synthetic-token")
    monkeypatch.setattr(telegram, "_SEND_DEADLINE_SECONDS", 0.25)
    started, release, finished = Event(), Event(), Event()

    def stalled_lookup():
        started.set()
        release.wait(3)
        finished.set()

    async def connect(request):
        await asyncio.get_running_loop().run_in_executor(None, stalled_lookup)
        pytest.fail("a cancelled lookup must not resume the request")

    try:
        with pytest.raises(RuntimeError, match="acceptance unconfirmed"):
            telegram.send_message(123, "synthetic", transport=httpx.MockTransport(connect))
        assert started.is_set()
        assert not finished.is_set()
    finally:
        release.set()
        if started.is_set():
            assert finished.wait(2)


def test_telegram_bounds_untrusted_receipt_size(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_DELIVERY_ENABLED", True)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "synthetic-token")
    steps = []

    class OversizedBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b" " * (telegram._MAX_RECEIPT_BYTES + 1)
            pytest.fail("the rest of an oversized receipt was read")

        async def aclose(self):
            steps.append("closed")

    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=OversizedBody()))
    with pytest.raises(RuntimeError, match="acceptance unconfirmed"):
        telegram.send_message(123, "synthetic", transport=transport)
    assert steps == ["closed"]


def test_telegram_request_failure_does_not_expose_exception_context(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_DELIVERY_ENABLED", True)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "synthetic-secret-token")

    def fail(request):
        raise httpx.ReadError(str(request.url), request=request)

    with pytest.raises(RuntimeError, match="acceptance unconfirmed") as error:
        telegram.send_message(123, "synthetic", transport=httpx.MockTransport(fail))
    assert error.value.__context__ is None
    assert "synthetic-secret-token" not in "".join(traceback.format_exception(error.value))
    assert not hasattr(error.value, "request")
    assert not hasattr(error.value, "response")


def test_disabled_delivery_stays_pending(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_DELIVERY_ENABLED", False)
    attempted = []
    publish = outbox_worker.publish_to_queue

    def count(event, conn):
        attempted.append(event["id"])
        return publish(event, conn)

    monkeypatch.setattr(outbox_worker, "publish_to_queue", count)
    with psycopg.connect(TEST_DB_URL) as conn:
        event_id = _seed_event(
            conn, "TELEGRAM_MESSAGE_REQUESTED", "test", "disabled",
            {"telegram_chat_id": 123, "message_text": "synthetic"},
        )
        following = _seed_event(conn, "test.event", "test", "following", {})
        conn.execute(
            "UPDATE outbox_events SET occurred_at = NOW() - INTERVAL '1 minute' WHERE id = %s",
            (event_id,),
        )
    assert process_pending_outbox_events(limit=1, test=True) == 0
    assert attempted == [event_id]
    assert process_pending_outbox_events(limit=10, test=True) == 1
    assert attempted == [event_id, event_id, following]
    with psycopg.connect(TEST_DB_URL) as conn:
        assert conn.execute(
            "SELECT processed_at, retry_count, next_attempt_at <= NOW(), last_error "
            "FROM outbox_events WHERE id = %s", (event_id,),
        ).fetchone() == (None, 0, True, None)


def test_failed_delivery_backoff_then_accepted(monkeypatch, caplog):
    with psycopg.connect(TEST_DB_URL) as conn:
        event_id = _seed_event(
            conn, "TELEGRAM_MESSAGE_REQUESTED", "test", "retry",
            {"telegram_chat_id": 123, "message_text": "synthetic"},
        )
        following = _seed_event(conn, "test.event", "test", "following", {})
        conn.execute(
            "UPDATE outbox_events SET occurred_at = NOW() - INTERVAL '1 minute' WHERE id = %s",
            (event_id,),
        )
    publish = outbox_worker.publish_to_queue
    marker = "synthetic-private-sql-result"
    failure_times = []

    def fail(event, conn):
        if event["id"] == event_id:
            # Roll back both a prior write and the failed SQL before retry bookkeeping.
            conn.execute(
                "UPDATE outbox_events SET last_error = %s WHERE id = %s", (marker, following)
            )
            failure_times.append(conn.execute("SELECT clock_timestamp() AS ts").fetchone()["ts"])
            conn.execute("SELECT 1 / 0")
        if event["id"] == following:
            assert conn.execute(
                "SELECT last_error FROM outbox_events WHERE id = %s", (following,)
            ).fetchone()["last_error"] is None
        return publish(event, conn)

    monkeypatch.setattr(outbox_worker, "publish_to_queue", fail)
    assert process_pending_outbox_events(limit=10, test=True) == 1
    with psycopg.connect(TEST_DB_URL) as conn:
        row = conn.execute(
            "SELECT processed_at, retry_count, next_attempt_at > NOW(), last_error, "
            "next_attempt_at FROM outbox_events WHERE id = %s", (event_id,),
        ).fetchone()
        assert row[:4] == (None, 1, True, "DivisionByZero")
        assert len(failure_times) == 1
        assert row[4] >= failure_times[0] + timedelta(seconds=2)
        # The second event's delivery must not observe the rolled back write.
        assert conn.execute(
            "SELECT processed_at IS NOT NULL, retry_count, last_error "
            "FROM outbox_events WHERE id = %s", (following,),
        ).fetchone() == (True, 0, None)
        conn.execute("UPDATE outbox_events SET next_attempt_at = NOW() WHERE id = %s", (event_id,))
    assert marker not in caplog.text
    assert str(event_id) not in caplog.text
    monkeypatch.setattr(outbox_worker, "publish_to_queue", publish)
    monkeypatch.setattr(outbox_worker, "send_message", lambda chat_id, text: 88)
    assert process_pending_outbox_events(limit=10, test=True) == 1
    with psycopg.connect(TEST_DB_URL) as conn:
        row = conn.execute(
            "SELECT processed_at IS NOT NULL, telegram_message_id, last_error, retry_count "
            "FROM outbox_events WHERE id = %s", (event_id,),
        ).fetchone()
        assert row == (True, 88, None, 1)


def test_telegram_httpx_logs_redact_bot_token(monkeypatch, caplog):
    monkeypatch.setattr(settings, "TELEGRAM_DELIVERY_ENABLED", True)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "synthetic-secret-token")
    marker = "synthetic-private-peer-data"

    def accepted(request):
        logging.getLogger("httpcore.http11").debug("peer-controlled header %s", marker)
        return httpx.Response(
            200, json={"ok": True, "result": {"message_id": 99}},
            extensions={"reason_phrase": marker.encode()},
        )

    transport = httpx.MockTransport(accepted)
    with caplog.at_level(logging.DEBUG):
        assert telegram.send_message(123, "synthetic", transport=transport) == 99
    assert "HTTP Request: POST /bot[REDACTED]/sendMessage (HTTP 200)" in caplog.text
    assert "synthetic-secret-token" not in caplog.text
    assert marker not in caplog.text


@pytest.mark.parametrize("http_status,retries", [(400, 5), (403, 5), (429, 1), (500, 1)])
def test_telegram_rejection_classification(monkeypatch, caplog, http_status, retries):
    monkeypatch.setattr(settings, "TELEGRAM_DELIVERY_ENABLED", True)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "synthetic-token")
    marker = "synthetic-private-rejection-body"
    transport = httpx.MockTransport(lambda request: httpx.Response(http_status, text=marker))
    monkeypatch.setattr(
        outbox_worker, "send_message",
        lambda chat_id, text: telegram.send_message(chat_id, text, transport=transport),
    )
    with psycopg.connect(TEST_DB_URL) as conn:
        event_id = _seed_event(
            conn, "TELEGRAM_MESSAGE_REQUESTED", "test", "reject",
            {"telegram_chat_id": 123, "message_text": "synthetic"},
        )

    assert process_pending_outbox_events(test=True) == 0
    with psycopg.connect(TEST_DB_URL) as conn:
        row = conn.execute(
            "SELECT processed_at, retry_count, next_attempt_at > NOW(), last_error "
            "FROM outbox_events WHERE id = %s",
            (event_id,),
        ).fetchone()
    classification = "PermanentDeliveryError" if retries == 5 else "RuntimeError"
    assert row == (None, retries, True, classification)
    assert marker not in caplog.text


def test_locked_event_is_skipped_and_recovered_after_rollback(monkeypatch, caplog):
    monkeypatch.setenv("PGOPTIONS", "-c lock_timeout=1000")
    marker = "synthetic-private-aggregate"
    with psycopg.connect(TEST_DB_URL) as conn:
        first = _seed_event(conn, "test.event", "test", marker, {})
        second = _seed_event(conn, "test.event", "test", "other", {})

    with psycopg.connect(TEST_DB_URL) as interrupted_worker:
        interrupted_worker.execute(
            "SELECT id FROM outbox_events WHERE id = %s FOR UPDATE", (first,)
        )
        with caplog.at_level("INFO", logger="outbox-worker"):
            assert process_pending_outbox_events(test=True) == 1
        assert interrupted_worker.execute(
            "SELECT processed_at IS NOT NULL FROM outbox_events WHERE id = %s", (second,)
        ).fetchone() == (True,)
        interrupted_worker.rollback()
    with caplog.at_level("INFO", logger="outbox-worker"):
        assert process_pending_outbox_events(test=True) == 1
        assert process_pending_outbox_events(test=True) == 0
    assert marker not in caplog.text


def test_due_again_after_deferral_is_not_selected_in_same_cycle(monkeypatch):
    with psycopg.connect(TEST_DB_URL) as conn:
        deferred = _seed_event(conn, "test.event", "test", "deferred", {})
        following = _seed_event(conn, "test.event", "test", "following", {})
        conn.execute(
            "UPDATE outbox_events SET occurred_at = NOW() - INTERVAL '1 minute' WHERE id = %s",
            (deferred,),
        )
    attempts = []

    def publish(event, conn):
        attempts.append(event["id"])
        if event["id"] == deferred and len(attempts) == 1:
            raise psycopg.errors.LockNotAvailable()
        if event["id"] == following:
            # Simulate eligibility returning during a later delivery without a wall-clock sleep.
            with psycopg.connect(TEST_DB_URL) as other:
                assert other.execute(
                    "SELECT retry_count, next_attempt_at > NOW() "
                    "FROM outbox_events WHERE id = %s FOR UPDATE NOWAIT", (deferred,),
                ).fetchone() == (0, True)
                other.execute(
                    "UPDATE outbox_events SET next_attempt_at = NOW() WHERE id = %s", (deferred,)
                )

    monkeypatch.setattr(outbox_worker, "publish_to_queue", publish)
    assert process_pending_outbox_events(limit=10, test=True) == 1
    assert attempts == [deferred, following]
    assert process_pending_outbox_events(limit=10, test=True) == 1
    assert attempts == [deferred, following, deferred]


def test_worker_defers_student_lock_conflict_without_consuming_retry():
    chat_id = uuid4().int % (2**62) + 1
    with psycopg.connect(TEST_DB_URL) as conn:
        student_id = conn.execute(
            "INSERT INTO students (telegram_chat_id, telegram_user_id) VALUES (%s, %s) "
            "RETURNING id",
            (chat_id, chat_id),
        ).fetchone()[0]
        event_id = _seed_event(
            conn, "STUDY_PLAN_DELIVERY_REQUESTED", "study_plan", str(uuid4()), {},
            student_id=student_id, retry_count=4,
        )

    with psycopg.connect(TEST_DB_URL) as erasure:
        erasure.execute("SELECT id FROM students WHERE id = %s FOR UPDATE", (student_id,))
        assert process_pending_outbox_events(test=True) == 0
        assert erasure.execute(
            "SELECT retry_count, processed_at, next_attempt_at > NOW() "
            "FROM outbox_events WHERE id = %s",
            (event_id,),
        ).fetchone() == (4, None, True)
        erasure.execute("DELETE FROM outbox_events WHERE student_id = %s", (student_id,))
        erasure.rollback()
        erasure.execute(
            "UPDATE outbox_events SET next_attempt_at = NOW() WHERE id = %s", (event_id,)
        )

    assert process_pending_outbox_events(test=True) == 1
    with psycopg.connect(TEST_DB_URL) as conn:
        assert conn.execute(
            "SELECT retry_count, processed_at IS NOT NULL FROM outbox_events WHERE id = %s",
            (event_id,),
        ).fetchone() == (4, True)
        conn.execute("DELETE FROM outbox_events WHERE id = %s", (event_id,))
        conn.execute("DELETE FROM students WHERE id = %s", (student_id,))
