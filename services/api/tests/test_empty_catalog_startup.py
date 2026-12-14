"""Phase 2 acceptance: a real API process starts against a fresh empty catalog."""

import hashlib
import hmac
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.ai.orchestration import PlanningOrchestrator
from app.core.config import settings
from app.main import app
from scripts.migrate import apply_migrations
from scripts.migrate_check import require_test_database


@pytest.fixture
def empty_catalog_database():
    base_dsn = os.environ["TEST_DATABASE_URL"]
    require_test_database(base_dsn)
    database_name = f"kunkor_empty_catalog_{uuid4().hex}_test"
    admin_dsn = make_conninfo(base_dsn, dbname="postgres")
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))
    fresh_dsn = make_conninfo(base_dsn, dbname=database_name)
    try:
        apply_migrations(fresh_dsn)
        yield fresh_dsn
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database_name)))


def catalog_counts(dsn):
    tables = (
        "curricula",
        "subjects",
        "books",
        "editions",
        "chapters",
        "lessons",
        "page_sections",
        "questions",
    )
    with psycopg.connect(dsn) as conn:
        return {
            table: conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            ).fetchone()[0]
            for table in tables
        }


def signed_student_credentials(token, user_id):
    fields = {"auth_date": str(int(time.time())), "user": json.dumps({"id": user_id})}
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return "tma " + urlencode(fields)


def test_intake_can_resume_and_wait_for_trusted_content(
    empty_catalog_database, monkeypatch, offline_observe
):
    dsn = empty_catalog_database
    assert not any(catalog_counts(dsn).values())
    user_id = 910000000002
    bot_token = "synthetic-intake-bot"
    webhook_secret = "synthetic-intake-webhook"
    monkeypatch.setattr(settings, "TEST_DATABASE_URL", dsn)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", bot_token)
    monkeypatch.setattr(settings, "TELEGRAM_WEBHOOK_SECRET", webhook_secret)
    planner = AsyncMock(side_effect=AssertionError("Intake must not call the planner"))
    monkeypatch.setattr(PlanningOrchestrator, "propose", planner)
    headers = {"Authorization": signed_student_credentials(bot_token, user_id)}

    def answer(client, update_id, text):
        response = client.post(
            "/api/v1/telegram/webhook",
            json={
                "update_id": update_id,
                "message": {
                    "chat": {"id": user_id, "type": "private"},
                    "from": {"id": user_id},
                    "text": text,
                },
            },
            headers={"X-Telegram-Bot-Api-Secret-Token": webhook_secret},
        )
        assert response.status_code == 200
        return response.json()

    def saved_intake(client):
        response = client.get("/api/v1/identity/context", headers=headers)
        assert response.status_code == 200
        context = response.json()
        assert context["active_plan"] is None
        return context["intake"]

    with TestClient(app) as client:
        for update_id, text in enumerate(("/start", "دوازدهم", "تجربی"), 1):
            assert answer(client, update_id, text)["status"] == "intake_in_progress"
        missing = answer(client, 4, "")
        offline_observe("g12_missing_capacity", {
            "verdict": missing.get("status"), "reason": missing.get("step"),
        })
        assert (missing["status"], missing["step"]) == ("clarification_required", "capacity")
        draft = saved_intake(client)
        assert draft["current_step"] == "capacity"
        assert not draft["is_completed"]
        assert draft["slots"]["grade"] == "G12"
        assert draft["slots"]["track"] == "experimental"
        assert "daily_study_capacity_minutes" not in draft["slots"]

    # A new client can read the draft and continue without re-entering the saved answers.
    slots = {
        "stage_code": "konkur",
        "grade": "G12",
        "track": "experimental",
        "daily_study_capacity_minutes": 120,
        "weak_subjects": ["biology"],
        "goal_code": "school",
        "study_days": [5, 0],
        "max_session_minutes": 25,
    }
    with TestClient(app) as client:
        assert saved_intake(client) == draft
        for update_id, text in enumerate(("120 دقیقه", "زیست", "مدرسه", "شنبه،دوشنبه"), 5):
            assert answer(client, update_id, text)["status"] == "intake_in_progress"
        bot = answer(client, 9, "25 دقیقه")
        assert bot["status"] == "awaiting_content"
        assert bot["plan"] is None and bot["citations"] == []
        resumed = saved_intake(client)
        assert resumed["id"] == draft["id"]
        assert resumed["slots"] == slots

        response = client.post(
            "/api/v1/consultation/intake",
            json=slots,
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 200
        web = response.json()
        offline_observe("g12_empty_catalog", {
            "verdict": web.get("status"),
            "reason": web.get("status"),
            "bot_verdict": bot.get("status"),
            "no_plan": "plan" in web and web["plan"] is None,
            "no_citations": web.get("citations") == [],
        })
        assert web["status"] == "awaiting_content"
        assert web["plan"] is None and web["citations"] == []
        saved = saved_intake(client)
        assert saved["is_completed"]
        assert {field: saved["slots"][field] for field in slots} == slots

    planner.assert_not_called()
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM study_plans").fetchone() == (0,)
    assert not any(catalog_counts(dsn).values())


def test_real_api_starts_with_zero_content_and_authorized_empty_responses(
    empty_catalog_database, tmp_path
):
    dsn = empty_catalog_database
    assert all(count == 0 for count in catalog_counts(dsn).values())
    user_id = 910000000001
    # Identity infrastructure remains usable without creating any content.
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO students(telegram_user_id,telegram_chat_id) VALUES(%s,%s)",
            (user_id, user_id),
        )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    admin_key = "synthetic-empty-catalog-admin"
    bot_token = "synthetic-empty-catalog-bot"
    process_env = {
        **os.environ,
        "ENVIRONMENT": "test",
        "DATABASE_URL": dsn,
        "TEST_DATABASE_URL": dsn,
        "ADMIN_API_KEY": admin_key,
        "TELEGRAM_BOT_TOKEN": bot_token,
        "TELEGRAM_DELIVERY_ENABLED": "false",
        "NINEROUTER_ENABLED": "false",
        "NINEROUTER_API_KEY": "",
        "NINE_ROUTER_API_KEY": "",
    }
    api_root = Path(__file__).resolve().parents[1]
    with (tmp_path / "startup.log").open("w") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--no-access-log",
            ],
            cwd=api_root,
            env=process_env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=2) as client:
                ready = False
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        response = client.get("/healthz")
                        if response.status_code == 200:
                            assert response.json() == {"status": "ok"}
                            ready = True
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.1)
                assert ready, "API must start successfully with an empty educational catalog"
                student_headers = {"Authorization": signed_student_credentials(bot_token, user_id)}
                missing_id = uuid4()
                for path in (
                    "/content/books",
                    "/content/books?grade=10",
                    "/content/units",
                    f"/content/units?book_id={missing_id}",
                    f"/content/books/{missing_id}/chapters",
                    f"/content/books/{missing_id}/units",
                    f"/content/chapters/{missing_id}/lessons",
                ):
                    response = client.get(path, headers=student_headers)
                    assert response.status_code == 200, path
                    assert response.json() == [], path
                response = client.get(f"/content/books/{missing_id}", headers=student_headers)
                assert response.status_code == 404
                response = client.get(
                    "/admin/content/books", headers={"X-Admin-Api-Key": admin_key}
                )
                assert response.status_code == 200
                assert response.json() == []
                assert client.get("/admin/content/books").status_code == 403
                assert client.get("/content/books").status_code == 401
                # Startup and querying must never fabricate or insert content.
                assert all(count == 0 for count in catalog_counts(dsn).values())
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
