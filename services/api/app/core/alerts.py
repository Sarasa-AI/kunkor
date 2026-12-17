"""Offline-testable alert dispatch for operational and freshness checks.

The transport is deliberately abstract: this slice ships only sinks that cannot
reach a real paging service. Live paging, on-call routing and an off-site
schedule stay behind D-05 (hosting and infrastructure), which is still `open`.

A sink receives a structured event and returns whether delivery succeeded. A
failing sink must never mask the underlying check result, so callers get the
dispatch outcome alongside the check outcome instead of an exception.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class Alert:
    """A single operational alert. No student data or secrets belong here."""

    code: str
    severity: str
    message: str
    observed: float | None = None
    threshold: float | None = None
    emitted_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def as_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "observed": self.observed,
            "threshold": self.threshold,
            "emitted_at": self.emitted_at,
        }


class AlertSink(Protocol):
    def emit(self, alert: Alert) -> bool: ...


class NoopAlertSink:
    """Sink used when alerting is intentionally disabled.

    Returns True so a disabled sink never looks like a delivery failure. Callers
    that must distinguish "disabled" from "delivered" should record the sink
    type, not just the boolean.
    """

    def emit(self, alert: Alert) -> bool:
        return True


class InMemoryAlertSink:
    """Test sink. Keeps every emitted alert in order for assertions."""

    def __init__(self) -> None:
        self._alerts: list[Alert] = []

    def emit(self, alert: Alert) -> bool:
        self._alerts.append(alert)
        return True

    @property
    def alerts(self) -> list[Alert]:
        return list(self._alerts)

    def codes(self) -> list[str]:
        return [a.code for a in self._alerts]


class FileAlertSink:
    """Append-only JSONL sink for local operation and tests.

    One JSON object per line, opened in append mode so a crash cannot truncate
    earlier alerts. Never points outside the caller-supplied path.
    """

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    def emit(self, alert: Alert) -> bool:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(alert.as_dict(), ensure_ascii=False) + "\n")
            return True
        except OSError:
            return False


def dispatch(sink: AlertSink, alert: Alert) -> bool:
    """Emit through a sink, converting a raising sink into a failed delivery."""
    try:
        return bool(sink.emit(alert))
    except Exception:
        return False
