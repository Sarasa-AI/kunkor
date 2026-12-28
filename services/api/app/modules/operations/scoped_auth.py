"""Scoped Operations API authentication (D-18 / TASK-S5-02a).

The automation surface (n8n workflows and `kunkor-operations-mcp`) gets its own
least-privilege credential: the dedicated `X-Kunkor-Operations-Key` header and a
fixed scope vocabulary. The shared admin key is rejected on this surface.

Fail-closed statuses:
- 503 when operations are disabled or the configured key is unset/short/placeholder
  (or the scope allowlist is malformed);
- 401 when the presented key is missing or wrong (including `ADMIN_API_KEY`);
- 403 when the key is valid but lacks the route's required scope.
"""

from collections.abc import Callable
from secrets import compare_digest
from typing import Optional

from fastapi import Header, HTTPException, status

from app.core.config import (
    OPERATIONS_SCOPE_VOCABULARY,
    is_usable_operations_key,
    parse_operations_scopes,
    settings,
)

OPERATIONS_KEY_HEADER = "X-Kunkor-Operations-Key"

# Explicit route-name -> scope map. Each scoped route names itself from this
# table so a route cannot silently pick a scope that is not in the register.
ROUTE_SCOPE_MAP: dict[str, str] = {
    "operations.health": "ops:health:read",
    "operations.outbox_health": "ops:outbox:read",
    "operations.record_audit_event": "ops:audit:write",
}


class OperationsAuthError(Exception):
    """Fail-closed authorization error shared by HTTP and MCP surfaces."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def validate_scope(scope: str) -> str:
    if scope not in OPERATIONS_SCOPE_VOCABULARY:
        raise ValueError(f"Unknown operations scope: {scope!r}")
    return scope


def authorize_operations_key(
    presented_key: Optional[str],
    required_scope: str,
    *,
    enabled: bool,
    configured_key: str,
    scopes_raw: str,
) -> None:
    """Authorize one scoped operations call; raises OperationsAuthError."""
    validate_scope(required_scope)
    if not enabled:
        raise OperationsAuthError(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Operations API is disabled."
        )
    if not is_usable_operations_key(configured_key):
        raise OperationsAuthError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Operations API credential is not configured.",
        )
    if not presented_key or not compare_digest(
        presented_key.encode("utf-8"), configured_key.encode("utf-8")
    ):
        raise OperationsAuthError(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid or missing operations credentials.",
        )
    try:
        granted = parse_operations_scopes(scopes_raw)
    except ValueError:
        raise OperationsAuthError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Operations API scopes are misconfigured.",
        ) from None
    if required_scope not in granted:
        raise OperationsAuthError(
            status.HTTP_403_FORBIDDEN,
            "Operations credential lacks the required scope.",
        )


def require_operations_scope(scope: str) -> Callable[..., str]:
    """Dependency factory enforcing the dedicated header and one scope."""
    required_scope = validate_scope(scope)

    def dependency(
        x_kunkor_operations_key: Optional[str] = Header(
            None, alias=OPERATIONS_KEY_HEADER
        ),
    ) -> str:
        try:
            authorize_operations_key(
                x_kunkor_operations_key,
                required_scope,
                enabled=settings.KUNKOR_OPERATIONS_ENABLED,
                configured_key=settings.KUNKOR_OPERATIONS_API_KEY,
                scopes_raw=settings.KUNKOR_OPERATIONS_SCOPES,
            )
        except OperationsAuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
        return required_scope

    setattr(dependency, "__authz_enforcing__", True)
    return dependency
