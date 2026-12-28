"""TASK-S5-02a: scoped Operations API + in-monolith MCP adapter (offline).

Covers the dedicated credential header, fail-closed statuses, per-scope
authorization, aggregate-only outbox reads, strict audit-event ingress with
forced NULL actor/student, production config validation, the allowlisted MCP
adapter and the 55-route deny-by-default authz matrix.
"""

import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.authz import has_valid_authz, is_public_route, iter_routes
from app.core.config import Settings, parse_operations_scopes, settings
from app.core.db import get_connection_string
from app.main import app
from app.modules.operations import mcp_adapter
from app.modules.operations.scoped_auth import ROUTE_SCOPE_MAP

client = TestClient(app)

OPS_KEY = "ops-fixture-" + "0" * 40
ADMIN_KEY = "synthetic-admin-key-for-operations-tests"
ALL_SCOPES = "ops:health:read,ops:outbox:read,ops:audit:write"
OPS_HEADERS = {"X-Kunkor-Operations-Key": OPS_KEY}


@pytest.fixture(autouse=True)
def scoped_operations_settings(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setattr(settings, "KUNKOR_OPERATIONS_ENABLED", True)
    monkeypatch.setattr(settings, "KUNKOR_OPERATIONS_API_KEY", OPS_KEY)
    monkeypatch.setattr(settings, "KUNKOR_OPERATIONS_SCOPES", ALL_SCOPES)
    monkeypatch.setattr(settings, "NINEROUTER_ENABLED", False)
    monkeypatch.setattr(settings, "TELEGRAM_DELIVERY_ENABLED", False)


class _FakeOperations:
    def __init__(self) -> None:
        self.audit_calls: list[dict[str, object]] = []

    def health(self):
        return {"status": "ok"}

    def outbox_health(self):
        return {"pending": 3, "dead_letter": 1, "oldest_pending_seconds": 12.5}

    def record_audit_event(self, **fields):
        self.audit_calls.append(fields)
        return "00000000-0000-0000-0000-000000000001"


# --- Route count and deny-by-default coverage -------------------------------


def test_authz_matrix_is_55_routes_all_authorized():
    routes = [r for r in iter_routes(app.routes) if getattr(r, "path", None)]
    assert len(routes) == 55
    for route in routes:
        assert is_public_route(route) or has_valid_authz(route), getattr(route, "path", None)


def test_route_scope_map_covers_the_three_scoped_routes_only():
    assert set(ROUTE_SCOPE_MAP) == {
        "operations.health",
        "operations.outbox_health",
        "operations.record_audit_event",
    }
    scoped_paths = {
        r.path for r in iter_routes(app.routes) if getattr(r, "path", "").startswith(
            "/api/v1/operations"
        )
    }
    assert scoped_paths == {
        "/api/v1/operations/health",
        "/api/v1/operations/outbox/health",
        "/api/v1/operations/audit-events",
    }


# --- Fail-closed credential behaviour ---------------------------------------


def test_disabled_flag_returns_503(monkeypatch):
    monkeypatch.setattr(settings, "KUNKOR_OPERATIONS_ENABLED", False)
    response = client.get("/api/v1/operations/health", headers=OPS_HEADERS)
    assert response.status_code == 503


@pytest.mark.parametrize(
    "configured_key",
    ["", "short-key", "change-me-ops-key-0123456789abcdef", "kunkor_local_key"],
)
def test_unset_or_placeholder_key_returns_503(monkeypatch, configured_key):
    monkeypatch.setattr(settings, "KUNKOR_OPERATIONS_API_KEY", configured_key)
    response = client.get("/api/v1/operations/health", headers=OPS_HEADERS)
    assert response.status_code == 503


def test_wrong_key_returns_401():
    response = client.get(
        "/api/v1/operations/health",
        headers={"X-Kunkor-Operations-Key": "wrong-" + "0" * 40},
    )
    assert response.status_code == 401


def test_missing_key_returns_401():
    assert client.get("/api/v1/operations/health").status_code == 401


def test_admin_key_is_rejected_on_operations_surface():
    headers = {"X-Admin-Api-Key": ADMIN_KEY}
    assert client.get("/api/v1/operations/health", headers=headers).status_code == 401
    bearer = {"Authorization": f"Bearer {ADMIN_KEY}"}
    assert client.get("/api/v1/operations/health", headers=bearer).status_code == 401
    # Even the operations key in the admin header is not accepted.
    assert (
        client.get(
            "/api/v1/operations/health", headers={"X-Admin-Api-Key": OPS_KEY}
        ).status_code
        == 401
    )


def test_operations_key_is_rejected_on_admin_surface():
    headers = {"X-Kunkor-Operations-Key": OPS_KEY}
    assert client.get("/api/v1/admin/flags", headers=headers).status_code == 403
    assert client.get("/api/v1/admin/students", headers=headers).status_code == 403


@pytest.mark.parametrize(
    "scopes,method,path,payload",
    [
        ("", "GET", "/api/v1/operations/outbox/health", None),
        ("ops:health:read", "GET", "/api/v1/operations/outbox/health", None),
        ("ops:health:read", "POST", "/api/v1/operations/audit-events", {}),
        ("ops:health:read,ops:outbox:read", "POST", "/api/v1/operations/audit-events", {}),
    ],
)
def test_valid_key_lacking_scope_returns_403(monkeypatch, scopes, method, path, payload):
    monkeypatch.setattr(settings, "KUNKOR_OPERATIONS_SCOPES", scopes)
    response = client.request(method, path, headers=OPS_HEADERS, json=payload)
    assert response.status_code == 403


def test_unknown_scope_token_is_rejected():
    with pytest.raises(ValueError):
        parse_operations_scopes("ops:health:read,ops:*")
    with pytest.raises(ValueError):
        parse_operations_scopes("*")


# --- Health and outbox health ------------------------------------------------


def test_health_returns_ok_with_valid_scope():
    response = client.get("/api/v1/operations/health", headers=OPS_HEADERS)
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_outbox_health_returns_exactly_three_aggregate_keys():
    response = client.get("/api/v1/operations/outbox/health", headers=OPS_HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"pending", "dead_letter", "oldest_pending_seconds"}
    assert isinstance(body["pending"], int)
    assert isinstance(body["dead_letter"], int)
    assert isinstance(body["oldest_pending_seconds"], (int, float))


def test_outbox_health_slices_extra_repository_keys(monkeypatch):
    from app.modules.operations import scoped_router

    monkeypatch.setattr(
        scoped_router.OperationsRepository,
        "outbox_health",
        staticmethod(
            lambda conn: {
                "pending": 1,
                "dead_letter": 0,
                "oldest_pending_seconds": 1.0,
                "student_id": "leak",
            }
        ),
    )
    response = client.get("/api/v1/operations/outbox/health", headers=OPS_HEADERS)
    assert response.status_code == 200
    assert set(response.json()) == {"pending", "dead_letter", "oldest_pending_seconds"}


def test_operations_surface_exposes_no_admin_routes():
    for method, path in [
        ("POST", "/api/v1/operations/outbox/00000000-0000-0000-0000-000000000000/retry"),
        ("GET", "/api/v1/operations/flags"),
        ("GET", "/api/v1/operations/students"),
        ("GET", "/api/v1/operations/audit-logs"),
        ("GET", "/api/v1/operations/entitlements/00000000-0000-0000-0000-000000000000"),
        ("GET", "/api/v1/operations/audit-events"),
    ]:
        response = client.request(method, path, headers=OPS_HEADERS)
        assert response.status_code in (404, 405), (method, path, response.status_code)


def test_mcp_adapter_source_has_no_database_access():
    import inspect

    from app.modules.operations import mcp_adapter as adapter

    source = inspect.getsource(adapter)
    for forbidden in ("psycopg", "app.core.db", "get_db_connection", "SELECT "):
        assert forbidden not in source, forbidden


# --- Audit event ingress and persistence --------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"action": "n8n.test", "resource_type": "automation", "student_id": str(uuid.uuid4())},
        {"action": "n8n.test", "resource_type": "automation", "actor_user_id": str(uuid.uuid4())},
        {
            "action": "n8n.test",
            "resource_type": "automation",
            "unexpected_field": "x",
        },
        {"action": "", "resource_type": "automation"},
        {"action": "n8n.test", "resource_type": "automation", "resource_id": "x" * 101},
        {
            "action": "n8n.test",
            "resource_type": "automation",
            "metadata": {"blob": "x" * 1100},
        },
        {
            "action": "n8n.test",
            "resource_type": "automation",
            "metadata": {"nested": {"a": {"b": {"c": {"d": 1}}}}},
        },
    ],
)
def test_audit_event_rejects_invalid_payloads_with_422(body):
    response = client.post(
        "/api/v1/operations/audit-events", headers=OPS_HEADERS, json=body
    )
    assert response.status_code == 422


def test_audit_event_rejects_non_finite_float_metadata():
    with pytest.raises(ValidationError):
        from app.modules.operations.schemas import OperationsAuditEventRequest

        OperationsAuditEventRequest.model_validate(
            {
                "action": "n8n.test",
                "resource_type": "automation",
                "metadata": {"ratio": float("nan")},
            }
        )


def test_audit_event_writes_exactly_one_row_with_null_actor_and_student():
    action = f"n8n.audit_{uuid.uuid4().hex[:8]}"
    response = client.post(
        "/api/v1/operations/audit-events",
        headers=OPS_HEADERS,
        json={
            "action": action,
            "resource_type": "automation",
            "resource_id": "workflow-run-1",
            "metadata": {"workflow": "00_global_error_handler", "attempt": 1},
        },
    )
    assert response.status_code == 201
    event_id = response.json()["id"]
    assert uuid.UUID(event_id)

    with psycopg.connect(get_connection_string(test=True)) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT actor_user_id, student_id, action, resource_type, resource_id, metadata "
            "FROM audit_events WHERE id = %s",
            (event_id,),
        )
        rows = cur.fetchall()
    assert len(rows) == 1
    actor_user_id, student_id, stored_action, resource_type, resource_id, metadata = rows[0]
    assert actor_user_id is None
    assert student_id is None
    assert stored_action == action
    assert resource_type == "automation"
    assert resource_id == "workflow-run-1"
    assert metadata == {"workflow": "00_global_error_handler", "attempt": 1}


# --- Production / configuration validation -----------------------------------


def _prod_settings(**overrides):
    values = {
        "_env_file": None,
        "ENVIRONMENT": "production",
        "DATABASE_URL": "postgresql://user:strongpass@localhost/app",
        "ADMIN_API_KEY": "synthetic-production-admin-key",
        "KUNKOR_OPERATIONS_ENABLED": True,
        "KUNKOR_OPERATIONS_API_KEY": OPS_KEY,
        "KUNKOR_OPERATIONS_SCOPES": ALL_SCOPES,
    }
    values.update(overrides)
    return Settings(**values)


def test_production_settings_accept_a_usable_distinct_ops_key():
    config = _prod_settings()
    assert config.KUNKOR_OPERATIONS_ENABLED is True
    assert config.KUNKOR_OPERATIONS_API_KEY == OPS_KEY


def test_production_settings_reject_ops_key_equal_to_admin_key():
    with pytest.raises(ValidationError):
        _prod_settings(
            ADMIN_API_KEY=OPS_KEY,
            KUNKOR_OPERATIONS_API_KEY=OPS_KEY,
        )


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "too-short",
        "change-me-local-0123456789abcdefghij",
        "synthetic-example-key-0123456789abcdef",
    ],
)
def test_production_settings_reject_short_or_placeholder_ops_key(bad_key):
    with pytest.raises(ValidationError):
        _prod_settings(KUNKOR_OPERATIONS_API_KEY=bad_key)


def test_settings_reject_unknown_scope_even_when_disabled():
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            KUNKOR_OPERATIONS_ENABLED=False,
            KUNKOR_OPERATIONS_SCOPES="ops:health:read,ops:delete:all",
        )


# --- MCP adapter --------------------------------------------------------------


def test_mcp_list_tools_exposes_only_the_allowlist():
    names = [tool.name for tool in mcp_adapter.list_tools()]
    assert names == ["ops.health.read", "ops.outbox.health.read", "ops.audit.write"]
    scopes = {tool.name: tool.scope for tool in mcp_adapter.list_tools()}
    assert scopes == {
        "ops.health.read": "ops:health:read",
        "ops.outbox.health.read": "ops:outbox:read",
        "ops.audit.write": "ops:audit:write",
    }


def test_mcp_call_tool_happy_paths_delegate_to_injected_operations():
    fake = _FakeOperations()
    assert mcp_adapter.call_tool(
        "ops.health.read", {}, OPS_KEY, operations=fake
    ) == {"status": "ok"}
    assert mcp_adapter.call_tool(
        "ops.outbox.health.read", {}, OPS_KEY, operations=fake
    ) == {"pending": 3, "dead_letter": 1, "oldest_pending_seconds": 12.5}
    result = mcp_adapter.call_tool(
        "ops.audit.write",
        {"action": "n8n.mcp", "resource_type": "automation", "metadata": {"ok": True}},
        OPS_KEY,
        operations=fake,
    )
    assert result == {"id": "00000000-0000-0000-0000-000000000001"}
    assert len(fake.audit_calls) == 1
    assert fake.audit_calls[0]["actor_user_id"] is None
    assert fake.audit_calls[0]["student_id"] is None


def test_mcp_call_tool_rejects_unknown_tool():
    fake = _FakeOperations()
    with pytest.raises(mcp_adapter.UnknownOperationsToolError):
        mcp_adapter.call_tool("ops.students.list", {}, OPS_KEY, operations=fake)


def test_mcp_call_tool_denies_missing_scope_and_wrong_credential(monkeypatch):
    fake = _FakeOperations()
    monkeypatch.setattr(settings, "KUNKOR_OPERATIONS_SCOPES", "ops:health:read")
    from app.modules.operations.scoped_auth import OperationsAuthError

    with pytest.raises(OperationsAuthError) as exc_info:
        mcp_adapter.call_tool("ops.audit.write", {}, OPS_KEY, operations=fake)
    assert exc_info.value.status_code == 403

    monkeypatch.setattr(settings, "KUNKOR_OPERATIONS_SCOPES", ALL_SCOPES)
    with pytest.raises(OperationsAuthError) as exc_info:
        mcp_adapter.call_tool("ops.health.read", {}, "wrong-key", operations=fake)
    assert exc_info.value.status_code == 401


def test_mcp_call_tool_rejects_invalid_payload():
    fake = _FakeOperations()
    with pytest.raises(ValidationError):
        mcp_adapter.call_tool(
            "ops.audit.write",
            {"action": "n8n.mcp", "resource_type": "automation", "student_id": "x"},
            OPS_KEY,
            operations=fake,
        )
    with pytest.raises(ValueError):
        mcp_adapter.call_tool("ops.health.read", {"unexpected": 1}, OPS_KEY, operations=fake)
    assert fake.audit_calls == []
