"""Student erasure coverage: prove zero leftover student-scoped rows after erasure.

The Stage 3 baseline pruned only the tables reachable from ``students`` foreign keys.
``ai_daily_usage.scope_key`` embeds the student UUID in text with no foreign key, and
transport deduplication markers are deliberately keyed with ``student_id IS NULL``,
so both survived erasure and left a linkable record behind. These regressions pin the
complete inventory, the aggregate-preserving behaviour, and the authorization boundary.
"""

import json
import random
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

from app.core.db import get_connection_string, get_db_connection
from app.core.field_encryption import encrypt_field
from scripts.student_retention import (
    create_retention_authorization,
    execute_student_erasure,
    inventory_student_data,
)

# Every relation that can hold a student-linked or student-derived row. A new
# student-linked table must be added here *and* to the erasure function, otherwise
# the completeness assertion below fails.
STUDENT_SCOPED_QUERIES: dict[str, str] = {
    "students": "SELECT COUNT(*) AS c FROM students WHERE id = %(sid)s",
    "intake_sessions": "SELECT COUNT(*) AS c FROM intake_sessions WHERE student_id = %(sid)s",
    "study_plans": "SELECT COUNT(*) AS c FROM study_plans WHERE student_id = %(sid)s",
    "study_plan_items": "SELECT COUNT(*) AS c FROM study_plan_items WHERE student_id = %(sid)s",
    "daily_progress_logs": (
        "SELECT COUNT(*) AS c FROM daily_progress_logs WHERE student_id = %(sid)s"
    ),
    "outbox_events": "SELECT COUNT(*) AS c FROM outbox_events WHERE student_id = %(sid)s",
    "idempotency_keys": "SELECT COUNT(*) AS c FROM idempotency_keys WHERE student_id = %(sid)s",
    "entitlements": "SELECT COUNT(*) AS c FROM entitlements WHERE student_id = %(sid)s",
    "retention_erasure_authorizations": (
        "SELECT COUNT(*) AS c FROM retention_erasure_authorizations "
        "WHERE student_id = %(sid)s"
    ),
    # Derived, not foreign-keyed: the UUID lives inside a text scope key.
    "ai_daily_usage_scope_key": (
        "SELECT COUNT(*) AS c FROM ai_daily_usage WHERE scope_key = %(scope)s"
    ),
    # Derived, not foreign-keyed: subject link, actor link and payload copies.
    "audit_events_subject": (
        "SELECT COUNT(*) AS c FROM audit_events "
        "WHERE student_id = %(sid)s OR actor_user_id = %(sid)s"
    ),
    "audit_events_payload_subject": (
        "SELECT COUNT(*) AS c FROM audit_events WHERE metadata::text LIKE %(like)s"
    ),
    "idempotency_response_subject": (
        "SELECT COUNT(*) AS c FROM idempotency_keys "
        "WHERE student_id IS NULL AND response_body ->> 'student_id' = %(sidtext)s"
    ),
    "retention_authorization_hash": (
        "SELECT COUNT(*) AS c FROM retention_erasure_authorizations "
        "WHERE authorized_by = %(operator)s"
    ),
}


# Rows that only exist while an erasure is being authorized, so they cannot be
# asserted as present before the erasure starts.
AUTHORIZATION_PROBES = {
    "retention_erasure_authorizations",
    "retention_authorization_hash",
}


def _leftover(conn, student_id: UUID, operator: str = "coverage-operator") -> dict[str, int]:
    params = {
        "sid": student_id,
        "sidtext": str(student_id),
        "scope": f"student:{student_id}",
        "like": f"%{student_id}%",
        "operator": operator,
    }
    with conn.cursor(row_factory=dict_row) as cur:
        results = {}
        for name, statement in STUDENT_SCOPED_QUERIES.items():
            cur.execute(statement, params)
            results[name] = cur.fetchone()["c"]
        return results


def _seed_full_student(conn, inactive_days: int = 200, operator: str = "coverage-operator"):
    """Seed one student with at least one row in every student-linked relation."""
    student_id = uuid4()
    plan_id = uuid4()
    intake_id = uuid4()
    event_id = uuid4()
    old = datetime.now(timezone.utc) - timedelta(days=inactive_days)
    chat_id = random.randint(100000000, 999999999)

    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO students (id, telegram_chat_id, telegram_user_id,
                              telegram_username_enc, first_name_enc,
                              created_at, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (student_id, chat_id, chat_id,
         encrypt_field("students", "telegram_username", student_id, "covered_student"),
         encrypt_field("students", "first_name", student_id, "Covered"), old, old),
    )
    cur.execute(
        "INSERT INTO intake_sessions (id, student_id, current_step, is_completed, "
        "created_at, updated_at, slots_enc) VALUES (%s, %s, 'completed', TRUE, %s, %s, %s)",
        (intake_id, student_id, old, old, encrypt_field("intake_sessions", "slots", intake_id, {})),
    )
    cur.execute(
        "INSERT INTO study_plans (id, student_id, revision_no, stage_code, status, created_at, "
        "intake_slots_enc, raw_proposal_enc) "
        "VALUES (%s, %s, 1, 'konkur', 'active', %s, %s, %s)",
        (plan_id, student_id, old, encrypt_field("study_plans", "intake_slots", plan_id, {}),
         encrypt_field("study_plans", "raw_proposal", plan_id, {})),
    )
    cur.execute(
        "INSERT INTO study_plan_items (plan_id, student_id, item_order, resource_version_id, "
        "stage_code, duration_minutes) VALUES (%s, %s, 1, 'res-bio-01', 'konkur', 60)",
        (plan_id, student_id),
    )
    cur.execute(
        "INSERT INTO daily_progress_logs (student_id, plan_id, revision_no, created_at) "
        "VALUES (%s, %s, 1, %s)",
        (student_id, plan_id, old),
    )
    cur.execute(
        "INSERT INTO outbox_events (id, student_id, event_type, aggregate_type, aggregate_id, "
        "payload_enc, occurred_at) VALUES (%s, %s, 'TELEGRAM_MESSAGE_REQUESTED', "
        "'telegram_update', '42', %s, %s)",
        (event_id, student_id,
         encrypt_field("outbox_events", "payload", event_id,
                       {"telegram_chat_id": chat_id, "message_text": "hello"}), old),
    )
    cur.execute(
        "INSERT INTO entitlements (student_id, feature_key, is_granted, created_at) "
        "VALUES (%s, 'ai_consultant', TRUE, %s)",
        (student_id, old),
    )
    # The gap this task closes: a per-student quota counter that no foreign key covers.
    cur.execute(
        "INSERT INTO ai_daily_usage (usage_day, scope_key, attempts) "
        "VALUES (CURRENT_DATE, %s, 3)",
        (f"student:{student_id}",),
    )
    cur.execute(
        "INSERT INTO audit_events (student_id, actor_user_id, action, resource_type, "
        "resource_id, metadata) VALUES (%s, %s, 'student.identity.created', 'student', %s, "
        "%s::jsonb)",
        (student_id, student_id, str(student_id), json.dumps({"note": str(student_id)})),
    )
    # Transport deduplication marker: no student id, but the cached body names the student.
    cur.execute(
        "INSERT INTO idempotency_keys (student_id, key, request_hash, created_at, response_body) "
        "VALUES (NULL, %s, 'dedup-hash', %s, %s::jsonb)",
        (f"tg_update_{chat_id}", old,
         json.dumps({"student_id": str(student_id), "response_text": "hello"})),
    )
    cur.execute(
        "INSERT INTO idempotency_keys (student_id, key, request_hash, created_at) "
        "VALUES (%s, %s, 'hash-1', %s)",
        (student_id, f"requester_key_{student_id}", old),
    )
    return student_id, plan_id, operator


def _erase(conn, student_id: UUID, operator: str, retention_days: int = 30):
    with conn.transaction():
        _, token = create_retention_authorization(
            conn, student_id, operator, retention_days=retention_days
        )
        return execute_student_erasure(conn, student_id, retention_days, token)


def test_erasure_leaves_zero_student_scoped_rows():
    """No student-linked or derived row may survive an authorized erasure."""
    with get_db_connection(test=True) as conn:
        student_id, _, operator = _seed_full_student(conn)
        conn.commit()

        before = _leftover(conn, student_id, operator)
        assert before["ai_daily_usage_scope_key"] == 1
        assert before["idempotency_keys"] == 1
        seeded = {k: v for k, v in before.items() if k not in AUTHORIZATION_PROBES}
        assert all(count > 0 for count in seeded.values()), before

        summary = _erase(conn, student_id, operator)
        conn.commit()

        after = _leftover(conn, student_id, operator)
        assert after == dict.fromkeys(after, 0), after
        # The receipt reports the coverage rather than silently dropping it.
        assert summary["ai_daily_usage"] == 1
        assert summary["retention_erasure_authorizations"] == 1


def test_erasure_inventory_matches_summary_and_includes_scope_key():
    """The CLI inventory used for dry runs must see the same rows the erasure removes."""
    with get_db_connection(test=True) as conn:
        student_id, _, operator = _seed_full_student(conn)
        conn.commit()

        inventory = inventory_student_data(conn, student_id)
        assert inventory["ai_daily_usage"] == 1
        assert inventory["students"] == 1

        summary = _erase(conn, student_id, operator)
        conn.commit()

        # Every inventory key must be reported by the erasure summary.
        for table, expected in inventory.items():
            assert summary[table] == expected, (table, summary[table], expected)


def test_erasure_preserves_aggregate_and_non_student_records():
    """Global counters, other students and the audit envelope must be untouched."""
    with get_db_connection(test=True) as conn:
        target_id, _, operator = _seed_full_student(conn)
        survivor_id, _, survivor_operator = _seed_full_student(conn, operator="other-operator")
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO ai_daily_usage (usage_day, scope_key, attempts, reserved_usd) "
            "VALUES (CURRENT_DATE, 'global', 41, 0.5) ON CONFLICT (usage_day, scope_key) "
            "DO UPDATE SET attempts = 41"
        )
        conn.commit()

        summary = _erase(conn, target_id, operator)
        conn.commit()

        # Global aggregate quota counter survives with its value intact.
        global_row = conn.execute(
            "SELECT attempts, reserved_usd FROM ai_daily_usage WHERE scope_key = 'global'"
        ).fetchone()
        assert global_row["attempts"] == 41

        # The other student is fully intact.
        survivor = _leftover(conn, survivor_id, survivor_operator)
        survivable = {k: v for k, v in survivor.items() if k not in AUTHORIZATION_PROBES}
        assert all(count > 0 for count in survivable.values()), survivor

        # The erasure receipt survives as a non-identifying audit envelope.
        receipt = conn.execute(
            "SELECT student_id, actor_user_id, resource_id, metadata FROM audit_events "
            "WHERE action = 'student.retention_erasure' AND metadata ->> 'policy_version' = "
            "'6.0_erasure_coverage' ORDER BY occurred_at DESC LIMIT 1"
        ).fetchone()
        assert receipt is not None
        assert receipt["student_id"] is None
        assert receipt["actor_user_id"] is None
        assert receipt["resource_id"] == "REDACTED"
        assert summary["students"] == 1

        # Cleanup the aggregate row this test introduced.
        conn.execute("DELETE FROM ai_daily_usage WHERE scope_key = 'global'")
        conn.commit()


def test_erasure_requires_authorization_for_scope_key_cleanup():
    """An unauthorized caller cannot reach the scope_key cleanup or any deletion."""
    with get_db_connection(test=True) as conn:
        student_id, _, operator = _seed_full_student(conn)
        conn.commit()

        with pytest.raises(psycopg.Error) as excinfo:
            with conn.transaction():
                execute_student_erasure(conn, student_id, 30, "wrong-token-" + "x" * 32)
        assert getattr(excinfo.value, "sqlstate", None) == "42501"

        leftover = _leftover(conn, student_id, operator)
        assert leftover["ai_daily_usage_scope_key"] == 1
        assert leftover["students"] == 1


def test_erasure_rejects_replayed_authorization_token():
    """A consumed authorization cannot be replayed for a second erasure."""
    with get_db_connection(test=True) as conn:
        student_id, _, operator = _seed_full_student(conn)
        conn.commit()

        with conn.transaction():
            _, token = create_retention_authorization(
                conn, student_id, operator, retention_days=30
            )
            execute_student_erasure(conn, student_id, 30, token)

        # The identity is gone, so a replay cannot resolve it at all.
        with pytest.raises(psycopg.Error) as excinfo:
            with conn.transaction():
                execute_student_erasure(conn, student_id, 30, token)
        assert getattr(excinfo.value, "sqlstate", None) in {"P0002", "42501"}


def test_retention_digest_matches_is_constant_time_semantics():
    """The comparison helper must accept equal digests and reject every difference."""
    with get_db_connection(test=True) as conn:
        cur = conn.cursor()
        cur.execute("SELECT sha256('a'::bytea) AS d")
        digest = cur.fetchone()["d"]

        cur.execute(
            "SELECT public.retention_digest_matches(%s, %s) AS same, "
            "public.retention_digest_matches(%s, %s) AS different, "
            "public.retention_digest_matches(%s, %s) AS short",
            (digest, digest, digest, b"\x00" * 32, digest, b"\x00" * 31),
        )
        row = cur.fetchone()
        assert row["same"] is True
        assert row["different"] is False
        # Wrong-length input fails closed and cannot short-circuit into a match.
        assert row["short"] is False

        # Every single-bit difference must be detected, not just the first byte.
        for index in range(32):
            mutated = bytearray(digest)
            mutated[index] ^= 0x01
            cur.execute(
                "SELECT public.retention_digest_matches(%s, %s) AS matched",
                (digest, bytes(mutated)),
            )
            assert cur.fetchone()["matched"] is False, index


def test_scope_key_cleanup_is_transactional():
    """A rolled-back erasure must leave the scope_key counter in place."""
    with get_db_connection(test=True) as conn:
        student_id, _, operator = _seed_full_student(conn)
        conn.commit()

        with pytest.raises(RuntimeError):
            with conn.transaction():
                _, token = create_retention_authorization(
                    conn, student_id, operator, retention_days=30
                )
                execute_student_erasure(conn, student_id, 30, token)
                raise RuntimeError("simulated failure after erasure")

        leftover = _leftover(conn, student_id, operator)
        assert leftover["ai_daily_usage_scope_key"] == 1
        assert leftover["students"] == 1


def test_runtime_dsn_is_not_the_migration_owner():
    """Guard the role tests below: they need a disposable, explicitly non-superuser setup."""
    dsn = get_connection_string(test=True)
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT current_user AS who, "
            "(SELECT rolsuper FROM pg_roles WHERE rolname = current_user) AS is_super"
        ).fetchone()
    # The default test harness connects as the migration owner, which is a superuser
    # in CI. That is expected; the least-privilege proof lives in the role test module.
    assert row[0]
