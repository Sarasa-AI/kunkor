"""Deterministic structural diff between two study-plan versions.

A revision is only auditable if the change between versions is stated explicitly rather
than inferred from a re-run. This module compares two item lists positionally by
``resource_version_id`` and reports added / removed / modified / reordered blocks plus
the duration and subject deltas.

Pure and deterministic: no database, no clock, no randomness. The output is plain JSON
so it can be stored alongside the plan revision and read back years later.
"""

from typing import Any, Optional, Sequence

# A duration change smaller than this is treated as noise rather than a modification.
DURATION_TOLERANCE_MINUTES = 0

DIFF_SCHEMA_VERSION = "1.0"


def _index_by_resource(items: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for item in items:
        resource_id = item.get("resource_version_id")
        if not isinstance(resource_id, str):
            raise ValueError("Every plan item needs a resource_version_id.")
        if resource_id in indexed:
            raise ValueError(
                f"Duplicate resource_version_id '{resource_id}' in plan items; "
                "a diff needs a unique identity per block."
            )
        indexed[resource_id] = item
    return indexed


def _duration(item: dict[str, Any]) -> Optional[int]:
    value = item.get("duration_minutes")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def compute_plan_diff(
    previous_items: Sequence[dict[str, Any]],
    next_items: Sequence[dict[str, Any]],
    *,
    trigger_reason: Optional[str] = None,
    previous_revision_no: Optional[int] = None,
    next_revision_no: Optional[int] = None,
) -> dict[str, Any]:
    """Return a structured, deterministic diff of two plan versions.

    Args:
        previous_items: Items of the superseded version, in their stored order.
        next_items: Items of the new version, in their stored order.
        trigger_reason: Why the revision happened (e.g. the S2-01 lag class). Recorded
            verbatim so the evidence behind a revision is never lost.
        previous_revision_no / next_revision_no: Recorded for traceability.

    Returns:
        A JSON-safe dict with the change sets, per-block modifications, order change,
        duration/subject deltas, and the trigger reason.
    """
    previous_index = _index_by_resource(previous_items)
    next_index = _index_by_resource(next_items)

    previous_ids = [item["resource_version_id"] for item in previous_items]
    next_ids = [item["resource_version_id"] for item in next_items]

    previous_set, next_set = set(previous_ids), set(next_ids)
    added = [rid for rid in next_ids if rid not in previous_set]
    removed = [rid for rid in previous_ids if rid not in next_set]

    previous_durations = {
        rid: _duration(item) for rid, item in previous_index.items()
    }
    next_durations = {rid: _duration(item) for rid, item in next_index.items()}

    modified: list[dict[str, Any]] = []
    subject_changes: list[dict[str, Any]] = []
    for rid in next_ids:
        if rid not in previous_index:
            continue
        before, after = previous_index[rid], next_index[rid]
        before_duration, after_duration = previous_durations[rid], next_durations[rid]

        duration_changed = False
        delta: Optional[int] = None
        if before_duration is not None and after_duration is not None:
            raw_delta = after_duration - before_duration
            duration_changed = abs(raw_delta) > DURATION_TOLERANCE_MINUTES
            delta = raw_delta

        before_subject, after_subject = before.get("subject"), after.get("subject")
        subject_changed = before_subject != after_subject and (
            before_subject is not None or after_subject is not None
        )

        before_prereq = list(before.get("prerequisites") or [])
        after_prereq = list(after.get("prerequisites") or [])

        entry: dict[str, Any] = {}
        if duration_changed:
            entry["duration"] = {
                "before": before_duration,
                "after": after_duration,
                "delta": delta,
            }
        if subject_changed:
            entry["subject"] = {"before": before_subject, "after": after_subject}
            subject_changes.append(
                {"resource_version_id": rid, "before": before_subject, "after": after_subject}
            )
        if before_prereq != after_prereq:
            entry["prerequisites"] = {"before": before_prereq, "after": after_prereq}
        if entry:
            entry["resource_version_id"] = rid
            modified.append(entry)

    shared_previous = [rid for rid in previous_ids if rid in next_set]
    shared_next = [rid for rid in next_ids if rid in previous_set]

    previous_duration_total = sum(
        d for d in previous_durations.values() if d is not None
    )
    next_duration_total = sum(d for d in next_durations.values() if d is not None)

    if not previous_items and not next_items:
        change_kind = "empty"
    elif not previous_items:
        change_kind = "initial"
    elif previous_set == next_set and shared_previous == shared_next and not modified:
        change_kind = "unchanged"
    elif previous_set == next_set and shared_previous != shared_next:
        change_kind = "reordered"
    elif not added and not removed and modified and shared_previous == shared_next:
        change_kind = "modified"
    else:
        change_kind = "structural"

    return {
        "schema_version": DIFF_SCHEMA_VERSION,
        "change_kind": change_kind,
        "trigger_reason": trigger_reason,
        "previous_revision_no": previous_revision_no,
        "next_revision_no": next_revision_no,
        "added": added,
        "removed": removed,
        "modified": modified,
        "subject_changes": subject_changes,
        "reordered": shared_previous != shared_next,
        "previous_order": previous_ids,
        "next_order": next_ids,
        "counts": {
            "previous": len(previous_items),
            "next": len(next_items),
            "added": len(added),
            "removed": len(removed),
            "modified": len(modified),
        },
        "duration_totals": {
            "previous": previous_duration_total,
            "next": next_duration_total,
            "delta": next_duration_total - previous_duration_total,
        },
    }


def summarize_diff(diff: dict[str, Any]) -> str:
    """One-line human-readable summary for logs and the operator API."""
    counts = diff["counts"]
    parts = [
        f"{counts['added']} added",
        f"{counts['removed']} removed",
        f"{counts['modified']} modified",
    ]
    if diff["reordered"]:
        parts.append("reordered")
    reason = diff.get("trigger_reason")
    suffix = f" (reason: {reason})" if reason else ""
    return f"{diff['change_kind']}: " + ", ".join(parts) + suffix
