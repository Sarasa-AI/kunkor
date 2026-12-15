"""Identity module database repository.

Handles PostgreSQL persistence for student profiles, guardian consent, and student context.
"""

import json
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row

from app.core.field_encryption import encrypt_field, legacy_columns, restore_fields

_STUDENT_NAMES = ("telegram_username", "first_name")
_LOCK_STUDENT_ID = """
    SELECT id FROM students
    WHERE telegram_chat_id = %s AND telegram_user_id = %s
    FOR NO KEY UPDATE;
"""


def _student_name_columns(conn: psycopg.Connection[Any]) -> str:
    # SQL fragments are fixed; only their presence depends on the schema.
    columns = "telegram_username_enc, first_name_enc"
    if legacy_columns(conn, "students"):
        columns += (
            ", CASE WHEN telegram_username_enc IS NULL THEN telegram_username END"
            " AS telegram_username"
            ", CASE WHEN first_name_enc IS NULL THEN first_name END AS first_name"
        )
    return columns


class IdentityRepository:
    """PostgreSQL data access layer for student identity and profile."""

    @staticmethod
    def get_or_create_student(
        conn: psycopg.Connection[Any],
        telegram_chat_id: int,
        telegram_user_id: Optional[int] = None,
        telegram_username: Optional[str] = None,
        first_name: Optional[str] = None,
    ) -> UUID:
        """Create a private mapping and audit it in the caller's transaction."""
        if (
            type(telegram_chat_id) is not int
            or type(telegram_user_id) is not int
            or not 0 < telegram_user_id < 2**63
            or telegram_chat_id != telegram_user_id
        ):
            raise ValueError("Invalid private Telegram identity")
        identity = (telegram_chat_id, telegram_user_id)
        names = (telegram_username, first_name)
        # Ciphertext columns no longer enforce the former text type and size limit.
        if any(
            name is not None and (not isinstance(name, str) or len(name) > 100 or "\x00" in name)
            for name in names
        ):
            raise ValueError("Invalid Telegram identity metadata")
        writes_legacy = legacy_columns(conn, "students")
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_LOCK_STUDENT_ID, identity)
            row = cur.fetchone()
            if row is None:
                new_id = uuid4()
                encrypted = tuple(
                    encrypt_field("students", field, new_id, value)
                    for field, value in zip(_STUDENT_NAMES, names)
                )
                legacy_names = ", telegram_username, first_name" if writes_legacy else ""
                legacy_values = ", %s, %s" if writes_legacy else ""
                # Either Telegram identifier's unique index can detect a racing insert.
                cur.execute(
                    f"""
                    WITH created AS (INSERT INTO students (
                        id, telegram_chat_id, telegram_user_id,
                        telegram_username_enc, first_name_enc{legacy_names}
                    )
                    VALUES (%s, %s, %s, %s, %s{legacy_values})
                    ON CONFLICT DO NOTHING
                    RETURNING id), audited AS (
                        INSERT INTO audit_events
                            (student_id, action, resource_type, resource_id, metadata)
                        SELECT id, 'student.identity.created', 'student', id::text, '{{}}'::jsonb
                        FROM created RETURNING id
                    ) SELECT id FROM created;
                    """,
                    (new_id, *identity, *encrypted, *(names if writes_legacy else ())),
                )
                created = cur.fetchone()
                if created is not None:
                    return UUID(str(created["id"]))

                # An insert that loses the race must bind ciphertext to the winning row ID.
                # Resolve both Telegram identifiers before changing anything.
                cur.execute(_LOCK_STUDENT_ID, identity)
                row = cur.fetchone()
                if row is None:
                    raise ValueError("Telegram identity mapping conflict")

            student_id = UUID(str(row["id"]))
            assignments = ["updated_at = NOW()"]
            params: list[Any] = []
            fields = []
            for field, value in zip(_STUDENT_NAMES, names):
                if value is not None:
                    fields.append(field)
                    assignments.append(f"{field}_enc = %s")
                    params.append(encrypt_field("students", field, student_id, value))
                    if writes_legacy:
                        assignments.append(f"{field} = %s")
                        params.append(value)
            cur.execute(
                f"UPDATE students SET {', '.join(assignments)} WHERE id = %s;",
                (*params, student_id),
            )
            if fields:
                IdentityRepository.record_audit_event(
                    conn,
                    student_id,
                    "student.identity_metadata.updated",
                    "student",
                    str(student_id),
                    {"fields": fields},
                )
            return student_id

    @staticmethod
    def get_student_by_id(
        conn: psycopg.Connection[Any],
        student_id: UUID,
    ) -> Optional[dict[str, Any]]:
        """Get the basic profile by an already-authorized student ID."""
        name_columns = _student_name_columns(conn)
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""
                SELECT id, telegram_chat_id, telegram_user_id, {name_columns},
                       created_at, updated_at
                FROM students
                WHERE id = %s;
                """,
                (student_id,),
            )
            row = cur.fetchone()
            return restore_fields(row, "students", *_STUDENT_NAMES) if row else None

    @staticmethod
    def get_student_by_telegram_id(
        conn: psycopg.Connection[Any],
        telegram_user_id: int,
        telegram_chat_id: int,
    ) -> Optional[UUID]:
        """Get student ID by Telegram credentials."""
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT id FROM students WHERE telegram_user_id = %s AND telegram_chat_id = %s;",
                (telegram_user_id, telegram_chat_id),
            )
            row = cur.fetchone()
            if row:
                return UUID(str(row["id"]))
            return None

    @staticmethod
    def update_student_profile(
        conn: psycopg.Connection[Any],
        student_id: UUID,
        grade: Optional[str] = None,
        track: Optional[str] = None,
        guardian_consent: Optional[bool] = None,
    ) -> None:
        """Update student profile fields. Only provided fields are updated."""
        if guardian_consent is not None and type(guardian_consent) is not bool:
            raise ValueError("guardian_consent must be a boolean.")
        updates = []
        params: list[Any] = []
        if grade is not None:
            updates.append("grade = %s")
            params.append(grade)
        if track is not None:
            updates.append("track = %s")
            params.append(track)
        if guardian_consent is not None:
            updates.append("guardian_consent = %s")
            params.append(guardian_consent)
        if not updates:
            return
        updates.append("updated_at = NOW()")
        params.append(student_id)

        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE students SET {', '.join(updates)} WHERE id = %s;",
                tuple(params),
            )
            if cur.rowcount:
                changes = {
                    name: value
                    for name, value in (
                        ("grade", grade),
                        ("track", track),
                        ("guardian_consent", guardian_consent),
                    )
                    if value is not None
                }
                IdentityRepository.record_audit_event(
                    conn,
                    student_id,
                    "student.profile.update",
                    "student_profile",
                    str(student_id),
                    {"changes": changes},
                )

    @staticmethod
    def get_student_profile(
        conn: psycopg.Connection[Any],
        student_id: UUID,
    ) -> Optional[dict[str, Any]]:
        """Get full student profile including grade, track, and consent."""
        name_columns = _student_name_columns(conn)
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""
                SELECT id, telegram_chat_id, telegram_user_id, {name_columns},
                       grade, track, guardian_consent, created_at, updated_at
                FROM students
                WHERE id = %s;
                """,
                (student_id,),
            )
            row = cur.fetchone()
            return restore_fields(row, "students", *_STUDENT_NAMES) if row else None

    @staticmethod
    def get_student_context(
        conn: psycopg.Connection[Any],
        student_id: UUID,
    ) -> Optional[dict[str, Any]]:
        """Load structured Student Context for Orchestrator consumption.

        Returns a read-model combining profile, latest intake slots, active plan summary,
        and progress history summary.
        """
        name_columns = _student_name_columns(conn)
        with conn.cursor(row_factory=dict_row) as cur:
            # 1. Student profile
            cur.execute(
                f"""
                SELECT id, telegram_chat_id, telegram_user_id, {name_columns},
                       grade, track, guardian_consent, created_at
                FROM students
                WHERE id = %s;
                """,
                (student_id,),
            )
            student = cur.fetchone()
            if not student:
                return None
            restore_fields(student, "students", *_STUDENT_NAMES)

            # 2. Latest intake session
            legacy_slots = (
                ", CASE WHEN slots_enc IS NULL THEN slots END AS slots"
                if legacy_columns(conn, "intake_sessions") else ""
            )
            cur.execute(
                f"""
                SELECT id, current_step, slots_enc{legacy_slots},
                       is_completed, created_at, updated_at
                FROM intake_sessions
                WHERE student_id = %s
                ORDER BY created_at DESC
                LIMIT 1;
                """,
                (student_id,),
            )
            intake = cur.fetchone()
            if intake:
                restore_fields(intake, "intake_sessions", "slots")
                if isinstance(intake.get("slots"), str):
                    intake["slots"] = json.loads(intake["slots"])

            # 3. Active study plan. The student-safe view never uses raw_proposal.
            legacy_plan_slots = (
                ", CASE WHEN intake_slots_enc IS NULL THEN intake_slots END AS intake_slots"
                if legacy_columns(conn, "study_plans") else ""
            )
            cur.execute(
                f"""
                SELECT id, student_id, revision_no, stage_code, status,
                       engine_version, rule_set_version, intake_slots_enc{legacy_plan_slots},
                       created_at
                FROM study_plans
                WHERE student_id = %s AND status = 'active'
                ORDER BY revision_no DESC
                LIMIT 1;
                """,
                (student_id,),
            )
            plan = cur.fetchone()
            if plan:
                restore_fields(plan, "study_plans", "intake_slots")
                cur.execute(
                    """
                    SELECT id, plan_id, student_id, item_order, resource_version_id,
                           stage_code, duration_minutes, prerequisites
                    FROM study_plan_items
                    WHERE plan_id = %s AND student_id = %s
                    ORDER BY item_order ASC;
                    """,
                    (plan["id"], student_id),
                )
                items = [dict(r) for r in cur.fetchall()]
                for it in items:
                    if isinstance(it.get("prerequisites"), str):
                        it["prerequisites"] = json.loads(it["prerequisites"])
                plan["items"] = items
            else:
                plan = None

            # 4. Progress history summary
            cur.execute(
                """
                SELECT count(*) as total_logs,
                       max(completion_rate) as max_rate,
                       min(completion_rate) as min_rate,
                       avg(completion_rate) as avg_rate,
                       max(created_at) as last_progress_at
                FROM daily_progress_logs
                WHERE student_id = %s;
                """,
                (student_id,),
            )
            progress_summary = cur.fetchone()
            if progress_summary:
                progress_summary = dict(progress_summary)
            else:
                progress_summary = {
                    "total_logs": 0,
                    "max_rate": None,
                    "min_rate": None,
                    "avg_rate": None,
                    "last_progress_at": None,
                }

            return {
                "student": student,
                "intake": intake,
                "active_plan": plan,
                "progress_summary": progress_summary,
                "loaded_at": datetime.now(timezone.utc).isoformat(),
            }

    @staticmethod
    def record_audit_event(
        conn: psycopg.Connection[Any],
        student_id: UUID,
        action: str,
        resource_type: str,
        resource_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> UUID:
        """Record audit event for sensitive identity/profile changes."""
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                INSERT INTO audit_events (
                    student_id, action, resource_type, resource_id, metadata
                )
                VALUES (%s, %s, %s, %s, %s::jsonb)
                RETURNING id;
                """,
                (student_id, action, resource_type, resource_id, json.dumps(metadata or {})),
            )
            row = cur.fetchone()
            assert row is not None
            return UUID(str(row["id"]))

    @staticmethod
    def list_students(
        conn: psycopg.Connection[Any],
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List students with basic info for an already-authorized administrator."""
        name_columns = _student_name_columns(conn)
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""
                SELECT id, telegram_chat_id, {name_columns},
                       grade, track, guardian_consent, created_at, updated_at
                FROM students
                ORDER BY created_at DESC
                LIMIT %s OFFSET %s;
                """,
                (limit, offset),
            )
            return [restore_fields(row, "students", *_STUDENT_NAMES) for row in cur.fetchall()]
