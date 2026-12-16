"""Prove populated expansion, verified cutover and key retirement on real PostgreSQL."""

from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.core.field_encryption import (
    PROTECTED_FIELDS,
    InMemoryKeyProvider,
    KeyNotFoundError,
    decrypt_field,
    envelope_kid,
)
from app.modules.consultation.repository import ConsultationRepository
from app.modules.identity.repository import IdentityRepository
from scripts.migrate import apply_migrations, rollback_migrations
from scripts.migrate_check import require_test_database
from scripts.student_retention import create_retention_authorization, execute_student_erasure
from tests.conftest import TEST_DB_URL

OLD = "kunkor-field-v1:old-test"
NEW = "kunkor-field-v1:new-test"
MARKER = "Synthetic migration marker: محرمانه"


@pytest.fixture
def stage_dsn():
    require_test_database(TEST_DB_URL)
    name = f"kunkor_fle_{uuid4().hex}_test"
    target = make_conninfo(TEST_DB_URL, dbname=name)
    require_test_database(target)
    with psycopg.connect(TEST_DB_URL, autocommit=True) as admin:
        assert admin.info.server_version // 10000 == 16
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        try:
            yield target
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def _expected():
    return {
        "students": {"first_name": MARKER, "telegram_username": "synthetic_migration_fixture"},
        "daily_progress_logs": {"student_notes": MARKER},
        "outbox_events": {"payload": {"message_text": MARKER}},
        "intake_sessions": {"slots": {"goal_code": "review"}},
        "study_plans": {"intake_slots": {"grade": "G12"}, "raw_proposal": {"items": []}},
    }


def _legacy_rows(conn):
    chat = 97001
    ids = {table: uuid4() for table in PROTECTED_FIELDS}
    values = _expected()
    student = ids["students"]
    plan = ids["study_plans"]
    conn.execute(
        "INSERT INTO students (id, telegram_chat_id, telegram_user_id, first_name, "
        "telegram_username) VALUES (%s,%s,%s,%s,%s)",
        (student, chat, chat, MARKER, values["students"]["telegram_username"]),
    )
    conn.execute(
        "INSERT INTO study_plans (id, student_id, revision_no, stage_code, raw_proposal, "
        "intake_slots) VALUES (%s,%s,1,'konkur',%s,%s)",
        (
            plan,
            student,
            Jsonb(values["study_plans"]["raw_proposal"]),
            Jsonb(values["study_plans"]["intake_slots"]),
        ),
    )
    conn.execute(
        "INSERT INTO daily_progress_logs (id, student_id, plan_id, revision_no, student_notes) "
        "VALUES (%s,%s,%s,1,%s)",
        (ids["daily_progress_logs"], student, plan, MARKER),
    )
    conn.execute(
        "INSERT INTO intake_sessions (id, student_id, slots) VALUES (%s,%s,%s)",
        (ids["intake_sessions"], student, Jsonb(values["intake_sessions"]["slots"])),
    )
    conn.execute(
        "INSERT INTO outbox_events (id, student_id, event_type, aggregate_type, aggregate_id, "
        "payload) VALUES (%s,%s,'TELEGRAM_MESSAGE_REQUESTED','student',%s,%s)",
        (ids["outbox_events"], student, str(student), Jsonb(values["outbox_events"]["payload"])),
    )
    return ids


def _assert_envelopes(conn, ids, key, provider, *, head):
    for table, values in _expected().items():
        row = conn.execute(
            sql.SQL("SELECT * FROM {} WHERE id=%s").format(sql.Identifier(table)),
            (ids[table],),
        ).fetchone()
        assert row is not None
        for field, value in values.items():
            assert (field not in row) is head
            blob = row[f"{field}_enc"]
            assert isinstance(blob, bytes)
            assert MARKER.encode() not in blob
            assert envelope_kid(blob) == key
            assert decrypt_field(table, field, ids[table], blob, provider=provider) == value


def test_staged_backfill_cutover_rotation_erasure(stage_dsn, monkeypatch):
    from scripts.field_encryption_maintenance import backfill, rewrap, verify

    first = InMemoryKeyProvider({OLD: bytes([11] * 32)}, OLD)
    both = InMemoryKeyProvider({OLD: bytes([11] * 32), NEW: bytes([22] * 32)}, NEW)
    second = InMemoryKeyProvider({NEW: bytes([22] * 32)}, NEW)
    monkeypatch.setattr("app.core.field_encryption.key_provider", lambda: first)
    assert apply_migrations(stage_dsn, steps=15) == 15
    with psycopg.connect(stage_dsn, row_factory=dict_row) as conn:
        ids = _legacy_rows(conn)
        student = ids["students"]
        plan_ref = str(ids["study_plans"])
        cached = {
            "status": "plan_generated",
            "plan_id": plan_ref,
            "plan": {"intake_slots": {"probe": MARKER}},
        }
        conn.execute(
            "INSERT INTO idempotency_keys (student_id, key, request_hash, response_body) "
            "VALUES (%s,'intake:legacy',%s,%s), (%s,'progress:legacy',%s,%s)",
            (
                student,
                "a" * 64,
                Jsonb(cached),
                student,
                "b" * 64,
                Jsonb({"status": "plan_revised", "plan_id": plan_ref, "response_text": MARKER}),
            ),
        )
        profile = IdentityRepository.get_student_profile(conn, student)
        assert profile is not None and profile["first_name"] == MARKER
        intake = ConsultationRepository.get_active_intake_session(conn, student)
        assert intake is not None and intake["slots"] == {"goal_code": "review"}
        assert conn.execute("SELECT slots_enc FROM intake_sessions").fetchone()["slots_enc"] is None
        dual = IdentityRepository.get_or_create_student(conn, 97002, 97002, "dual", MARKER)
        row = conn.execute("SELECT first_name, first_name_enc FROM students WHERE id=%s", (dual,))
        legacy = row.fetchone()
        assert legacy is not None and legacy["first_name"] == MARKER
        assert decrypt_field("students", "first_name", dual, legacy["first_name_enc"]) == MARKER
    with pytest.raises(psycopg.Error):
        apply_migrations(stage_dsn)
    backfill(stage_dsn, batch_size=1, provider=first)
    backfill(stage_dsn, batch_size=1, provider=first)
    verify(stage_dsn, batch_size=1, provider=first)
    with psycopg.connect(stage_dsn, row_factory=dict_row) as conn:
        _assert_envelopes(conn, ids, OLD, first, head=False)
        old_blob = conn.execute(
            "SELECT raw_proposal_enc FROM study_plans WHERE id=%s",
            (ids["study_plans"],),
        ).fetchone()["raw_proposal_enc"]
    assert apply_migrations(stage_dsn, steps=1) == 1
    with psycopg.connect(stage_dsn, row_factory=dict_row) as conn:
        _assert_envelopes(conn, ids, OLD, first, head=True)
        snapshots = conn.execute(
            "SELECT key, response_body FROM idempotency_keys WHERE student_id=%s", (student,)
        ).fetchall()
        by_key = {row["key"]: row["response_body"] for row in snapshots}
        assert by_key["intake:legacy"] == {"status": "plan_generated", "plan_id": plan_ref}
        assert by_key["progress:legacy"] == {
            "status": "plan_revised",
            "plan_id": plan_ref,
            "_render_response_text": True,
        }
    with pytest.raises(psycopg.Error):
        rollback_migrations(stage_dsn)
    rewrap(stage_dsn, batch_size=1, provider=both)
    rewrap(stage_dsn, batch_size=1, provider=both)
    with pytest.raises(KeyNotFoundError):
        decrypt_field("study_plans", "raw_proposal", ids["study_plans"], old_blob, provider=second)
    with psycopg.connect(stage_dsn, row_factory=dict_row) as conn:
        _assert_envelopes(conn, ids, NEW, second, head=True)
        for statement, obj in (
            ("UPDATE study_plans SET stage_code='upper_secondary' WHERE id=%s", ids["study_plans"]),
            (
                "UPDATE daily_progress_logs SET duration_spent_minutes=7 WHERE id=%s",
                ids["daily_progress_logs"],
            ),
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with conn.transaction():
                    conn.execute(statement, (obj,))
        with conn.transaction():
            _, token = create_retention_authorization(conn, student, "synthetic-rotation", 0)
            execute_student_erasure(conn, student, 0, token)
        for table in PROTECTED_FIELDS:
            assert (
                conn.execute(
                    sql.SQL("SELECT count(*) AS n FROM {} WHERE id=%s").format(
                        sql.Identifier(table)
                    ),
                    (ids[table],),
                ).fetchone()["n"]
                == 0
            )
        with pytest.raises(psycopg.Error) as replay:
            with conn.transaction():
                execute_student_erasure(conn, student, 0, token)
        assert replay.value.sqlstate in {"P0002", "42501"}
