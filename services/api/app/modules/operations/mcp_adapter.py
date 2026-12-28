"""In-monolith MCP adapter for the scoped Operations surface (TASK-S5-02a).

This is an adapter registry, not a service: no socket, no transport, no raw SQL
and no database imports. Every allowlisted tool delegates to an injected
operations callable, and every call re-applies the credential, scope and
Pydantic input checks so an MCP caller can never exceed the HTTP surface.

The stdio/JSON-RPC CLI entrypoint is deferred to PR-F.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Optional, Protocol

from pydantic import BaseModel

from app.core.config import settings
from app.modules.operations.schemas import (
    OUTBOX_HEALTH_KEYS,
    OperationsAuditEventRequest,
)
from app.modules.operations.scoped_auth import authorize_operations_key


class OperationsCallables(Protocol):
    """Injected backend operations; never a database handle."""

    def health(self) -> Mapping[str, Any]: ...

    def outbox_health(self) -> Mapping[str, Any]: ...

    def record_audit_event(self, **fields: Any) -> str: ...


@dataclass(frozen=True)
class OperationsTool:
    name: str
    description: str
    scope: str
    input_model: Optional[type[BaseModel]]


TOOLS: tuple[OperationsTool, ...] = (
    OperationsTool(
        name="ops.health.read",
        description="Report scoped operations surface liveness; touches no database.",
        scope="ops:health:read",
        input_model=None,
    ),
    OperationsTool(
        name="ops.outbox.health.read",
        description=(
            "Return outbox aggregates only (pending, dead_letter, oldest_pending_seconds)."
        ),
        scope="ops:outbox:read",
        input_model=None,
    ),
    OperationsTool(
        name="ops.audit.write",
        description="Append one operations audit event with actor/student forced NULL.",
        scope="ops:audit:write",
        input_model=OperationsAuditEventRequest,
    ),
)

_TOOLS_BY_NAME: dict[str, OperationsTool] = {tool.name: tool for tool in TOOLS}


class UnknownOperationsToolError(LookupError):
    """The requested tool is not in the allowlist."""

    def __init__(self, name: str) -> None:
        super().__init__(f"Unknown operations tool: {name!r}")
        self.name = name


def list_tools() -> tuple[OperationsTool, ...]:
    """Allowlisted tools only; nothing outside TOOLS is reachable."""
    return TOOLS


def call_tool(
    name: str,
    arguments: Optional[Mapping[str, Any]],
    credential: Optional[str],
    *,
    operations: OperationsCallables,
    enabled: Optional[bool] = None,
    configured_key: Optional[str] = None,
    scopes_raw: Optional[str] = None,
) -> Any:
    """Enforce credential, scope and typed input, then delegate one tool."""
    tool = _TOOLS_BY_NAME.get(name)
    if tool is None:
        raise UnknownOperationsToolError(name)
    authorize_operations_key(
        credential,
        tool.scope,
        enabled=settings.KUNKOR_OPERATIONS_ENABLED if enabled is None else enabled,
        configured_key=(
            settings.KUNKOR_OPERATIONS_API_KEY if configured_key is None else configured_key
        ),
        scopes_raw=settings.KUNKOR_OPERATIONS_SCOPES if scopes_raw is None else scopes_raw,
    )
    if arguments is not None and not isinstance(arguments, Mapping):
        raise TypeError("Tool arguments must be a mapping.")
    payload = dict(arguments or {})

    if tool.input_model is None:
        if payload:
            raise ValueError(f"Tool {name!r} takes no arguments.")
        if name == "ops.health.read":
            return dict(operations.health())
        outbox = operations.outbox_health()
        return {key: outbox[key] for key in OUTBOX_HEALTH_KEYS}

    validated = tool.input_model.model_validate(payload)
    assert isinstance(validated, OperationsAuditEventRequest)
    return {
        "id": operations.record_audit_event(
            action=validated.action,
            resource_type=validated.resource_type,
            resource_id=validated.resource_id,
            metadata=validated.metadata,
            actor_user_id=None,
            student_id=None,
        )
    }


__all__ = [
    "OperationsCallables",
    "OperationsTool",
    "TOOLS",
    "UnknownOperationsToolError",
    "call_tool",
    "list_tools",
]
