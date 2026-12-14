"""Normalized rights are independent of editorial review and student ownership."""

from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.db import get_db_connection
from app.main import app
from app.modules.content.router import content_connection
from app.modules.content.service import ContentService
from app.modules.identity import auth as student_auth
from app.modules.identity.auth import require_student_access
from tests.test_content_owner import OWNER_HEADERS, REVIEW, action, book, published, unit
from tests.test_empty_catalog_startup import signed_student_credentials

LICENSES = "/admin/content/licenses"
TERMS = {
    "name": "Synthetic grant",
    "rights_statement": "Synthetic testing only",
    "source_reference": "synthetic-test-record",
}


@pytest.fixture
def catalog_client(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", OWNER_HEADERS["X-Admin-Api-Key"])
    with get_db_connection(test=True) as conn, conn.transaction(force_rollback=True):
        def connection_override():
            yield conn

        monkeypatch.setitem(app.dependency_overrides, content_connection, connection_override)
        with TestClient(app) as client:
            yield client, conn


def grant(client, **fields):
    result = client.post(LICENSES, json=TERMS | fields, headers=OWNER_HEADERS)
    assert result.status_code == 201, result.text
    return result.json()


def test_owner_license_crud_records_actor_and_rejects_invalid_fields(catalog_client):
    client, conn = catalog_client
    item = grant(client)
    path = f"{LICENSES}/{item['id']}"
    assert [item[key] for key in ("is_active", "can_process", "can_display")] == [False] * 3
    assert item["created_by"] == item["updated_by"] == "owner_admin"
    assert client.get(path, headers=OWNER_HEADERS).json() == item
    assert item in client.get(LICENSES, headers=OWNER_HEADERS).json()
    for bad in ({"can_process": "true"}, {"can_display": None}, {"verified_by": "synthetic"}):
        assert client.patch(path, json=bad, headers=OWNER_HEADERS).status_code == 422
    edited = client.patch(path, json={"can_process": True}, headers=OWNER_HEADERS)
    assert edited.status_code == 200
    assert edited.json()["can_process"] and not edited.json()["is_active"]
    assert client.delete(path, headers=OWNER_HEADERS).status_code == 204
    assert client.get(path, headers=OWNER_HEADERS).status_code == 404
    events = conn.execute(
        "SELECT action, actor_identity FROM content_audit_events "
        "WHERE entity_id=%s ORDER BY occurred_at", (item["id"],),
    ).fetchall()
    assert [(r["action"], r["actor_identity"]) for r in events] == [
        (action_name, "owner_admin") for action_name in ("INSERT", "UPDATE", "DELETE")
    ]


@pytest.mark.parametrize("method,detail", [("GET", False), ("POST", False), ("GET", True),
                                           ("PATCH", True), ("DELETE", True)])
def test_anonymous_and_two_signed_students_cannot_access_licenses(
    catalog_client, monkeypatch, method, detail
):
    client, conn = catalog_client
    item = grant(client)
    endpoint = f"{LICENSES}/{item['id']}" if detail else LICENSES
    token = "synthetic-license-catalog-bot"
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", token)
    monkeypatch.setattr(student_auth, "get_db_connection", lambda **kwargs: nullcontext(conn))
    payload = TERMS if method in {"POST", "PATCH"} else None
    assert client.request(method, endpoint, json=payload).status_code == 403
    for user in (910000000041, 910000000042):
        conn.execute(
            "INSERT INTO students (telegram_user_id, telegram_chat_id) VALUES (%s, %s)",
            (user, user),
        )
        headers = {"Authorization": signed_student_credentials(token, user)}
        assert client.get("/content/books", headers=headers).status_code == 200
        assert client.request(method, endpoint, json=payload, headers=headers).status_code == 403
    assert client.get(f"{LICENSES}/{item['id']}", headers=OWNER_HEADERS).json() == item


def test_optional_draft_missing_fk_and_inactive_publication(catalog_client, offline_observe):
    client, _ = catalog_client
    draft = book(client)
    assert draft["license_ref"] is None and draft["status"] == "draft"
    response = client.patch(
        f"/admin/content/books/{draft['id']}", json={"license_ref": str(uuid4())},
        headers=OWNER_HEADERS,
    )
    assert response.status_code == 409
    item = grant(client)
    reviewed = book(client, license_ref=item["id"], **REVIEW)
    action(client, reviewed, "approve", kind="books")
    publication = client.post(
        f"/admin/content/books/{reviewed['id']}/publish", json={}, headers=OWNER_HEADERS
    )
    denied = publication.json()
    offline_observe("g10_inactive_license", {
        "verdict": publication.status_code,
        "reason": denied.get("detail") if publication.status_code == 409 else None,
    })
    assert publication.status_code == 409
    assert "active rights" in denied["detail"]


@pytest.mark.parametrize(
    "can_process,can_display", [(False, False), (False, True), (True, False), (True, True)]
)
def test_section_payload_publication_checks_both_rights(
    catalog_client, monkeypatch, can_process, can_display
):
    monkeypatch.setitem(app.dependency_overrides, require_student_access, uuid4)
    client, conn = catalog_client
    item = grant(client, is_active=True, can_process=can_process, can_display=can_display)
    parent = book(client, grades=[10], subject_code="synthetic-subject")
    section = unit(client, parent["id"], kind="section", license_ref=item["id"], **REVIEW)
    conn.execute("UPDATE page_sections SET content_summary=%s WHERE id=%s",
                 ("Synthetic protected sample", section["id"]))
    action(client, section, "approve")
    permitted = can_process and can_display
    action(client, section, "publish", expected=200 if permitted else 409)
    resources = ContentService().get_agent_resources(conn, stage_code="upper_secondary", grade=10)
    rows = [row for row in resources if row["resource_id"] == section["id"]]
    assert bool(rows) == permitted
    student_rows = published(client, parent)
    assert bool(student_rows) == permitted
    assert all("content_summary" not in row for row in [*rows, *student_rows])
    audit = client.get(f"/admin/content/units/{section['id']}/audit", headers=OWNER_HEADERS)
    assert audit.status_code == 200
    assert audit.json()
    assert all(
        "content_summary" not in (event[field] or {})
        for event in audit.json() for field in ("before_record", "after_record")
    )
    if permitted:
        revoked = client.patch(
            f"{LICENSES}/{item['id']}", json={"can_display": False}, headers=OWNER_HEADERS
        )
        assert revoked.status_code == 200
        assert [row["id"] for row in published(client, parent)] == [section["id"]]
        assert "content_summary" not in published(client, parent)[0]


def test_legacy_grant_cannot_publish_section_text_without_normalized_rights(catalog_client):
    client, conn = catalog_client
    parent = book(client)
    section = unit(client, parent["id"], kind="section", **REVIEW)
    conn.execute("UPDATE page_sections SET content_summary=%s WHERE id=%s",
                 ("Synthetic protected sample", section["id"]))
    action(client, section, "approve")
    action(client, section, "publish", expected=409)


def test_metadata_only_keeps_unknown_counts_and_revocation_hides_referenced_items(
    catalog_client, monkeypatch, offline_observe
):
    from app.main import app
    from app.modules.identity.auth import require_student_access

    monkeypatch.setitem(app.dependency_overrides, require_student_access, uuid4)
    client, conn = catalog_client
    item = grant(client, is_active=True)
    parent = book(client, grades=[10], subject_code="synthetic-subject", license_ref=item["id"],
                  **REVIEW)
    target = unit(client, parent["id"], question_count=7, license_ref=item["id"], **REVIEW)
    sibling = unit(client, parent["id"], **REVIEW)
    for record, kind in ((parent, "books"), (target, "units"), (sibling, "units")):
        action(client, record, "approve", kind=kind)
        action(client, record, "publish", kind=kind)
    path = f"{LICENSES}/{item['id']}"
    assert client.delete(path, headers=OWNER_HEADERS).status_code == 409
    rows = ContentService().get_agent_resources(conn, stage_code="upper_secondary", grade=10)
    metadata = next(row for row in rows if row["resource_id"] == target["id"])
    assert metadata["page_count"] is None and metadata["test_count"] == 7
    assert {row["id"] for row in published(client, parent)} == {target["id"], sibling["id"]}
    assert client.patch(path, json={"is_active": False}, headers=OWNER_HEADERS).status_code == 200
    detail = client.get(f"/content/books/{parent['id']}")
    visible = published(client, parent)
    rows = ContentService().get_agent_resources(conn, stage_code="upper_secondary", grade=10)
    planner_hidden = target["id"] not in {row["resource_id"] for row in rows}
    offline_observe("g10_revoked_license", {
        "verdict": detail.status_code,
        "reason": detail.json().get("detail") if detail.status_code == 404 else None,
        "planner_hidden": planner_hidden,
        "only_unrelated_sibling_visible": [row["id"] for row in visible] == [sibling["id"]],
    })
    assert detail.status_code == 404
    assert [row["id"] for row in visible] == [sibling["id"]]
    assert planner_hidden


def test_active_grant_does_not_replace_per_item_verification(catalog_client):
    client, conn = catalog_client
    item = grant(client, is_active=True, can_process=True, can_display=True)
    record = book(client, license_ref=item["id"], **REVIEW)
    action(client, record, "approve", kind="books")
    conn.execute(
        "UPDATE books SET provenance_verification_status='disputed' WHERE id=%s",
        (record["id"],),
    )
    action(client, record, "publish", kind="books", expected=409)


def test_all_catalog_levels_have_nullable_license_foreign_keys(catalog_client):
    _, conn = catalog_client
    rows = conn.execute(
        "SELECT c.table_name, c.is_nullable, r.table_name AS referenced_table "
        "FROM information_schema.columns c "
        "JOIN information_schema.key_column_usage k "
        "USING (table_schema, table_name, column_name) "
        "JOIN information_schema.constraint_column_usage r "
        "USING (constraint_schema, constraint_name) "
        "WHERE c.table_schema='public' AND c.column_name='license_ref'"
    ).fetchall()
    assert {
        (row["table_name"], row["is_nullable"], row["referenced_table"]) for row in rows
    } == {
        (table, "YES", "content_licenses")
        for table in (
            "curricula", "subjects", "books", "editions", "chapters", "lessons",
            "page_sections", "questions",
        )
    }


def test_populated_license_downgrade_is_refused_without_data_loss(catalog_client):
    client, conn = catalog_client
    item = grant(client)
    script = (Path(__file__).parents[1] / "migrations/0013_content_licenses.down.sql").read_text()
    with pytest.raises(psycopg.errors.RaiseException, match="normalized content licenses"):
        with conn.transaction():
            conn.execute(script)
    assert client.get(f"{LICENSES}/{item['id']}", headers=OWNER_HEADERS).json() == item
