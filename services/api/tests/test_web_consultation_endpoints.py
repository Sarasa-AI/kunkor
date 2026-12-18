"""Integration tests for student-facing web consultation endpoints (Phase 6).

Covers:
- Signed Telegram identity; public student identifiers rejected.
- GET /api/v1/consultation/active-plan (and /active-plan).
- POST /api/v1/consultation/progress (and /progress) with Rev N+1 generation.
- GET /api/v1/consultation/history (and /history).
- POST /api/v1/consultation/intake web initiation.
- GET /api/v1/consultation/me profile retrieval.
- Entitlement gating enforcement on web endpoints.
"""

import hashlib
import hmac
import json
import os
import time
import uuid
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.ai.orchestration import PlanningOrchestrator
from app.core.config import settings
from app.core.db import get_db_connection
from app.core.field_encryption import decrypt_field, encrypt_field
from app.main import app
from app.modules.consultation.repository import ConsultationRepository

TEST_DB_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql://kunkor:kunkor_dev_password@localhost:5435/kunkor_test",
)


pytestmark = pytest.mark.usefixtures("synthetic_planner_catalog")


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    """Ensure clean database before and after each test."""
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "synthetic-test-bot-token")
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                TRUNCATE TABLE
                    outbox_events,
                    daily_progress_logs,
                    study_plan_items,
                    study_plans,
                    intake_sessions,
                    entitlements,
                    feature_flags,
                    idempotency_keys,
                    students
                CASCADE;
                """
            )
    yield
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                TRUNCATE TABLE
                    outbox_events,
                    daily_progress_logs,
                    study_plan_items,
                    study_plans,
                    intake_sessions,
                    entitlements,
                    feature_flags,
                    idempotency_keys,
                    students
                CASCADE;
                """
            )


@pytest.fixture
def test_student():
    """Create a persistent test student in the database."""
    student_id = uuid.uuid4()
    with get_db_connection(test=True) as conn:
        conn.execute(
            """
            INSERT INTO students (
                id, telegram_chat_id, telegram_user_id,
                telegram_username_enc, first_name_enc
            ) VALUES (%s, 888123456, 888123456, %s, %s)
            """,
            (
                student_id,
                encrypt_field("students", "telegram_username", student_id, "web_student"),
                encrypt_field("students", "first_name", student_id, "سارا"),
            ),
        )
        conn.commit()
    return student_id


@pytest.fixture
def complete_intake_payload():
    return {
        "stage_code": "konkur",
        "grade": "G12",
        "track": "experimental",
        "daily_study_capacity_minutes": 180,
    }


def signed_headers(user_id=888123456, *, timestamp=None, token="synthetic-test-bot-token"):
    fields = {
        "auth_date": str(int(time.time()) if timestamp is None else timestamp),
        "user": json.dumps({"id": user_id}),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return {"Authorization": "tma " + urlencode(fields), "Idempotency-Key": str(uuid.uuid4())}


def test_auth_rejection_without_credentials():
    """Endpoints require valid student access credentials."""
    client = TestClient(app)
    res = client.get("/api/v1/consultation/active-plan")
    assert res.status_code == 401
    assert "signed Telegram credentials" in res.json()["detail"]


def test_auth_rejection_with_invalid_credentials():
    """Endpoints reject invalid UUID or non-existent Telegram chat id."""
    client = TestClient(app)
    # Non-existent UUID
    fake_uuid = str(uuid.uuid4())
    res = client.get("/api/v1/consultation/active-plan", headers={"X-Student-Id": fake_uuid})
    assert res.status_code == 401

    # Non-existent telegram chat ID
    res = client.get("/api/v1/consultation/active-plan", headers={"X-Student-Id": "999999999"})
    assert res.status_code == 401


def test_auth_rejects_public_identifiers_and_accepts_signed_identity(test_student):
    client = TestClient(app)
    for headers in (
        {"X-Student-Id": str(test_student)},
        {"X-Student-Id": "888123456"},
        {"Authorization": f"Bearer {test_student}"},
    ):
        assert client.get("/api/v1/consultation/me", headers=headers).status_code == 401
    response = client.get("/api/v1/consultation/me", headers=signed_headers())
    assert response.status_code == 200
    assert response.json()["id"] == str(test_student)


@pytest.mark.parametrize(
    "overrides",
    [
        {"token": "attacker-token"},
        {"timestamp": int(time.time()) - 600},
        {"timestamp": int(time.time()) + 600},
        {"user_id": 999999999},
        {"user_id": True},
        {"user_id": -1},
    ],
)
def test_signed_identity_rejects_forgery_expiry_and_other_users(test_student, overrides):
    response = TestClient(app).get("/api/v1/consultation/me", headers=signed_headers(**overrides))
    assert response.status_code == 401


def test_signed_identity_rejects_duplicate_and_malformed_fields(test_student):
    client = TestClient(app)
    headers = signed_headers()
    headers["Authorization"] += "&auth_date=1"
    assert client.get("/api/v1/consultation/me", headers=headers).status_code == 401
    for credential in ("tma nonsense", "tma user=%FF", "tma " + "x" * 8193):
        assert (
            client.get("/api/v1/consultation/me", headers={"Authorization": credential}).status_code
            == 401
        )


@pytest.mark.parametrize("missing", ["stage_code", "grade", "daily_study_capacity_minutes"])
def test_web_intake_missing_required_slot_preserves_draft(test_student, monkeypatch, missing):
    slots = {"stage_code": "konkur", "grade": "G12", "track": "experimental"}
    with get_db_connection(test=True) as conn:
        session = ConsultationRepository.create_intake_session(conn, test_student)
        ConsultationRepository.update_intake_session(
            conn, session["id"], "capacity", slots, student_id=test_student
        )
        conn.commit()

    planner = AsyncMock(return_value={"items": []})
    monkeypatch.setattr(PlanningOrchestrator, "propose", planner)
    payload = {**slots, "daily_study_capacity_minutes": 180}
    del payload[missing]

    response = TestClient(app).post(
        "/api/v1/consultation/intake", json=payload, headers=signed_headers()
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid request"}
    planner.assert_not_called()
    with get_db_connection(test=True) as conn:
        latest = ConsultationRepository.get_latest_intake_session(conn, test_student)
        assert latest is not None
        assert latest["id"] == session["id"]
        assert latest["current_step"] == "capacity"
        assert latest["slots"] == slots
        assert not latest["is_completed"]
        assert ConsultationRepository.get_active_study_plan(conn, test_student) is None


def test_web_intake_and_active_plan_lifecycle(test_student):
    """Student creates a plan via web intake and reads it back via active-plan endpoint."""
    client = TestClient(app)
    headers = signed_headers()

    # 1. Initially no active plan
    res_initial = client.get("/api/v1/consultation/active-plan", headers=headers)
    assert res_initial.status_code == 200
    assert res_initial.json()["status"] == "not_found"
    assert res_initial.json()["plan"] is None

    # 2. Initialize intake via POST /api/v1/consultation/intake
    intake_payload = {
        "stage_code": "konkur",
        "grade": "G12",
        "track": "experimental",
        "daily_study_capacity_minutes": 240,
        "weak_subjects": ["biology", "chemistry"],
    }
    res_intake = client.post("/api/v1/consultation/intake", json=intake_payload, headers=headers)
    assert res_intake.status_code == 200
    data = res_intake.json()
    assert data["status"] == "plan_generated"
    assert data["revision_no"] == 1
    assert data["student_id"] == str(test_student)
    assert "raw_proposal" not in data["plan"]
    with get_db_connection(test=True) as conn:
        row = conn.execute(
            "SELECT id, raw_proposal_enc FROM study_plans "
            "WHERE id = %s AND student_id = %s",
            (data["plan_id"], test_student),
        ).fetchone()
        proposal = decrypt_field("study_plans", "raw_proposal", row["id"],
                                 row["raw_proposal_enc"])
        decision = proposal["orchestration"]
    assert decision["version"] == 2
    assert decision["outcomes"][decision["selected"]] == "validated"
    assert decision["supervisor_version"] == 1
    assert decision["rationale"] in {"highest_score", "tie_break_first_declared"}
    assert {run["advisor"] for run in decision["advisors"]} == {"provider", "priority"}
    assert "raw_proposal" not in data["plan"]
    assert "orchestration" not in data["plan"]

    # 3. Read active plan back
    res_plan = client.get("/api/v1/consultation/active-plan", headers=headers)
    assert res_plan.status_code == 200
    plan_data = res_plan.json()
    assert plan_data["status"] == "active"
    assert plan_data["plan"]["revision_no"] == 1
    items = plan_data["plan"]["items"]
    assert len(items) > 0
    assert plan_data["total_duration_minutes"] <= 240

    # Also verify route alias /active-plan works identically
    res_alias = client.get("/active-plan", headers=headers)
    assert res_alias.status_code == 200
    assert res_alias.json()["plan"]["id"] == plan_data["plan"]["id"]


def test_web_daily_progress_revision_loop(test_student, revision_clock):
    """
    Student submits daily progress via web, resulting in Rev 2 generation
    with missed unit carryover.
    """
    client = TestClient(app)
    headers = signed_headers()

    # 1. Initialize initial plan
    client.post(
        "/api/v1/consultation/intake",
        json={
            "stage_code": "konkur",
            "grade": "G12",
            "track": "experimental",
            "daily_study_capacity_minutes": 180,
            "weak_subjects": ["biology"],
        },
        headers=headers,
    )
    plan_1 = client.get("/api/v1/consultation/active-plan", headers=headers).json()["plan"]
    items_1 = plan_1["items"]
    assert len(items_1) >= 2

    completed_unit = items_1[0]["resource_version_id"]
    missed_unit = items_1[1]["resource_version_id"]

    # 2. Submit daily progress report
    progress_payload = {
        "completed_units": [completed_unit],
        "missed_units": [missed_unit],
        "duration_spent_minutes": 60,
        "student_notes": "خوب پیش رفت اما وقت برای تست شیمی کم آوردم",
    }
    res_prog = client.post("/api/v1/consultation/progress", json=progress_payload, headers=headers)
    assert res_prog.status_code == 200
    day1_data = res_prog.json()
    # D-16: the first day is recorded but cannot justify a revision.
    assert day1_data["status"] == "progress_recorded"
    assert day1_data["revision_triggered"] is False
    assert day1_data["completion_rate"] == 50.0

    # Second identically lagging day supplies the evidence a revision requires.
    revision_clock(1)
    res_prog = client.post(
        "/api/v1/consultation/progress",
        json={
            "completed_units": [completed_unit],
            "missed_units": [missed_unit],
            "duration_spent_minutes": 60,
        },
        headers={**headers, "Idempotency-Key": "web-daily-progress-revision-loop-2"},
    )
    assert res_prog.status_code == 200
    prog_data = res_prog.json()
    assert prog_data["status"] == "plan_revised"
    assert prog_data["revision_triggered"] is True
    assert prog_data["revision_reason"] == "lag_remediation"
    assert prog_data["revision_no"] == 2
    assert prog_data["completion_rate"] == 50.0

    # 3. Read active plan back (now Rev 2)
    res_rev2 = client.get("/api/v1/consultation/active-plan", headers=headers)
    assert res_rev2.status_code == 200
    plan_2 = res_rev2.json()["plan"]
    assert plan_2["revision_no"] == 2
    rev2_unit_ids = [it["resource_version_id"] for it in plan_2["items"]]
    # Pedagogical carryover: missed unit should be present in Rev 2
    assert missed_unit in rev2_unit_ids

    # 4. Check progress history
    res_hist = client.get("/api/v1/consultation/history", headers=headers)
    assert res_hist.status_code == 200
    hist_data = res_hist.json()
    # Two reports are now on record: the first carried the note, the second supplied the
    # evidence that justified the revision.
    assert hist_data["total_logs"] == 2
    log = hist_data["logs"][0]
    assert log["revision_no"] == 1
    assert log["completed_units"] == [completed_unit]
    assert log["missed_units"] == [missed_unit]
    assert log["student_notes"] == "خوب پیش رفت اما وقت برای تست شیمی کم آوردم"
    assert all(row["revision_no"] == 1 for row in hist_data["logs"])


def test_plan_evidence_window_starts_at_plan_creation(test_student):
    with get_db_connection(test=True) as conn:
        plan_id = uuid.uuid4()
        ConsultationRepository.save_study_plan(
            conn, plan_id, test_student, 1, "konkur", "test", "test", {}, []
        )
        active = ConsultationRepository.get_active_study_plan(conn, test_student)
        assert active and active["id"] == plan_id
        rows = conn.execute(
            """
            INSERT INTO daily_progress_logs (
                student_id, plan_id, revision_no, completed_units, missed_units,
                duration_spent_minutes, completion_rate, created_at
            ) SELECT %s, %s, 1, '[]', '["test-unit"]', 10, 0, stamp
            FROM (VALUES (%s::timestamptz - interval '1 second'), (%s::timestamptz)) t(stamp)
            RETURNING id, created_at
            """,
            (test_student, plan_id, active["created_at"], active["created_at"]),
        ).fetchall()
        history = ConsultationRepository.get_student_historical_progress(conn, test_student)
        assert len(history) == 2
        evidence = ConsultationRepository.get_plan_progress_evidence(
            conn, test_student, plan_id, 1, active["created_at"]
        )
        at_start = next(row for row in rows if row["created_at"] == active["created_at"])
        assert [row["id"] for row in evidence] == [at_start["id"]]


def test_web_revision_window_and_v1_v2_v3_history(
    test_student, revision_clock, complete_intake_payload, offline_observe
):
    client = TestClient(app)
    headers = signed_headers()
    response = client.post(
        "/api/v1/consultation/intake",
        json={**complete_intake_payload, "weak_subjects": ["biology"]},
        headers=headers,
    )
    assert response.status_code == 200

    def active_plan():
        with get_db_connection(test=True) as conn:
            return ConsultationRepository.get_active_study_plan(conn, test_student)

    def progress_on(plan, day):
        revision_clock(day)
        units = [item["resource_version_id"] for item in plan["items"]]
        assert len(units) >= 3
        response = client.post(
            "/api/v1/consultation/progress",
            json={"completed_units": units[:1], "missed_units": units[1:],
                  "duration_spent_minutes": 30},
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        )
        assert response.status_code == 200
        return response.json()

    def snapshot(conn, plan):
        row = ConsultationRepository.get_study_plan_by_id(conn, test_student, plan["id"])
        assert row and row["items"]
        return row

    v1 = active_plan()
    assert v1 and v1["revision_no"] == 1
    with get_db_connection(test=True) as conn:
        v1_before = snapshot(conn, v1)

    def assert_first_day(result, reports):
        assert result["status"] == "progress_recorded"
        assert result["revision_triggered"] is False
        assert result["revision_reason"] == "insufficient_evidence"
        evidence = result["adherence"]
        assert evidence["observation_days"] == 1
        assert evidence["usable_rows"] == reports
        assert evidence["lag_class"] is None
        assert evidence["revision_recommended"] is False

    def observe_progress(case_id, result):
        evidence = result.get("adherence", {})
        diff = result.get("structural_diff", {})
        offline_observe(case_id, {
            "verdict": result.get("status"),
            "reason": result.get("revision_reason"),
            "observation_days": evidence.get("observation_days"),
            "usable_rows": evidence.get("usable_rows"),
            "lag_class": evidence.get("lag_class"),
            "revision_recommended": evidence.get("revision_recommended"),
            "revision_triggered": result.get("revision_triggered"),
            "diff": {key: diff[key] for key in (
                "schema_version", "previous_revision_no", "next_revision_no",
                "trigger_reason", "removed", "added",
            ) if key in diff} if diff else None,
        })

    assert_first_day(progress_on(v1, 0), 1)
    same_day = progress_on(v1, 0)
    observe_progress("g12_d16_same_day", same_day)
    assert_first_day(same_day, 2)
    rev2 = progress_on(v1, 1)
    observe_progress("g12_d16_second_day", rev2)
    v2 = active_plan()
    assert v2 and v2["revision_no"] == 2
    with get_db_connection(test=True) as conn:
        v2_before = snapshot(conn, v2)

    # Both previous dates still exist in history, but neither counts for v2.
    fresh = progress_on(v2, 1)
    observe_progress("g12_d16_fresh_version", fresh)
    assert_first_day(fresh, 1)
    assert active_plan()["id"] == v2["id"]
    rev3 = progress_on(v2, 2)
    observe_progress("g12_d16_second_revision", rev3)
    v3 = active_plan()
    assert v3 and v3["revision_no"] == 3

    with get_db_connection(test=True) as conn:
        assert snapshot(conn, v1) == {**v1_before, "status": "superseded"}
        assert snapshot(conn, v2) == {**v2_before, "status": "superseded"}
        logs = ConsultationRepository.get_student_historical_progress(conn, test_student)
        assert [row["revision_no"] for row in logs] == [1, 1, 1, 2, 2]
        for previous, current, result in [(v1, v2, rev2), (v2, v3, rev3)]:
            assert result["status"] == "plan_revised"
            assert result["revision_reason"] == "lag_remediation"
            assert result["adherence"]["observation_days"] == 2
            assert result["revision_no"] == current["revision_no"]
            diff = result["structural_diff"]
            assert diff["previous_revision_no"] == previous["revision_no"]
            assert diff["next_revision_no"] == current["revision_no"]
            assert diff["trigger_reason"] == "lag_remediation"
            assert diff["removed"] == [previous["items"][0]["resource_version_id"]]
            events = conn.execute(
                "SELECT id, payload_enc FROM outbox_events "
                "WHERE student_id = %s AND aggregate_id = %s "
                "AND event_type = 'STUDY_PLAN_REVISION_REQUESTED'",
                (test_student, str(current["id"])),
            ).fetchall()
            assert len(events) == 1
            event = events[0]
            payload = decrypt_field("outbox_events", "payload", event["id"],
                                    event["payload_enc"])
            assert payload["structural_diff"] == diff
            source = next(row for row in logs if str(row["id"]) == result["progress_id"])
            assert source["plan_id"] == previous["id"]
            assert str(source["id"]) == payload["progress_id"]


def test_web_progress_validation_errors(test_student, complete_intake_payload):
    """Submitting empty progress units returns validation error."""
    client = TestClient(app)
    headers = signed_headers()

    # Without plan: returns 400 Bad Request
    res_no_plan = client.post(
        "/api/v1/consultation/progress",
        json={"completed_units": ["math_01"], "missed_units": [], "duration_spent_minutes": 60},
        headers=headers,
    )
    assert res_no_plan.status_code == 400

    # Create plan
    res_intake = client.post(
        "/api/v1/consultation/intake",
        json=complete_intake_payload,
        headers=headers,
    )
    assert res_intake.status_code == 200
    assert res_intake.json()["status"] == "plan_generated"

    # Empty units: returns 422
    res_empty = client.post(
        "/api/v1/consultation/progress",
        json={"completed_units": [], "missed_units": [], "duration_spent_minutes": 60},
        headers=headers,
    )
    assert res_empty.status_code == 422


def test_web_entitlement_gating(test_student, complete_intake_payload):
    """When subscription enforcement is enabled, unentitled student is blocked with 403."""
    client = TestClient(app)
    headers = signed_headers()

    # Enable feature flag via DB
    with get_db_connection(test=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO feature_flags (name, is_enabled)
                VALUES ('enforce_subscription_entitlements', TRUE)
                ON CONFLICT (name) DO UPDATE SET is_enabled = TRUE;
                """
            )
            conn.commit()

    # Blocked without entitlement
    res_blocked = client.post(
        "/api/v1/consultation/intake",
        json=complete_intake_payload,
        headers=headers,
    )
    assert res_blocked.status_code == 403
    assert "نیازمند اشتراک فعال است" in res_blocked.json()["detail"]

    # Grant entitlement
    with get_db_connection(test=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO entitlements (student_id, feature_key, is_granted)
                VALUES (%s, 'ai_consultant', TRUE);
                """,
                (test_student,),
            )
            conn.commit()

    # Now allowed
    res_allowed = client.post(
        "/api/v1/consultation/intake",
        json=complete_intake_payload,
        headers=headers,
    )
    assert res_allowed.status_code == 200
    assert res_allowed.json()["status"] == "plan_generated"


def test_signed_identity_handles_untrusted_json_and_hash(test_student):
    client = TestClient(app)
    for user_json in ("[]", "{bad json", "[" * 1100 + "0" + "]" * 1100):
        fields = {"auth_date": str(int(time.time())), "user": user_json}
        check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
        secret = hmac.new(b"WebAppData", settings.TELEGRAM_BOT_TOKEN.encode(), hashlib.sha256)
        fields["hash"] = hmac.new(secret.digest(), check.encode(), hashlib.sha256).hexdigest()
        headers = {"Authorization": "tma " + urlencode(fields)}
        assert client.get("/api/v1/consultation/me", headers=headers).status_code == 401
    assert (
        client.get(
            "/api/v1/consultation/me", headers={"Authorization": "tma hash=%FF&user=1"}
        ).status_code
        == 401
    )


def test_web_write_preflight_allows_auth_and_idempotency():
    response = TestClient(app).options(
        "/api/v1/consultation/intake",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type,idempotency-key",
        },
    )
    assert response.status_code == 200
    assert "idempotency-key" in response.headers["access-control-allow-headers"].lower()


def test_web_intake_replay_conflict_and_structured_constraints(
    test_student, complete_intake_payload
):
    client = TestClient(app)
    headers = signed_headers()
    body = {
        **complete_intake_payload,
        "goal_code": "review",
        "study_days": [0, 5],
        "max_session_minutes": 25,
    }
    first = client.post("/intake", json=body, headers=headers)
    assert first.status_code == 200
    replay = client.post("/intake", json=body, headers=headers)
    assert replay.status_code == 200
    # Compare semantically equal responses (normalize datetime format)
    first_json = first.json()
    replay_json = replay.json()

    # Normalize created_at format for comparison
    def normalize_created_at(obj):
        if isinstance(obj, dict):
            result = {}
            for k, v in obj.items():
                if k == "created_at" and isinstance(v, str):
                    result[k] = v.replace("+00:00", "Z")
                else:
                    result[k] = normalize_created_at(v)
            return result
        elif isinstance(obj, list):
            return [normalize_created_at(v) for v in obj]
        return obj

    assert normalize_created_at(replay_json) == normalize_created_at(first_json)
    changed = client.post("/intake", json={**body, "goal_code": "exam"}, headers=headers)
    assert changed.status_code == 409
    plan = client.get("/active-plan", headers=headers).json()
    assert plan["plan"]["goal_code"] == "review"
    assert plan["plan"]["study_days"] == [0, 5]
    assert plan["plan"]["max_session_minutes"] == 25
    assert all(session["duration_minutes"] <= 25 for session in plan["plan"]["sessions"])
    assert (
        sum(session["duration_minutes"] for session in plan["plan"]["sessions"])
        == plan["total_duration_minutes"]
    )
    with get_db_connection(test=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM study_plans WHERE student_id=%s", (test_student,))
        assert cur.fetchone()["n"] == 1
        cur.execute("SELECT count(*) AS n FROM outbox_events WHERE student_id=%s", (test_student,))
        assert cur.fetchone()["n"] == 1


def test_concurrent_web_intake_replay_creates_one_plan(test_student, complete_intake_payload):
    from concurrent.futures import ThreadPoolExecutor

    headers = signed_headers()

    def request_once(_):
        with TestClient(app) as client:
            return client.post("/intake", json=complete_intake_payload, headers=headers)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(request_once, range(2)))
    assert [result.status_code for result in results] == [200, 200]
    assert results[0].json()["plan_id"] == results[1].json()["plan_id"]
    with get_db_connection(test=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM study_plans WHERE student_id=%s", (test_student,))
        assert cur.fetchone()["n"] == 1


def test_web_writes_require_request_key(test_student, complete_intake_payload):
    headers = signed_headers()
    headers.pop("Idempotency-Key")
    response = TestClient(app).post("/intake", json=complete_intake_payload, headers=headers)
    assert response.status_code == 422
