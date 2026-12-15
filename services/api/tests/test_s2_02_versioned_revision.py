"""Versioned revision: structural diff, D-16 gating, and append-only immutability.

Three guarantees are covered here:

1. ``compute_plan_diff`` states exactly what changed between two versions (pure).
2. D-16 gating decides *whether* a revision happens, and the structural diff records
   *why* it happened.
3. ``growth -> supersession`` never rewrites history: a superseded version and its items
   stay verbatim, PostgreSQL rejects mutation, and cross-tenant isolation holds.
"""

import uuid

import psycopg
import pytest

from app.core.db import get_connection_string
from app.core.field_encryption import encrypt_field
from app.engines.plan_diff import compute_plan_diff, summarize_diff

# --- Pure structural diff -------------------------------------------------------


def item(resource_id, duration=60, prerequisites=None, subject=None):
    row = {"resource_version_id": resource_id, "duration_minutes": duration}
    if prerequisites is not None:
        row["prerequisites"] = prerequisites
    if subject is not None:
        row["subject"] = subject
    return row


def test_diff_is_empty_for_two_empty_plans():
    diff = compute_plan_diff([], [])
    assert diff["change_kind"] == "empty"
    assert diff["added"] == [] and diff["removed"] == [] and diff["modified"] == []


def test_diff_reports_initial_when_previous_is_empty():
    diff = compute_plan_diff([], [item("a"), item("b")])
    assert diff["change_kind"] == "initial"
    assert diff["added"] == ["a", "b"]
    assert diff["duration_totals"]["delta"] == 120


def test_diff_detects_added_and_removed_blocks():
    diff = compute_plan_diff([item("a"), item("b")], [item("b"), item("c")])
    assert diff["added"] == ["c"]
    assert diff["removed"] == ["a"]
    assert diff["change_kind"] == "structural"


def test_diff_detects_duration_change_with_delta():
    diff = compute_plan_diff([item("a", 60)], [item("a", 45)])
    assert diff["modified"] == [
        {"resource_version_id": "a", "duration": {"before": 60, "after": 45, "delta": -15}}
    ]
    assert diff["duration_totals"] == {"previous": 60, "next": 45, "delta": -15}


def test_diff_detects_subject_change():
    diff = compute_plan_diff([item("a", subject="biology")], [item("a", subject="chemistry")])
    assert diff["subject_changes"] == [
        {"resource_version_id": "a", "before": "biology", "after": "chemistry"}
    ]


def test_diff_detects_reordering_without_membership_change():
    diff = compute_plan_diff([item("a"), item("b")], [item("b"), item("a")])
    assert diff["change_kind"] == "reordered"
    assert diff["reordered"] is True
    assert diff["added"] == [] and diff["removed"] == []
    assert diff["previous_order"] == ["a", "b"]
    assert diff["next_order"] == ["b", "a"]


def test_diff_reports_unchanged_when_nothing_moved():
    diff = compute_plan_diff([item("a")], [item("a")])
    assert diff["change_kind"] == "unchanged"
    assert diff["modified"] == []


def test_diff_records_trigger_reason_and_revision_numbers():
    diff = compute_plan_diff(
        [item("a")],
        [item("a")],
        trigger_reason="lag_remediation",
        previous_revision_no=2,
        next_revision_no=3,
    )
    assert diff["trigger_reason"] == "lag_remediation"
    assert (diff["previous_revision_no"], diff["next_revision_no"]) == (2, 3)
    assert "lag_remediation" in summarize_diff(diff)


def test_diff_rejects_duplicate_resource_ids():
    with pytest.raises(ValueError, match="Duplicate resource_version_id"):
        compute_plan_diff([item("a"), item("a")], [item("b")])


def test_diff_is_deterministic():
    previous, nxt = [item("a", 60), item("b", 30)], [item("b", 45), item("c", 60)]
    assert compute_plan_diff(previous, nxt) == compute_plan_diff(previous, nxt)


# --- Append-only immutability of plan history ----------------------------------


@pytest.mark.asyncio
async def test_superseded_plan_and_items_are_immutable():
    """v1 -> v2 supersession must leave v1 and its items byte-identical."""
    from app.modules.consultation.service import ConsultationService

    service = ConsultationService()
    with psycopg.connect(get_connection_string(test=True)) as conn:
        student_id = uuid.uuid4()
        tg = int(str(uuid.uuid4().int)[:9])
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO students (id, telegram_chat_id, telegram_user_id, first_name_enc) "
                "VALUES (%s, %s, %s, %s)",
                (
                    student_id, tg, tg,
                    encrypt_field("students", "first_name", student_id, "immutability"),
                ),
            )
        plan_v1 = uuid.uuid4()
        service.repo.save_study_plan(
            conn=conn,
            plan_id=plan_v1,
            student_id=student_id,
            revision_no=1,
            stage_code="konkur",
            engine_version="0.5.0",
            rule_set_version="1.0.0",
            raw_proposal={"items": []},
            items=[
                {"resource_version_id": "u1", "stage_code": "konkur", "duration_minutes": 60},
                {"resource_version_id": "u2", "stage_code": "konkur", "duration_minutes": 45},
            ],
            intake_slots={"stage_code": "konkur"},
        )
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, item_order, resource_version_id, duration_minutes "
                "FROM study_plan_items WHERE plan_id = %s ORDER BY item_order",
                (plan_v1,),
            )
            items_v1_before = cur.fetchall()

        # Publishing v2 supersedes v1.
        service.repo.save_study_plan(
            conn=conn,
            plan_id=uuid.uuid4(),
            student_id=student_id,
            revision_no=2,
            stage_code="konkur",
            engine_version="0.5.0",
            rule_set_version="1.0.0",
            raw_proposal={"items": []},
            items=[{"resource_version_id": "u3", "stage_code": "konkur", "duration_minutes": 30}],
            intake_slots={"stage_code": "konkur"},
        )

        with conn.cursor() as cur:
            # v1 row is still present and marked superseded, unmodified otherwise.
            cur.execute(
                "SELECT status, revision_no, stage_code, engine_version "
                "FROM study_plans WHERE id = %s",
                (plan_v1,),
            )
            plan_row = cur.fetchone()
            assert plan_row is not None
            assert plan_row[0] == "superseded"
            assert plan_row[1] == 1

            # v1 items are untouched and still ordered.
            cur.execute(
                "SELECT id, item_order, resource_version_id, duration_minutes "
                "FROM study_plan_items WHERE plan_id = %s ORDER BY item_order",
                (plan_v1,),
            )
            assert cur.fetchall() == items_v1_before
        conn.commit()

    # Each rejected mutation runs in its own connection/transaction, because the first
    # failure aborts the transaction and the committed rows must survive to be attacked.
    attempts = (
        ("update_plan", "UPDATE study_plans SET revision_no = 99 WHERE id = %s", (plan_v1,)),
        ("delete_plan", "DELETE FROM study_plans WHERE id = %s", (plan_v1,)),
        (
            "update_item",
            "UPDATE study_plan_items SET duration_minutes = 1 WHERE plan_id = %s",
            (plan_v1,),
        ),
    )
    for label, statement, params in attempts:
        with psycopg.connect(get_connection_string(test=True)) as attack_conn:
            with pytest.raises(psycopg.Error) as exc_info:
                with attack_conn.cursor() as attack_cur:
                    attack_cur.execute(statement, params)
            assert exc_info.value.sqlstate == "42501", f"{label} was not blocked: {exc_info.value}"

    # History survived every attempt, verbatim.
    with psycopg.connect(get_connection_string(test=True)) as verify_conn:
        with verify_conn.cursor() as cur:
            cur.execute("SELECT status, revision_no FROM study_plans WHERE id = %s", (plan_v1,))
            survived = cur.fetchone()
            assert survived is not None
            assert survived[0] == "superseded"
            assert survived[1] == 1
            cur.execute(
                "SELECT id, item_order, resource_version_id, duration_minutes "
                "FROM study_plan_items WHERE plan_id = %s ORDER BY item_order",
                (plan_v1,),
            )
            assert cur.fetchall() == [tuple(row) for row in items_v1_before]


def test_cross_tenant_plan_supersession_is_isolated():
    """Superseding student A's plan must not touch student B's plan."""
    from app.modules.consultation.service import ConsultationService

    service = ConsultationService()
    with psycopg.connect(get_connection_string(test=True)) as conn:
        ids = {}
        for label in ("a", "b"):
            student_id = uuid.uuid4()
            tg = int(str(uuid.uuid4().int)[:9])
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO students (id, telegram_chat_id, telegram_user_id, first_name_enc) "
                    "VALUES (%s, %s, %s, %s)",
                    (
                        student_id, tg, tg,
                        encrypt_field("students", "first_name", student_id, label),
                    ),
                )
            service.repo.save_study_plan(
                conn=conn,
                plan_id=uuid.uuid4(),
                student_id=student_id,
                revision_no=1,
                stage_code="konkur",
                engine_version="0.5.0",
                rule_set_version="1.0.0",
                raw_proposal={},
                items=[
                    {
                        "resource_version_id": f"{label}1",
                        "stage_code": "konkur",
                        "duration_minutes": 60,
                    }
                ],
                intake_slots={},
            )
            ids[label] = student_id

        # Only A advances to revision 2.
        service.repo.save_study_plan(
            conn=conn,
            plan_id=uuid.uuid4(),
            student_id=ids["a"],
            revision_no=2,
            stage_code="konkur",
            engine_version="0.5.0",
            rule_set_version="1.0.0",
            raw_proposal={},
            items=[{"resource_version_id": "a2", "stage_code": "konkur", "duration_minutes": 60}],
            intake_slots={},
        )

        active_b = service.repo.get_active_study_plan(conn, ids["b"])
        assert active_b["revision_no"] == 1
        assert active_b["items"][0]["resource_version_id"] == "b1"
        conn.rollback()
