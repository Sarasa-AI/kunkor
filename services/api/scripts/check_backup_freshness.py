"""Read-only backup freshness check.

Reads a manifest describing backup artifacts and exits non-zero when the newest
artifact is older than the allowed age, or when the manifest or an artifact is
missing, malformed, or fails its checksum.

Manifest format (JSON):

    {
      "artifacts": [
        {"path": "backups/kunkor_2026-12-17.dump.enc",
         "created_at": "2026-12-17T03:00:00+00:00",
         "sha256": "<64 hex chars>"}
      ]
    }

`sha256`, when present, is verified against the file on disk. A missing artifact
listed in the manifest is a failure, not a skip. The check is purely read-only:
it never writes, moves or deletes anything.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from app.core.alerts import Alert, AlertSink, NoopAlertSink, dispatch

CODE_STALE = "backup.stale"
CODE_MISSING = "backup.missing"
CODE_INVALID = "backup.invalid_manifest"
CODE_CHECKSUM = "backup.checksum_mismatch"


def _parse_ts(value: object) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError("missing created_at")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("created_at must carry a timezone")
    return parsed.astimezone(timezone.utc)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def evaluate(
    manifest_path: Path, max_age_hours: float, *, now: datetime | None = None
) -> dict[str, object]:
    """Return a structured result; `status` is one of ok, stale, missing, invalid."""
    reference = now or datetime.now(timezone.utc)

    if not manifest_path.is_file():
        return {
            "status": "missing",
            "reason": "manifest not found",
            "manifest": str(manifest_path),
        }

    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        artifacts = payload["artifacts"]
        if not isinstance(artifacts, list) or not artifacts:
            raise ValueError("artifacts must be a non-empty list")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {
            "status": "invalid",
            "reason": f"manifest is malformed: {type(exc).__name__}",
            "manifest": str(manifest_path),
        }

    newest_age_hours: float | None = None
    newest_path: str | None = None

    for entry in artifacts:
        if not isinstance(entry, dict):
            return {
                "status": "invalid",
                "reason": "artifact entry is not an object",
                "manifest": str(manifest_path),
            }
        raw_path = entry.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            return {
                "status": "invalid",
                "reason": "artifact entry has no path",
                "manifest": str(manifest_path),
            }
        artifact = Path(raw_path)
        if not artifact.is_absolute():
            artifact = manifest_path.parent / artifact
        if not artifact.is_file():
            return {
                "status": "missing",
                "reason": "artifact missing",
                "artifact": str(artifact),
                "manifest": str(manifest_path),
            }
        try:
            created = _parse_ts(entry.get("created_at"))
        except ValueError as exc:
            return {
                "status": "invalid",
                "reason": f"invalid created_at: {exc}",
                "artifact": str(artifact),
            }
        expected = entry.get("sha256")
        if expected is not None:
            if not isinstance(expected, str) or len(expected) != 64:
                return {
                    "status": "invalid",
                    "reason": "invalid sha256 field",
                    "artifact": str(artifact),
                }
            if _sha256(artifact) != expected:
                return {
                    "status": "checksum_mismatch",
                    "reason": "artifact checksum does not match manifest",
                    "artifact": str(artifact),
                }
        age_hours = (reference - created).total_seconds() / 3600.0
        if newest_age_hours is None or age_hours < newest_age_hours:
            newest_age_hours = age_hours
            newest_path = str(artifact)
            newest_created = created.isoformat()

    assert newest_age_hours is not None  # artifacts is non-empty
    if newest_age_hours > max_age_hours:
        return {
            "status": "stale",
            "reason": "newest artifact is older than the allowed age",
            "age_hours": round(newest_age_hours, 3),
            "max_age_hours": max_age_hours,
            "artifact": newest_path,
            "created_at": newest_created,
        }
    return {
        "status": "ok",
        "age_hours": round(newest_age_hours, 3),
        "max_age_hours": max_age_hours,
        "artifact": newest_path,
        "created_at": newest_created,
    }


def _alert_for(result: dict[str, object]) -> Alert | None:
    status = result.get("status")
    if status == "ok":
        return None
    code = {
        "stale": CODE_STALE,
        "missing": CODE_MISSING,
        "checksum_mismatch": CODE_CHECKSUM,
    }.get(str(status), CODE_INVALID)
    age = result.get("age_hours")
    threshold = result.get("max_age_hours")
    return Alert(
        code=code,
        severity="warning",
        message=f"backup freshness check failed: {result.get('reason', status)}",
        observed=float(age) if isinstance(age, (int, float)) else None,
        threshold=float(threshold) if isinstance(threshold, (int, float)) else None,
    )


def main(argv: list[str] | None = None, sink: AlertSink | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--max-age-hours", type=float, required=True)
    args = parser.parse_args(argv)
    if args.max_age_hours <= 0:
        parser.error("--max-age-hours must be positive")

    result = evaluate(args.manifest, args.max_age_hours)
    alert = _alert_for(result)
    if alert is not None:
        # A failing sink must not change the exit code; it is reported alongside.
        result["alert_dispatched"] = dispatch(sink if sink is not None else NoopAlertSink(), alert)
        result["alert_code"] = alert.code
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
