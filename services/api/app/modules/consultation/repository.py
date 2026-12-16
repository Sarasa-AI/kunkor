"""Consultation module database repository.

Handles PostgreSQL persistence for students, intake sessions, study plans,
idempotency deduplication, and outbox event enqueueing.
"""

import json
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID, uuid4

import psycopg
from fastapi import HTTPException
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.core.field_encryption import encrypt_field, legacy_columns, restore_fields
from app.schemas.planning import split_study_sessions

_INTAKE_COLUMNS = sql.SQL(
    "id, student_id, current_step, is_completed, created_at, updated_at, slots_enc"
)
_PLAN_COLUMNS = sql.SQL(
    "id, student_id, revision_no, stage_code, status, engine_version, rule_set_version, "
    "created_at, raw_proposal_enc, intake_slots_enc"
)


def _intake_columns(legacy: bool) -> sql.Composed:
    return _INTAKE_COLUMNS + sql.SQL(", slots" if legacy else "")


def _plan_columns(conn: psycopg.Connection[Any]) -> sql.Composed:
    return _PLAN_COLUMNS + sql.SQL(
        ", raw_proposal, intake_slots" if legacy_columns(conn, "study_plans") else ""
    )


def _restore_intake_session(row: dict[str, Any]) -> dict[str, Any]:
    session = restore_fields(row, "intake_sessions", "slots")
    if isinstance(session["slots"], str):
        session["slots"] = json.loads(session["slots"])
    return session


class ConsultationRepository:
    """PostgreSQL data access layer for consultation and planning workflows."""

    @staticmethod
    def get_or_create_student(
        conn: psycopg.Connection[Any],
        telegram_chat_id: int,
        telegram_user_id: Optional[int] = None,
        telegram_username: Optional[str] = None,
        first_name: Optional[str] = None,
    ) -> UUID:
        from app.modules.identity.service import IdentityService

        return IdentityService().get_or_create_student(
            conn, telegram_chat_id, telegram_user_id, telegram_username, first_name
        )

    @staticmethod
    def get_active_intake_session(
        conn: psycopg.Connection[Any],
        student_id: UUID,
    ) -> Optional[dict[str, Any]]:
        columns = _intake_columns(legacy_columns(conn, "intake_sessions"))
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                sql.SQL(
                    """
                    SELECT {} FROM intake_sessions
                    WHERE student_id = %s AND is_completed = FALSE
                    ORDER BY created_at DESC
                    LIMIT 1;
                    """
                ).format(columns),
                (student_id,),
            )
            row = cur.fetchone()
            return _restore_intake_session(row) if row else None

    @staticmethod
    def create_intake_session(
        conn: psycopg.Connection[Any],
        student_id: UUID,
    ) -> dict[str, Any]:
        ConsultationRepository.lock_student(conn, student_id)
        legacy = legacy_columns(conn, "intake_sessions")
        session_id = uuid4()
        slots: dict[str, Any] = {}
        slots_enc = encrypt_field("intake_sessions", "slots", session_id, slots)
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "UPDATE intake_sessions SET is_completed = TRUE "
                "WHERE student_id = %s AND NOT is_completed",
                (student_id,),
            )
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO intake_sessions (id, student_id, current_step, slots_enc{})
                    VALUES (%s, %s, 'stage', %s{})
                    RETURNING {};
                    """
                ).format(
                    sql.SQL(", slots" if legacy else ""),
                    sql.SQL(", %s" if legacy else ""),
                    _intake_columns(legacy),
                ),
                (session_id, student_id, slots_enc) + ((Jsonb(slots),) if legacy else ()),
            )
            row = cur.fetchone()
            assert row is not None
            return _restore_intake_session(row)

    @staticmethod
    def update_intake_session(
        conn: psycopg.Connection[Any],
        session_id: UUID,
        current_step: str,
        slots: dict[str, Any],
        is_completed: bool = False,
        *,
        student_id: UUID,
    ) -> None:
        legacy = legacy_columns(conn, "intake_sessions")
        slots_enc = encrypt_field("intake_sessions", "slots", session_id, slots)
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                sql.SQL(
                    """
                    UPDATE intake_sessions
                    SET current_step = %s, slots_enc = %s{}, is_completed = %s, updated_at = NOW()
                    WHERE id = %s AND student_id = %s;
                    """
                ).format(sql.SQL(", slots = %s" if legacy else "")),
                (current_step, slots_enc)
                + ((Jsonb(slots),) if legacy else ())
                + (is_completed, session_id, student_id),
            )

    @staticmethod
    def get_latest_plan_revision(
        conn: psycopg.Connection[Any],
        student_id: UUID,
    ) -> int:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT MAX(revision_no) AS max_rev
                FROM study_plans
                WHERE student_id = %s;
                """,
                (student_id,),
            )
            row = cur.fetchone()
            if row and row["max_rev"] is not None:
                return int(row["max_rev"])
            return 0

    @staticmethod
    def save_study_plan(
        conn: psycopg.Connection[Any],
        plan_id: UUID,
        student_id: UUID,
        revision_no: int,
        stage_code: str,
        engine_version: str,
        rule_set_version: str,
        raw_proposal: dict[str, Any],
        items: list[dict[str, Any]],
        intake_slots: Optional[dict[str, Any]] = None,
    ) -> UUID:
        ConsultationRepository.lock_student(conn, student_id)
        legacy = legacy_columns(conn, "study_plans")
        slots = intake_slots or {}
        proposal_enc = encrypt_field("study_plans", "raw_proposal", plan_id, raw_proposal)
        slots_enc = encrypt_field("study_plans", "intake_slots", plan_id, slots)
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "WITH changed AS (UPDATE study_plans SET status = 'superseded' "
                "WHERE student_id = %s AND status = 'active' RETURNING id, revision_no) "
                "INSERT INTO audit_events "
                "(student_id, action, resource_type, resource_id, metadata) "
                "SELECT %s, 'study_plan.superseded', 'study_plan', id::text, "
                "jsonb_build_object('revision_no', revision_no) FROM changed",
                (student_id, student_id),
            )
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO study_plans (
                        id, student_id, revision_no, stage_code, status,
                        engine_version, rule_set_version, raw_proposal_enc, intake_slots_enc,
                        created_at{}
                    )
                    VALUES (%s, %s, %s, %s, 'active', %s, %s, %s, %s, clock_timestamp(){});
                    """
                ).format(
                    sql.SQL(", raw_proposal, intake_slots" if legacy else ""),
                    sql.SQL(", %s, %s" if legacy else ""),
                ),
                (
                    plan_id,
                    student_id,
                    revision_no,
                    stage_code,
                    engine_version,
                    rule_set_version,
                    proposal_enc,
                    slots_enc,
                ) + ((Jsonb(raw_proposal), Jsonb(slots)) if legacy else ()),
            )
            for idx, item in enumerate(items):
                cur.execute(
                    """
                    INSERT INTO study_plan_items (
                        plan_id, student_id, item_order, resource_version_id,
                        stage_code, duration_minutes, prerequisites
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb);
                    """,
                    (
                        plan_id,
                        student_id,
                        idx + 1,
                        item["resource_version_id"],
                        item["stage_code"],
                        item["duration_minutes"],
                        json.dumps(item.get("prerequisites", [])),
                    ),
                )
            cur.execute(
                "INSERT INTO audit_events "
                "(student_id, action, resource_type, resource_id, metadata) "
                "VALUES (%s, 'study_plan.activated', 'study_plan', %s, %s::jsonb)",
                (
                    student_id,
                    str(plan_id),
                    json.dumps(
                        {
                            "revision_no": revision_no,
                            "engine_version": engine_version,
                            "rule_set_version": rule_set_version,
                        }
                    ),
                ),
            )
        return plan_id

    @staticmethod
    def enqueue_outbox_event(
        conn: psycopg.Connection[Any],
        student_id: UUID,
        event_type: str,
        aggregate_type: str,
        aggregate_id: str,
        payload: dict[str, Any],
    ) -> UUID:
        legacy = legacy_columns(conn, "outbox_events")
        event_id = uuid4()
        payload_enc = encrypt_field("outbox_events", "payload", event_id, payload)
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO outbox_events (
                        id, student_id, event_type, aggregate_type, aggregate_id, payload_enc{}
                    )
                    VALUES (%s, %s, %s, %s, %s, %s{});
                    """
                ).format(
                    sql.SQL(", payload" if legacy else ""), sql.SQL(", %s" if legacy else "")
                ),
                (event_id, student_id, event_type, aggregate_type, aggregate_id, payload_enc)
                + ((Jsonb(payload),) if legacy else ()),
            )
        return event_id

    @staticmethod
    def check_and_record_idempotency_key(
        conn: psycopg.Connection[Any],
        key: str,
        student_id: Optional[UUID],
        request_hash: str,
    ) -> bool:
        """
        Atomically check and record idempotency key.
        Returns True if key is new, False if already seen (duplicate).
        """
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                INSERT INTO idempotency_keys (key, student_id, request_hash)
                VALUES (%s, %s, %s)
                ON CONFLICT (
                    key,
                    COALESCE(student_id, '00000000-0000-0000-0000-000000000000'::uuid)
                )
                DO NOTHING
                RETURNING id;
                """,
                (key, student_id, request_hash),
            )
            row = cur.fetchone()
            return row is not None

    @staticmethod
    def get_active_study_plan(
        conn: psycopg.Connection[Any],
        student_id: UUID,
    ) -> Optional[dict[str, Any]]:
        columns = _plan_columns(conn)
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                sql.SQL(
                    """
                    SELECT {} FROM study_plans
                    WHERE student_id = %s AND status = 'active'
                    ORDER BY revision_no DESC
                    LIMIT 1;
                    """
                ).format(columns),
                (student_id,),
            )
            plan = cur.fetchone()
            if plan is None:
                return None
            restore_fields(plan, "study_plans", "raw_proposal", "intake_slots")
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
            slots = plan.get("intake_slots") or {}
            plan["goal_code"] = slots.get("goal_code", "exam")
            plan["study_days"] = slots.get("study_days", list(range(7)))
            maximum = slots.get("max_session_minutes") or min(
                60, slots.get("daily_study_capacity_minutes", 60)
            )
            plan["max_session_minutes"] = maximum
            plan["sessions"] = split_study_sessions(items, maximum)
            return plan

    @staticmethod
    def get_study_plan_by_id(
        conn: psycopg.Connection[Any], student_id: UUID, plan_id: UUID
    ) -> Optional[dict[str, Any]]:
        """Read an owner-scoped saved plan for replay trust checks."""
        columns = _plan_columns(conn)
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                sql.SQL(
                    "SELECT {}, COALESCE((SELECT jsonb_agg(to_jsonb(i) ORDER BY i.item_order) "
                    "FROM study_plan_items i WHERE i.plan_id = p.id AND i.student_id = %s), "
                    "'[]'::jsonb) AS items FROM study_plans p WHERE p.id = %s AND p.student_id = %s"
                ).format(columns),
                (student_id, plan_id, student_id),
            )
            row = cur.fetchone()
            return (
                restore_fields(row, "study_plans", "raw_proposal", "intake_slots") if row else None
            )

    @staticmethod
    def record_daily_progress(
        conn: psycopg.Connection[Any],
        student_id: UUID,
        plan_id: UUID,
        revision_no: int,
        completed_units: list[str],
        missed_units: list[str],
        duration_spent_minutes: int,
        student_notes: Optional[str] = None,
    ) -> UUID:
        legacy = legacy_columns(conn, "daily_progress_logs")
        progress_id = uuid4()
        notes_enc = encrypt_field(
            "daily_progress_logs", "student_notes", progress_id, student_notes
        )
        total_units = len(completed_units) + len(missed_units)
        rate = (len(completed_units) / max(1, total_units)) * 100.0
        # Like plan creation, use the statement's wall clock, not the transaction start.
        # A request queued on the student lock may have started before this plan existed.
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO daily_progress_logs (
                        id, student_id, plan_id, revision_no, completed_units, missed_units,
                        duration_spent_minutes, completion_rate, student_notes_enc, created_at{}
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp(){});
                    """
                ).format(
                    sql.SQL(", student_notes" if legacy else ""), sql.SQL(", %s" if legacy else "")
                ),
                (
                    progress_id,
                    student_id,
                    plan_id,
                    revision_no,
                    Jsonb(completed_units),
                    Jsonb(missed_units),
                    duration_spent_minutes,
                    round(rate, 2),
                    notes_enc,
                ) + ((student_notes,) if legacy else ()),
            )
            cur.execute(
                "INSERT INTO audit_events "
                "(student_id, action, resource_type, resource_id, metadata) "
                "VALUES (%s, 'progress.recorded', 'daily_progress_log', %s, %s::jsonb)",
                (
                    student_id,
                    str(progress_id),
                    json.dumps({"plan_id": str(plan_id), "revision_no": revision_no}),
                ),
            )
            return progress_id

    @staticmethod
    def get_completed_unit_ids_for_student(
        conn: psycopg.Connection[Any],
        student_id: UUID,
    ) -> set[str]:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT completed_units
                FROM daily_progress_logs
                WHERE student_id = %s;
                """,
                (student_id,),
            )
            all_completed: set[str] = set()
            for row in cur.fetchall():
                units = row["completed_units"]
                if isinstance(units, str):
                    units = json.loads(units)
                if isinstance(units, list):
                    all_completed.update(units)
            return all_completed

    @staticmethod
    def supersede_plan(
        conn: psycopg.Connection[Any],
        plan_id: UUID,
        *,
        student_id: UUID,
    ) -> None:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                WITH changed AS (UPDATE study_plans
                SET status = 'superseded'
                WHERE id = %s AND student_id = %s AND status = 'active'
                RETURNING id, revision_no)
                INSERT INTO audit_events
                    (student_id, action, resource_type, resource_id, metadata)
                SELECT %s, 'study_plan.superseded', 'study_plan', id::text,
                    jsonb_build_object('revision_no', revision_no) FROM changed;
                """,
                (plan_id, student_id, student_id),
            )

    @staticmethod
    def get_plan_progress_evidence(
        conn: psycopg.Connection[Any],
        student_id: UUID,
        plan_id: UUID,
        revision_no: int,
        started_at: datetime,
    ) -> list[dict[str, Any]]:
        """Fetch only the locked active version's observations, not free-text notes."""
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT id, student_id, completed_units, missed_units,
                       duration_spent_minutes, created_at
                FROM daily_progress_logs
                WHERE student_id = %s AND plan_id = %s AND revision_no = %s
                  AND created_at >= %s
                ORDER BY created_at ASC, id ASC;
                """,
                (student_id, plan_id, revision_no, started_at),
            )
            return [dict(row) for row in cur.fetchall()]

    @staticmethod
    def get_student_historical_progress(
        conn: psycopg.Connection[Any],
        student_id: UUID,
    ) -> list[dict[str, Any]]:
        legacy = legacy_columns(conn, "daily_progress_logs")
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                sql.SQL(
                    """
                    SELECT id, student_id, plan_id, revision_no, completed_units,
                           missed_units, duration_spent_minutes, completion_rate,
                           student_notes_enc, created_at{}
                    FROM daily_progress_logs
                    WHERE student_id = %s
                    ORDER BY created_at ASC;
                    """
                ).format(sql.SQL(", student_notes" if legacy else "")),
                (student_id,),
            )
            return [
                restore_fields(row, "daily_progress_logs", "student_notes")
                for row in cur.fetchall()
            ]

    @staticmethod
    def get_latest_intake_session(
        conn: psycopg.Connection[Any],
        student_id: UUID,
    ) -> Optional[dict[str, Any]]:
        columns = _intake_columns(legacy_columns(conn, "intake_sessions"))
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                sql.SQL(
                    """
                    SELECT {} FROM intake_sessions
                    WHERE student_id = %s
                    ORDER BY created_at DESC
                    LIMIT 1;
                    """
                ).format(columns),
                (student_id,),
            )
            row = cur.fetchone()
            return _restore_intake_session(row) if row else None

    @staticmethod
    def is_feature_enabled(conn: psycopg.Connection[Any], flag_name: str) -> bool:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT is_enabled FROM feature_flags WHERE name = %s;", (flag_name,))
            row = cur.fetchone()
            return bool(row["is_enabled"]) if row else False

    @staticmethod
    def check_student_entitlement(
        conn: psycopg.Connection[Any],
        student_id: UUID,
        feature_key: str,
    ) -> bool:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT is_granted, valid_to
                FROM entitlements
                WHERE student_id = %s AND feature_key = %s
                ORDER BY created_at DESC
                LIMIT 1;
                """,
                (student_id, feature_key),
            )
            row = cur.fetchone()
            if not row or not row["is_granted"]:
                return False
            valid_to = row["valid_to"]
            if valid_to and valid_to < datetime.now(timezone.utc):
                return False
            return True

    @staticmethod
    def lock_student(conn: psycopg.Connection[Any], student_id: UUID) -> None:
        # Serialize consultation writes and exclude erasure without blocking the FK
        # key-share check of the independently committed AI attempt reservation.
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM students WHERE id = %s FOR NO KEY UPDATE", (student_id,))
            if cur.fetchone() is None:
                raise HTTPException(404, "Student not found.")

    @staticmethod
    def begin_request(
        conn: psycopg.Connection[Any], student_id: UUID, key: str, request_hash: str
    ) -> Optional[dict[str, Any]]:
        ConsultationRepository.lock_student(conn, student_id)
        if not key or not 1 <= len(key) <= 160:
            raise HTTPException(422, "Idempotency-Key of 1 to 128 characters required.")
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT request_hash, response_body FROM idempotency_keys "
                "WHERE key = %s AND student_id = %s",
                (key, student_id),
            )
            existing = cur.fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise HTTPException(409, "Idempotency-Key reused for different input.")
                response = dict(existing["response_body"])
                if "_error_detail" in response:
                    raise HTTPException(422, response["_error_detail"])
                return response
            ConsultationRepository.check_and_record_idempotency_key(
                conn, key, student_id, request_hash
            )
        return None

    @staticmethod
    def finish_request(
        conn: psycopg.Connection[Any], student_id: UUID, key: str, response: dict[str, Any]
    ) -> None:
        from datetime import datetime

        def default_serializer(obj: Any) -> str:
            if isinstance(obj, datetime):
                return obj.isoformat()
            return str(obj)

        # Cache references rather than a plaintext copy of the protected plan or message.
        # The replay service rehydrates these only after rechecking scope and content.
        cached = dict(response)
        if cached.get("status") == "plan_generated" and cached.get("plan_id"):
            cached.pop("plan", None)
        if cached.get("response_text") and (
            cached.get("plan_id") or cached.get("status") == "progress_recorded"
        ):
            cached.pop("response_text")
            cached["_render_response_text"] = True
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE idempotency_keys SET response_body = %s::jsonb "
                "WHERE key = %s AND student_id = %s",
                (json.dumps(cached, default=default_serializer), key, student_id),
            )

    @staticmethod
    def get_telegram_chat_id(conn: psycopg.Connection[Any], student_id: UUID) -> Optional[int]:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT telegram_chat_id FROM students WHERE id = %s", (student_id,))
            row = cur.fetchone()
            return int(row["telegram_chat_id"]) if row else None
