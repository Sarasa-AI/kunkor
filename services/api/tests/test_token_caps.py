"""Token accounting on disposable PostgreSQL; provider HTTP is always synthetic."""

import json
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier, Event, Lock
from time import monotonic, sleep
from typing import Any, TypeVar
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from app.ai.provider import NineRouterProvider
from app.core import ai_usage as usage
from app.core.config import settings
from app.core.db import get_db_connection
from app.modules.consultation.repository import ConsultationRepository
from app.schemas.planning import IntakeSlots
from scripts.migrate import apply_migrations, rollback_migrations
from scripts.student_retention import create_retention_authorization, execute_student_erasure
from tests.synthetic_catalog import get_resources_for_stage

_DAY = date(2032, 2, 28)
_NEXT_DAY = _DAY + timedelta(days=1)
_INPUT, _OUTPUT = 60, 40
_HELD = _INPUT + _OUTPUT
_USD = Decimal("0.01")
_WAIT = 10
_PROVIDER_MODEL = "synthetic/token-caps"
_PROVIDER_INPUT, _PROVIDER_OUTPUT = 8192, 2048
_PROVIDER_HELD = _PROVIDER_INPUT + _PROVIDER_OUTPUT
_FALLBACK = "deterministic_fallback_planner"
_Connection = psycopg.Connection[dict[str, Any]]
_T = TypeVar("_T")


@pytest.fixture(autouse=True)
def token_store(private_database: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Each case owns the whole quota ledger, including global rows and any SQL
    # fault trigger or immutable erasure receipt. Teardown drops only this database.
    apply_migrations(private_database)
    dsn = make_conninfo(
        private_database, connect_timeout=5, options="-c statement_timeout=10000"
    )
    for name, value in {
        "TEST_DATABASE_URL": dsn,
        "NINEROUTER_ENABLED": False,
        "NINEROUTER_API_KEY": "",
        "NINEROUTER_ATTEMPT_COST_CEILING_USD": _USD,
        "NINEROUTER_GLOBAL_DAILY_CALLS": 100,
        "NINEROUTER_STUDENT_DAILY_CALLS": 100,
        "NINEROUTER_GLOBAL_DAILY_RESERVED_USD": Decimal("10"),
        "NINEROUTER_STUDENT_DAILY_RESERVED_USD": Decimal("10"),
        "NINEROUTER_GLOBAL_DAILY_TOKENS": 100_000,
        "NINEROUTER_STUDENT_DAILY_TOKENS": 100_000,
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(usage, "_usage_day", lambda _cur: _DAY)


def _students(count: int = 1) -> list[UUID]:
    ids = [uuid4() for _ in range(count)]
    with get_db_connection(test=True) as conn, conn.transaction():
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO public.students "
                "(id, telegram_chat_id, telegram_user_id, created_at, updated_at) "
                "VALUES (%s, %s, %s, NOW() - interval '200 days', NOW() - interval '200 days')",
                [(sid, 9_000_000_000 + i, 9_000_000_000 + i) for i, sid in enumerate(ids)],
            )
    return ids


def _reserve(student: UUID) -> UUID:
    attempt = usage.reserve_daily_attempt(student, _INPUT, _OUTPUT)
    assert isinstance(attempt, UUID)
    return attempt


def _counter(attempts: int, tokens: int) -> tuple[int, Decimal, int]:
    return attempts, attempts * _USD, tokens


_Counters = dict[tuple[date, str], tuple[int, Decimal, int | Decimal]]
_Reservations = dict[UUID, tuple[UUID, date, int, int | None]]


def _pair(student: UUID, attempts: int, tokens: int, day: date = _DAY) -> _Counters:
    row = _counter(attempts, tokens)
    return {(day, "global"): row, (day, f"student:{student}"): row}


def _ledger() -> tuple[_Counters, _Reservations]:
    """Read every durable row from a fresh connection, including unexpected rows."""
    with get_db_connection(test=True) as conn:
        usage_rows = conn.execute(
            "SELECT usage_day, scope_key, attempts, reserved_usd, accounted_tokens "
            "FROM public.ai_daily_usage"
        ).fetchall()
        reservations = conn.execute(
            "SELECT attempt_id, student_id, usage_day, reserved_tokens, actual_tokens "
            "FROM public.ai_token_reservations"
        ).fetchall()
    return (
        {
            (r["usage_day"], r["scope_key"]): (
                r["attempts"], r["reserved_usd"], r["accounted_tokens"]
            )
            for r in usage_rows
        },
        {
            r["attempt_id"]: (
                r["student_id"], r["usage_day"], r["reserved_tokens"], r["actual_tokens"]
            )
            for r in reservations
        },
    )


def _contend(
    monkeypatch: pytest.MonkeyPatch,
    operation: Callable[..., _T],
    arguments: Sequence[tuple],
) -> list[_T]:
    """Open distinct PostgreSQL sessions before anyone leaves the barrier."""
    barrier = Barrier(len(arguments))
    pids: list[int] = []
    pids_lock = Lock()

    @contextmanager
    def gated_connection() -> Iterator[_Connection]:
        with get_db_connection(test=True) as conn:
            with pids_lock:
                pids.append(conn.info.backend_pid)
            barrier.wait(timeout=_WAIT)
            yield conn

    with monkeypatch.context() as patch:
        patch.setattr(usage, "get_db_connection", gated_connection)
        with ThreadPoolExecutor(max_workers=len(arguments)) as pool:
            workers = [pool.submit(operation, *args) for args in arguments]
            results = [worker.result(timeout=_WAIT) for worker in workers]
    assert len(pids) == len(set(pids)) == len(arguments)
    return results


@pytest.mark.parametrize("scope", ["global", "student"])
def test_contended_token_caps_admit_exactly_the_capacity_without_partial_holds(monkeypatch, scope):
    students = _students(6) if scope == "global" else _students() * 6
    monkeypatch.setattr(settings, f"NINEROUTER_{scope.upper()}_DAILY_TOKENS", 2 * _HELD)
    results = _contend(
        monkeypatch,
        usage.reserve_daily_attempt,
        [(student, _INPUT, _OUTPUT) for student in students],
    )

    accepted = [
        (sid, ticket) for sid, ticket in zip(students, results, strict=True) if ticket is not None
    ]
    assert results.count(None) == 4
    assert len(accepted) == 2
    tickets = {ticket: (sid, _DAY, _HELD, None) for sid, ticket in accepted}
    assert len(tickets) == 2 and all(isinstance(ticket, UUID) for ticket in tickets)
    counters = {(_DAY, "global"): _counter(2, 2 * _HELD)}
    counters.update({
        (_DAY, f"student:{sid}"): _counter(n, n * _HELD)
        for sid, n in Counter(sid for sid, _ in accepted).items()
    })
    # Includes absence of counters for global losers and absence of extra tickets
    # or global charges for student losers, including zero-valued partial rows.
    assert _ledger() == (counters, tickets)


def test_reservation_survives_rollback_while_consultation_holds_student_lock():
    (student,) = _students()
    key = "token-caps-rollback"
    with get_db_connection(test=True) as consultation:
        assert ConsultationRepository.begin_request(consultation, student, key, "test-hash") is None
        with (
            get_db_connection(test=True) as contender,
            pytest.raises(psycopg.errors.LockNotAvailable),
        ):
            # The repo really holds its broad student lock, not a mocked/no-op lock.
            contender.execute(
                "SELECT id FROM public.students WHERE id = %s FOR NO KEY UPDATE NOWAIT",
                (student,),
            )
        # The independent transaction's FK key-share check must still succeed.
        ticket = _reserve(student)
        committed = (_pair(student, 1, _HELD), {ticket: (student, _DAY, _HELD, None)})
        assert _ledger() == committed
        consultation.rollback()

    with get_db_connection(test=True) as conn:
        assert conn.execute(
            "SELECT 1 FROM public.idempotency_keys WHERE student_id = %s AND key = %s",
            (student, key),
        ).fetchone() is None
    assert _ledger() == committed


def test_legacy_same_day_attempts_deny_new_holds_without_changing_ledger(
    private_database, monkeypatch
):
    assert rollback_migrations(private_database) == 1
    (student,) = _students()
    with get_db_connection(test=True) as conn, conn.transaction():
        conn.execute(
            "INSERT INTO public.ai_daily_usage (usage_day, scope_key, attempts, reserved_usd) "
            "VALUES (%s, 'global', 1, %s)",
            (_DAY, _USD),
        )
    assert apply_migrations(private_database) == 1
    legacy = {(_DAY, "global"): _counter(1, 0)}
    assert usage.reserve_daily_attempt(student, _INPUT, _OUTPUT) is None
    assert _ledger() == (legacy, {})
    monkeypatch.setattr(usage, "_usage_day", lambda _cur: _NEXT_DAY)
    ticket = _reserve(student)
    assert _ledger() == (
        legacy | _pair(student, 1, _HELD, _NEXT_DAY),
        {ticket: (student, _NEXT_DAY, _HELD, None)},
    )


@pytest.mark.parametrize("operation", ["reserve", "reconcile"])
def test_second_counter_failure_rolls_back_counters_and_ticket(operation):
    (student,) = _students()
    ticket = _reserve(student)  # Prime BOTH rows so the second write is an UPDATE.
    before = (_pair(student, 1, _HELD), {ticket: (student, _DAY, _HELD, None)})
    assert _ledger() == before
    with get_db_connection(test=True) as conn, conn.transaction():
        conn.execute(
            """
            CREATE FUNCTION public.test_token_counter_failure() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.accounted_tokens = OLD.accounted_tokens OR NOT EXISTS (
                    SELECT 1 FROM public.ai_daily_usage
                    WHERE usage_day = NEW.usage_day AND scope_key = 'global'
                      AND accounted_tokens = NEW.accounted_tokens
                      AND reserved_usd = NEW.reserved_usd AND attempts = NEW.attempts
                ) THEN
                    RAISE EXCEPTION 'fault reached before the first counter was updated';
                END IF;
                RAISE EXCEPTION 'injected failure after first counter update';
            END;
            $$
            """
        )
        conn.execute(
            """
            CREATE TRIGGER test_token_counter_failure BEFORE UPDATE ON public.ai_daily_usage
            FOR EACH ROW WHEN (NEW.scope_key <> 'global')
            EXECUTE FUNCTION public.test_token_counter_failure()
            """
        )

    with pytest.raises(psycopg.errors.RaiseException, match="injected failure after first counter"):
        if operation == "reserve":
            usage.reserve_daily_attempt(student, _INPUT, _OUTPUT)
        else:
            usage.reconcile_daily_attempt(ticket, 37)
    assert _ledger() == before


def test_0017_downgrade_does_not_discard_populated_accounting(private_database):
    (student,) = _students()
    ticket = _reserve(student)
    committed = (_pair(student, 1, _HELD), {ticket: (student, _DAY, _HELD, None)})
    with pytest.raises(psycopg.errors.RaiseException, match="Cannot remove populated AI token"):
        rollback_migrations(private_database)
    assert _ledger() == committed
    with get_db_connection(test=True) as conn:
        row = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version LIKE '0017_%'"
        ).fetchone()
        assert row is not None


def test_concurrent_duplicate_reconciliation_applies_exactly_one_report(monkeypatch):
    (student,) = _students()
    ticket = _reserve(student)
    for invalid in (False, True, 0, -1, 2**63):
        assert usage.reconcile_daily_attempt(ticket, invalid) is False
    assert usage.reconcile_daily_attempt(uuid4(), 17) is False
    assert _ledger() == (_pair(student, 1, _HELD), {ticket: (student, _DAY, _HELD, None)})

    reports = (17, 23, 31, 59)
    results = _contend(monkeypatch, usage.reconcile_daily_attempt, [(ticket, n) for n in reports])
    (actual,) = [n for n, applied in zip(reports, results, strict=True) if applied is True]
    assert sum(applied is False for applied in results) == 3
    assert usage.reconcile_daily_attempt(ticket, 71) is False
    assert _ledger() == (_pair(student, 1, actual), {ticket: (student, _DAY, _HELD, actual)})


def test_reconciliation_after_rollover_only_changes_the_reservation_day(monkeypatch):
    (student,) = _students()
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_TOKENS", _HELD)
    monkeypatch.setattr(settings, "NINEROUTER_STUDENT_DAILY_TOKENS", _HELD)
    prior = _reserve(student)
    assert usage.reserve_daily_attempt(student, _INPUT, _OUTPUT) is None
    monkeypatch.setattr(usage, "_usage_day", lambda _cur: _NEXT_DAY)
    today = _reserve(student)
    assert today != prior
    assert usage.reconcile_daily_attempt(prior, 37) is True
    assert _ledger() == (
        _pair(student, 1, 37) | _pair(student, 1, _HELD, _NEXT_DAY),
        {prior: (student, _DAY, _HELD, 37), today: (student, _NEXT_DAY, _HELD, None)},
    )


def test_overrun_is_accounted_in_full_and_blocks_both_scopes(monkeypatch):
    student, peer = _students(2)
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_TOKENS", 220)
    monkeypatch.setattr(settings, "NINEROUTER_STUDENT_DAILY_TOKENS", 120)
    ticket, peer_ticket = _reserve(student), _reserve(peer)
    # Neither scope may clamp the report to its reservation or configured cap.
    actual = 125
    assert usage.reconcile_daily_attempt(ticket, actual) is True
    expected = (
        {
            (_DAY, "global"): _counter(2, actual + _HELD),
            (_DAY, f"student:{student}"): _counter(1, actual),
            (_DAY, f"student:{peer}"): _counter(1, _HELD),
        },
        {ticket: (student, _DAY, _HELD, actual), peer_ticket: (peer, _DAY, _HELD, None)},
    )
    assert _ledger() == expected
    # 20 would have fit both scopes before settlement. The peer still has room
    # individually, so this denial independently tests the global cap.
    assert usage.reserve_daily_attempt(peer, 10, 10) is None
    assert _ledger() == expected

    monkeypatch.setattr(settings, "NINEROUTER_STUDENT_DAILY_TOKENS", 140)
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_TOKENS", 245)
    assert usage.reserve_daily_attempt(student, 10, 10) is None
    assert _ledger() == expected

    # A sum of two valid reports can exceed signed BIGINT even though neither does alone.
    peer_actual = 2**63 - 1
    assert usage.reconcile_daily_attempt(peer_ticket, peer_actual) is True
    assert _ledger() == (
        {
            (_DAY, "global"): _counter(2, actual + peer_actual),
            (_DAY, f"student:{student}"): _counter(1, actual),
            (_DAY, f"student:{peer}"): _counter(1, peer_actual),
        },
        {ticket: (student, _DAY, _HELD, actual), peer_ticket: (peer, _DAY, _HELD, peer_actual)},
    )


def _worker_pid(signal: Future[int], worker: Future[Any]) -> int:
    done, _ = wait((signal, worker), timeout=_WAIT, return_when=FIRST_COMPLETED)
    if worker in done:
        worker.result()  # Surface an actual worker failure, not a gate timeout.
    assert signal in done, "worker did not reach its transaction gate"
    return signal.result()


def _assert_blocked(
    observer: _Connection, holder_pid: int, waiter_pid: int, waiter: Future[Any]
) -> None:
    assert holder_pid != waiter_pid
    deadline = monotonic() + _WAIT
    while monotonic() < deadline:
        if waiter.done():
            pytest.fail(f"second operation finished without waiting: {waiter.result()!r}")
        row = observer.execute(
            "SELECT %s = ANY(pg_blocking_pids(%s)) AND EXISTS ("
            "SELECT 1 FROM pg_locks WHERE pid = %s AND locktype = 'advisory' AND NOT granted"
            ") AS blocked",
            (holder_pid, waiter_pid, waiter_pid),
        ).fetchone()
        assert row is not None
        if row["blocked"]:
            return
        sleep(0.005)
    pytest.fail("PostgreSQL did not report the second operation blocked by the first")


@pytest.mark.parametrize("first", ["erasure", "reconciliation"])
def test_erasure_and_reconciliation_serialize_in_both_orders(monkeypatch, first):
    (student,) = _students()
    ticket = _reserve(student)
    monkeypatch.setattr(usage, "_usage_day", lambda _cur: _NEXT_DAY)
    other_day = _reserve(student)
    assert usage.reconcile_daily_attempt(other_day, 47) is True
    with get_db_connection(test=True) as conn, conn.transaction():
        _, token = create_retention_authorization(conn, student, "test-token-operator", 30)

    holder: Future[int] = Future()
    waiter: Future[int] = Future()
    release = Event()

    @contextmanager
    def reconciliation_connection() -> Iterator[_Connection]:
        with get_db_connection(test=True) as conn:
            if first == "erasure":
                waiter.set_result(conn.info.backend_pid)
                yield conn
            else:
                # The production transaction runs in a real savepoint. Releasing
                # it leaves the reconciliation writes and lock held until we commit.
                with conn.transaction():
                    yield conn
                    holder.set_result(conn.info.backend_pid)
                    assert release.wait(timeout=_WAIT)

    def erase() -> dict[str, int]:
        with get_db_connection(test=True) as conn, conn.transaction():
            if first == "reconciliation":
                waiter.set_result(conn.info.backend_pid)
            summary = execute_student_erasure(conn, student, 30, token)
            if first == "erasure":
                holder.set_result(conn.info.backend_pid)
                assert release.wait(timeout=_WAIT)
            return summary

    with monkeypatch.context() as patch, get_db_connection(test=True, autocommit=True) as observer:
        patch.setattr(usage, "get_db_connection", reconciliation_connection)
        with ThreadPoolExecutor(max_workers=2) as pool:
            if first == "erasure":
                leader = pool.submit(erase)
            else:
                leader = pool.submit(usage.reconcile_daily_attempt, ticket, 37)
            try:
                holder_pid = _worker_pid(holder, leader)
                if first == "erasure":
                    follower = pool.submit(usage.reconcile_daily_attempt, ticket, 37)
                else:
                    follower = pool.submit(erase)
                _assert_blocked(observer, holder_pid, _worker_pid(waiter, follower), follower)
            finally:
                release.set()
            if first == "erasure":
                summary, applied = leader.result(timeout=_WAIT), follower.result(timeout=_WAIT)
            else:
                applied, summary = leader.result(timeout=_WAIT), follower.result(timeout=_WAIT)

    assert isinstance(summary, dict)
    assert summary["students"] == 1
    assert summary["ai_daily_usage"] == 2
    assert applied is (first == "reconciliation")
    with get_db_connection(test=True) as conn:
        assert conn.execute(
            "SELECT 1 FROM public.students WHERE id = %s", (student,)
        ).fetchone() is None
    assert usage.reconcile_daily_attempt(ticket, 37) is False
    assert _ledger() == (
        {
            (_DAY, "global"): _counter(1, 37 if applied else _HELD),
            (_NEXT_DAY, "global"): _counter(1, 47),
        },
        {},
    )


def _mock_provider(
    client: httpx.AsyncClient, patch: pytest.MonkeyPatch, student: UUID, *, retries: int = 0
) -> NineRouterProvider:
    # The caller creates the MockTransport client before enabling any provider.
    patch.setattr(settings, "NINEROUTER_ENABLED", True)
    patch.setattr(settings, "NINEROUTER_API_KEY", "synthetic-token-caps-key")
    patch.setattr(settings, "NINEROUTER_TOKEN_BUDGET_MODEL", _PROVIDER_MODEL)
    patch.setattr(settings, "NINEROUTER_INPUT_TOKEN_UPPER_BOUND", _PROVIDER_INPUT)
    provider = NineRouterProvider(
        client=client,
        api_base_url="https://token-caps.invalid",
        model=_PROVIDER_MODEL,
        max_retries=retries,
        timeout_seconds=_WAIT,
    )
    provider.bind_student(student)
    return provider


async def _propose(provider: NineRouterProvider) -> dict[str, Any]:
    intake = IntakeSlots(stage_code="konkur", grade="G12", daily_study_capacity_minutes=60)
    return await provider.propose_study_plan(
        intake, get_resources_for_stage(intake.stage_code, grade=intake.grade)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage_fields,actual",
    [
        pytest.param({}, None, id="missing"),
        pytest.param({"prompt_tokens": 29}, None, id="missing-completion"),
        pytest.param({"prompt_tokens": 0, "completion_tokens": 7}, None, id="zero-prompt"),
        pytest.param({"prompt_tokens": 29, "completion_tokens": -1}, None, id="negative"),
        pytest.param({"prompt_tokens": 29, "completion_tokens": True}, None, id="bool"),
        pytest.param({"prompt_tokens": 29.0, "completion_tokens": 0}, None, id="float"),
        pytest.param(
            {"prompt_tokens": 29, "completion_tokens": 0, "total_tokens": 30},
            None,
            id="inconsistent-total",
        ),
        pytest.param(
            {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": True},
            None,
            id="bool-total",
        ),
        pytest.param({"prompt_tokens": 29, "completion_tokens": 0}, 29, id="valid-no-total"),
    ],
)
async def test_provider_settles_only_valid_telemetry(monkeypatch, usage_fields, actual):
    (student,) = _students()
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        reply: dict[str, Any] = {"choices": [{"message": {"content": '{"items": []}'}}]}
        if usage_fields:
            reply["usage"] = usage_fields
        return httpx.Response(200, json=reply)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        with monkeypatch.context() as patch:
            provider = _mock_provider(client, patch, student)
            result = await _propose(provider)

    if actual is not None:
        assert result["source"] == "9router"
    assert len(calls) == 1 and calls[0]["max_tokens"] == _PROVIDER_OUTPUT
    counters, reservations = _ledger()
    (ticket,) = reservations
    assert isinstance(ticket, UUID)
    assert reservations == {ticket: (student, _DAY, _PROVIDER_HELD, actual)}
    assert counters == _pair(student, 1, _PROVIDER_HELD if actual is None else actual)


@pytest.mark.asyncio
async def test_provider_zero_token_cap_denies_dispatch_without_creating_rows(monkeypatch):
    (student,) = _students()
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        with monkeypatch.context() as patch:
            provider = _mock_provider(client, patch, student)
            for scope in ("GLOBAL", "STUDENT"):
                with patch.context() as scenario:
                    scenario.setattr(settings, f"NINEROUTER_{scope}_DAILY_TOKENS", 0)
                    assert (await _propose(provider))["source"] == _FALLBACK, scope
                assert calls == [], scope
                assert _ledger() == ({}, {}), scope


@pytest.mark.asyncio
async def test_provider_accounts_reported_overrun_before_any_retry(monkeypatch, caplog):
    (student,) = _students()
    actual = _PROVIDER_HELD + 700
    calls = []
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_TOKENS", _PROVIDER_HELD)
    monkeypatch.setattr(settings, "NINEROUTER_STUDENT_DAILY_TOKENS", _PROVIDER_HELD)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            429,
            headers={"Retry-After": "0"},
            json={"usage": {"prompt_tokens": actual, "completion_tokens": 0}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        with monkeypatch.context() as patch:
            provider = _mock_provider(client, patch, student, retries=1)
            assert (await _propose(provider))["source"] == _FALLBACK
            assert (await _propose(provider))["source"] == _FALLBACK

    assert len(calls) == 1
    counters, reservations = _ledger()
    (ticket,) = reservations
    assert counters == _pair(student, 1, actual)
    assert reservations == {ticket: (student, _DAY, _PROVIDER_HELD, actual)}
    assert f"token overrun: reserved={_PROVIDER_HELD} reported={actual}" in caplog.text
    assert str(student) not in caplog.text


@pytest.mark.asyncio
async def test_provider_transport_timeout_leaves_full_hold(monkeypatch):
    (student,) = _students()
    dispatched = []

    def handler(request: httpx.Request) -> httpx.Response:
        dispatched.append(_ledger())
        raise httpx.ReadTimeout("synthetic read timeout", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        with monkeypatch.context() as patch:
            provider = _mock_provider(client, patch, student)
            result = await _propose(provider)

    assert result["source"] == _FALLBACK
    ((_, tickets),) = dispatched
    (ticket,) = tickets
    assert isinstance(ticket, UUID)
    assert _ledger() == dispatched[0] == (
        _pair(student, 1, _PROVIDER_HELD), {ticket: (student, _DAY, _PROVIDER_HELD, None)}
    )


@pytest.mark.asyncio
async def test_provider_retry_holds_distinct_tickets_and_charges_before_parsing_choices(
    monkeypatch,
):
    (student,) = _students()
    # Snapshots at dispatch prove that each HTTP attempt already has its own
    # independently committed hold. The failed request has no settlement.
    at_dispatch = []

    def handler(_request: httpx.Request) -> httpx.Response:
        at_dispatch.append(_ledger())
        if len(at_dispatch) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(
            200,
            json={
                "usage": {"prompt_tokens": 25, "completion_tokens": 12, "total_tokens": 37},
                "choices": [{"message": {"content": "invalid JSON"}}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        with monkeypatch.context() as patch:
            provider = _mock_provider(client, patch, student, retries=1)
            result = await _propose(provider)

    assert result["source"] == _FALLBACK
    assert len(at_dispatch) == 2
    first_counters, first_tickets = at_dispatch[0]
    second_counters, second_tickets = at_dispatch[1]
    (first,) = first_tickets
    (second,) = second_tickets.keys() - first_tickets.keys()
    assert isinstance(first, UUID) and isinstance(second, UUID)
    held = (student, _DAY, _PROVIDER_HELD, None)
    assert first_tickets == {first: held}
    assert second_tickets == {first: held, second: held}
    assert first_counters == _pair(student, 1, _PROVIDER_HELD)
    assert second_counters == _pair(student, 2, 2 * _PROVIDER_HELD)
    assert _ledger() == (
        _pair(student, 2, _PROVIDER_HELD + 37),
        {first: held, second: (student, _DAY, _PROVIDER_HELD, 37)},
    )
