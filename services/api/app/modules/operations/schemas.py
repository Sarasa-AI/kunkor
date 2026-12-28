"""Request/response schemas for the scoped Operations API (TASK-S5-02a)."""

import json
import math
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_AUDIT_METADATA_BYTES = 1024
_MAX_METADATA_DEPTH = 4
_MAX_METADATA_KEY_LENGTH = 100

# Strictly the aggregate keys the scoped outbox endpoint may return.
OUTBOX_HEALTH_KEYS: tuple[str, ...] = ("pending", "dead_letter", "oldest_pending_seconds")

_ACTION_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"
_RESOURCE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:@/-]*$"


def _validate_metadata_value(value: Any, depth: int) -> None:
    """Reject non-JSON values, non-finite floats and excessive nesting."""
    if value is None or isinstance(value, (bool, str)):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("metadata must not contain non-finite floats.")
        return
    if isinstance(value, dict):
        if depth >= _MAX_METADATA_DEPTH:
            raise ValueError("metadata nesting is too deep.")
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > _MAX_METADATA_KEY_LENGTH:
                raise ValueError(
                    "metadata keys must be strings of at most "
                    f"{_MAX_METADATA_KEY_LENGTH} characters."
                )
            _validate_metadata_value(item, depth + 1)
        return
    if isinstance(value, list):
        if depth >= _MAX_METADATA_DEPTH:
            raise ValueError("metadata nesting is too deep.")
        for item in value:
            _validate_metadata_value(item, depth + 1)
        return
    raise ValueError("metadata must be JSON-serializable.")


class OperationsAuditEventRequest(BaseModel):
    """Append-only audit record from the operations surface.

    `extra="forbid"` rejects `student_id` / `actor_user_id` in the body: the
    server always forces both to NULL for automation-originated events.
    """

    model_config = ConfigDict(extra="forbid")

    action: str = Field(min_length=1, max_length=100, pattern=_ACTION_PATTERN)
    resource_type: str = Field(min_length=1, max_length=100, pattern=_ACTION_PATTERN)
    resource_id: Optional[str] = Field(
        default=None, min_length=1, max_length=100, pattern=_RESOURCE_ID_PATTERN
    )
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_metadata_bounds(self) -> "OperationsAuditEventRequest":
        _validate_metadata_value(self.metadata, 0)
        serialized = json.dumps(
            self.metadata,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        if len(serialized) > MAX_AUDIT_METADATA_BYTES:
            raise ValueError(
                "metadata must serialize to at most "
                f"{MAX_AUDIT_METADATA_BYTES} UTF-8 bytes."
            )
        return self


class OperationsAuditEventResponse(BaseModel):
    id: str
