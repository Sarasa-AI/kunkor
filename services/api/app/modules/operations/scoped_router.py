"""Scoped Operations API router (D-18 / TASK-S5-02a).

Three minimal routes under `/api/v1/operations`, each guarded by its own scope:

- `GET  /api/v1/operations/health`         (`ops:health:read`, no DB)
- `GET  /api/v1/operations/outbox/health`  (`ops:outbox:read`, aggregates only)
- `POST /api/v1/operations/audit-events`   (`ops:audit:write`, append-only)

The admin router (`/api/v1/admin/*`) is untouched: this surface never exposes
student listings, delivery-affecting actions, feature flags or entitlements.
"""

from typing import Any

from fastapi import APIRouter, Depends, status

from app.core.db import get_db_connection
from app.modules.operations.repository import OperationsRepository
from app.modules.operations.schemas import (
    OUTBOX_HEALTH_KEYS,
    OperationsAuditEventRequest,
    OperationsAuditEventResponse,
)
from app.modules.operations.scoped_auth import ROUTE_SCOPE_MAP, require_operations_scope

router = APIRouter(
    prefix="/api/v1/operations",
    tags=["operations"],
    include_in_schema=True,
)


@router.get(
    "/health",
    dependencies=[Depends(require_operations_scope(ROUTE_SCOPE_MAP["operations.health"]))],
)
def operations_health() -> dict[str, str]:
    """Liveness for the operations surface; deliberately touches no database."""
    return {"status": "ok"}


@router.get(
    "/outbox/health",
    dependencies=[
        Depends(require_operations_scope(ROUTE_SCOPE_MAP["operations.outbox_health"]))
    ],
)
def operations_outbox_health() -> dict[str, Any]:
    """Outbox aggregates only: zero rows, zero PII."""
    with get_db_connection() as conn:
        health = OperationsRepository.outbox_health(conn)
    return {key: health[key] for key in OUTBOX_HEALTH_KEYS}


@router.post(
    "/audit-events",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        Depends(require_operations_scope(ROUTE_SCOPE_MAP["operations.record_audit_event"]))
    ],
)
def operations_record_audit_event(
    payload: OperationsAuditEventRequest,
) -> OperationsAuditEventResponse:
    """Append one operations audit record with actor/student forced to NULL."""
    with get_db_connection() as conn, conn.transaction():
        event_id = OperationsRepository.record_audit_event(
            conn=conn,
            action=payload.action,
            resource_type=payload.resource_type,
            resource_id=payload.resource_id,
            metadata=payload.metadata,
            actor_user_id=None,
            student_id=None,
        )
    return OperationsAuditEventResponse(id=str(event_id))
