"""Deterministic concurrency and replay regressions on real PostgreSQL.

Each race is driven to a known interleaving with an explicit lock or barrier rather
than by sleeping and hoping. The point is to prove the invariants hold on a real
server: an idempotency key yields exactly one winner, a consumed erasure
authorization cannot be replayed, and quota reservation contention never overshoots
its cap or resurrects counters for an erased identity.

These run against the harness database and need a disposable ``*_test`` DSN.
"""

import random
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

from app.core import ai_usage as usage
from app.core.config import settings
from app.core.db import get_connection_string, get_db_connection
from scripts.student_retention import (
    create_retention_authorization,
    execute_student_erasure,
)

TEST_DSN = get_connection_string(test=True)


def _new_student(conn, inactive_days: int = 200) -> UUID:
    chat_id = random.randint(100000000, 999999999)
    row = conn.execute(
        "INSERT INTO students (telegram_chat_id, telegram_user_id, created_at, updated_at) "
        "VALUES (%s, %s, NOW() - (%s || ' days')::INTERVAL, "
        "NOW() - (%s || ' days')::INTERVAL) RETURNING id",
        (chat_id, chat_id, inactive_days, inactive_days),
    ).fetchone()
    return UUID(str(row["id"]))


# ---------------------------------------------------------------------------
# Idempotency key contention
# ---------------------------------------------------------------------------


def test_concurrent_idempotency_key_has_exactly_one_winner():
    """N concurrent identical requests must record exactly one key holder."""
    key = f"race-key-{uuid4()}"
    racers = 8
    barrier = threading.Barrier(racers)

    def attempt(_):
        with psycopg.connect(TEST_DSN) as conn:
            barrier.wait(timeout=10)
            row = conn.execute(
                """
                INSERT INTO idempotency_keys (student_id, key, request_hash)
                VALUES (NULL, %s, %s)
                ON CONFLICT (
                    key, COALESCE(student_id, '00000000-0000-0000-0000-000000000000'::uuid)
                )
                DO NOTHING
                RETURNING id
                """,
                (key, "race-hash"),
            ).fetchone()
            conn.commit()
            return row is not None

    with ThreadPoolExecutor(max_workers=racers) as pool:
        results = list(pool.map(attempt, range(racers)))

    assert sum(results) == 1, results
    with psycopg.connect(TEST_DSN) as conn:
        stored = conn.execute(
            "SELECT COUNT(*) AS c FROM idempotency_keys WHERE key = %s", (key,)
        ).fetchone()
        assert stored[0] == 1
        conn.execute("DELETE FROM idempotency_keys WHERE key = %s", (key,))
        conn.commit()


def test_concurrent_conflicting_idempotency_payloads_only_one_persists():
    """Losing racers must not overwrite the winner's request hash."""
    key = f"race-conflict-{uuid4()}"
    racers = 6
    barrier = threading.Barrier(racers)
    hashes = [f"hash-{i}" for i in range(racers)]

    def attempt(index):
        with psycopg.connect(TEST_DSN) as conn:
            barrier.wait(timeout=10)
            row = conn.execute(
                """
                INSERT INTO idempotency_keys (student_id, key, request_hash)
                VALUES (NULL, %s, %s)
                ON CONFLICT (
                    key, COALESCE(student_id, '00000000-0000-0000-0000-000000000000'::uuid)
                )
                DO NOTHING
                RETURNING request_hash
                """,
                (key, hashes[index]),
            ).fetchone()
            conn.commit()
            return row[0] if row else None

    with ThreadPoolExecutor(max_workers=racers) as pool:
        winners = [r for r in pool.map(attempt, range(racers)) if r is not None]

    assert len(winners) == 1, winners
    with psycopg.connect(TEST_DSN) as conn:
        stored = conn.execute(
            "SELECT request_hash FROM idempotency_keys WHERE key = %s", (key,)
        ).fetchone()
        assert stored[0] == winners[0]
        conn.execute("DELETE FROM idempotency_keys WHERE key = %s", (key,))
        conn.commit()


# ---------------------------------------------------------------------------
# Erasure authorization contention and replay
# ---------------------------------------------------------------------------


def test_concurrent_erasure_authorization_race_produces_single_erasure():
    """Two concurrent erasures of one student cannot both succeed."""
    with get_db_connection(test=True) as conn:
        student_id = _new_student(conn)
        conn.commit()
        with conn.transaction():
            _, token = create_retention_authorization(
                conn, student_id, "race-operator", retention_days=30
            )

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def erase_attempt():
        try:
            with psycopg.connect(TEST_DSN, row_factory=dict_row) as conn:
                barrier.wait(timeout=10)
                with conn.transaction():
                    conn.execute(
                        "SELECT execute_student_retention_erasure(%s, %s, %s)",
                        (student_id, 30, token),
                    )
            with lock:
                outcomes.append("erased")
        except psycopg.Error as exc:
            with lock:
                outcomes.append(getattr(exc, "sqlstate", "error"))

    threads = [threading.Thread(target=erase_attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    # Exactly one winner; the loser must be refused, never silently succeed twice.
    assert outcomes.count("erased") == 1, outcomes
    assert len(outcomes) == 2
    refused = [o for o in outcomes if o != "erased"][0]
    assert refused in {"P0002", "42501"}, outcomes

    with get_db_connection(test=True) as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM students WHERE id = %s", (student_id,)
        ).fetchone()["c"] == 0


def test_consumed_authorization_cannot_be_replayed_after_reinsert():
    """Even if the identity were recreated, the old token must not work again."""
    with get_db_connection(test=True) as conn:
        student_id = _new_student(conn)
        conn.commit()
        with conn.transaction():
            _, token = create_retention_authorization(
                conn, student_id, "replay-operator", retention_days=30
            )
            execute_student_erasure(conn, student_id, 30, token)

        # Recreate the same Telegram identity as a brand-new student row.
        new_id = _new_student(conn)
        conn.commit()

        # The stale token belongs to a purged ledger; nothing is consumable.
        with pytest.raises(psycopg.Error) as excinfo:
            with conn.transaction():
                execute_student_erasure(conn, new_id, 30, token)
        assert getattr(excinfo.value, "sqlstate", None) == "42501"

        # And the original identity stays gone.
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM students WHERE id = %s", (student_id,)
        ).fetchone()["c"] == 0
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM retention_erasure_authorizations "
            "WHERE student_id = %s", (student_id,)
        ).fetchone()["c"] == 0
        conn.execute("DELETE FROM students WHERE id = %s", (new_id,))
        conn.commit()


# ---------------------------------------------------------------------------
# Quota reservation contention
# ---------------------------------------------------------------------------


@pytest.fixture
def quota_store(monkeypatch):
    monkeypatch.setattr(settings, "NINEROUTER_ATTEMPT_COST_CEILING_USD", Decimal("0.01"))
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_CALLS", 10000)
    monkeypatch.setattr(settings, "NINEROUTER_STUDENT_DAILY_CALLS", 10000)
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_TOKENS", 100_000)
    monkeypatch.setattr(settings, "NINEROUTER_STUDENT_DAILY_TOKENS", 100_000)
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_RESERVED_USD", Decimal("100"))
    monkeypatch.setattr(settings, "NINEROUTER_STUDENT_DAILY_RESERVED_USD", Decimal("100"))
    with get_db_connection(test=True) as conn:
        conn.execute("DELETE FROM ai_daily_usage")
        conn.commit()
    yield
    with get_db_connection(test=True) as conn:
        conn.execute("DELETE FROM ai_daily_usage")
        conn.commit()


def _committed_student() -> UUID:
    with get_db_connection(test=True) as conn:
        student_id = _new_student(conn)
        conn.commit()
    return student_id


def test_quota_contention_never_exceeds_cap(quota_store, monkeypatch):
    """Overlapping reservations must stop exactly at the cap, never above it."""
    students = [_committed_student() for _ in range(10)]
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_CALLS", 4)

    with ThreadPoolExecutor(max_workers=10) as pool:
        accepted = list(pool.map(lambda sid: usage.reserve_daily_attempt(sid, 10, 10), students))

    assert sum(ticket is not None for ticket in accepted) == 4, accepted
    with get_db_connection(test=True) as conn:
        row = conn.execute(
            "SELECT attempts FROM ai_daily_usage WHERE scope_key = 'global'"
        ).fetchone()
        assert row["attempts"] == 4
        conn.execute("DELETE FROM students WHERE id = ANY(%s)", (students,))
        conn.commit()


def test_student_cap_is_enforced_under_concurrency(quota_store, monkeypatch):
    """One student's own cap holds even when many reservations overlap."""
    student_id = _committed_student()
    monkeypatch.setattr(settings, "NINEROUTER_STUDENT_DAILY_CALLS", 3)

    with ThreadPoolExecutor(max_workers=8) as pool:
        accepted = list(pool.map(
            lambda sid: usage.reserve_daily_attempt(sid, 10, 10), [student_id] * 8
        ))

    assert sum(ticket is not None for ticket in accepted) == 3, accepted
    with get_db_connection(test=True) as conn:
        row = conn.execute(
            "SELECT attempts FROM ai_daily_usage WHERE scope_key = %s",
            (f"student:{student_id}",),
        ).fetchone()
        assert row["attempts"] == 3
        conn.execute("DELETE FROM students WHERE id = %s", (student_id,))
        conn.commit()


def test_reservation_and_erasure_do_not_resurrect_counters(quota_store):
    """A reservation racing an erasure must never leave a counter for a gone student.

    Both paths take the quota advisory lock, so they serialize. Whichever order they
    arrive in, the end state must contain no ''student:<uuid>'' row once the student
    row is gone.
    """
    student_id = _committed_student()
    with get_db_connection(test=True) as conn:
        conn.execute(
            "INSERT INTO ai_daily_usage (usage_day, scope_key, attempts) "
            "VALUES (CURRENT_DATE, %s, 1) ON CONFLICT DO NOTHING",
            (f"student:{student_id}",),
        )
        conn.commit()
        with conn.transaction():
            _, token = create_retention_authorization(
                conn, student_id, "race-quota-operator", retention_days=30
            )

    barrier = threading.Barrier(2)

    def reserve():
        barrier.wait(timeout=10)
        for _ in range(20):
            usage.reserve_daily_attempt(student_id, 10, 10)

    def erase():
        barrier.wait(timeout=10)
        with psycopg.connect(TEST_DSN, row_factory=dict_row) as conn:
            with conn.transaction():
                conn.execute(
                    "SELECT execute_student_retention_erasure(%s, %s, %s)",
                    (student_id, 30, token),
                )

    threads = [threading.Thread(target=reserve), threading.Thread(target=erase)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    with get_db_connection(test=True) as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM students WHERE id = %s", (student_id,)
        ).fetchone()["c"] == 0
        # The decisive invariant: no per-student counter survives its subject.
        leftover = conn.execute(
            "SELECT COUNT(*) AS c FROM ai_daily_usage WHERE scope_key = %s",
            (f"student:{student_id}",),
        ).fetchone()["c"]
        assert leftover == 0
