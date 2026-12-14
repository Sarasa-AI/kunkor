"""Deterministic lag and deviation analysis over append-only progress evidence.

This module is a pure function of its inputs: no database, no network, no clock, no
randomness. Given the same log rows it always returns the same classification, which
is what makes it safe to attach to a plan-revision decision.

Design constraints that follow from the accepted architecture:

* ADR-5 (append-only evidence) — logs are read as immutable history. Nothing here
  rewrites, merges, or back-fills a row. The output is derived, never stored in place
  of the evidence.
* D-07 / ADR-4 — this engine only *classifies*. It never invents a plan, never
  mutates state, and never triggers a revision by itself. It returns a recommendation
  that the caller may act on.
* D-13 — missing trusted content or missing history is reported as an explicit
  uncertainty state, never filled with plausible-looking numbers.

Evidence sufficiency (the ``DEC-MIN-EVIDENCE`` rule) is deliberately conservative.
Reporting a lag classification from a single day, or from rows with absent required
fields, would turn noise into a plan revision. When the evidence is thin the engine
says so and refuses to recommend a revision.

The thresholds are module-level constants so a policy change is a one-line, reviewable
diff rather than a scattered literal.
"""

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Literal, Optional, Sequence

EvidenceState = Literal["sufficient", "insufficient_evidence"]
LagClass = Literal["on_track", "mild_lag", "significant_lag", "critical_lag"]
DeviationDirection = Literal["time_deficit", "time_surplus", "aligned", "unknown"]

# --- DEC-MIN-EVIDENCE thresholds -------------------------------------------------
# At least this many distinct observation days before any lag verdict is issued.
MIN_OBSERVATION_DAYS = 2
# Fraction of rows that must carry every required field. 1.0 means a single malformed
# row makes the sample untrustworthy rather than silently shrinking the denominator.
MIN_REQUIRED_FIELD_COVERAGE = Decimal("1.0")

# Completion-ratio bands, highest first. The first band whose floor is met wins.
#   0.85+ on track, 0.60+ mild lag, 0.30+ significant lag, else critical.
LAG_BANDS: tuple[tuple[Decimal, LagClass], ...] = (
    (Decimal("0.85"), "on_track"),
    (Decimal("0.60"), "mild_lag"),
    (Decimal("0.30"), "significant_lag"),
    (Decimal("0.00"), "critical_lag"),
)

# A revision is only *recommended* at these classes, and only with sufficient evidence.
REVISION_RECOMMENDED_CLASSES: frozenset[LagClass] = frozenset(
    {"significant_lag", "critical_lag"}
)

# Tolerance before a time difference counts as a deviation rather than noise.
TIME_DEVIATION_TOLERANCE = Decimal("0.10")

REQUIRED_LOG_FIELDS = ("completed_units", "missed_units", "duration_spent_minutes")


def _as_decimal(value: Any) -> Optional[Decimal]:
    """Coerce a numeric evidence field, or return None for anything unusable.

    Booleans are rejected explicitly: ``True`` is an ``int`` in Python and would
    otherwise slip through as a duration of one minute.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except Exception:
            return None
    return None


def _unit_ids(value: Any) -> Optional[list[str]]:
    """Return a unit-id list, or None when the field is not a list of strings."""
    if isinstance(value, (list, tuple)):
        if all(isinstance(item, str) for item in value):
            return list(value)
    return None


def _sort_key(row: dict[str, Any]) -> tuple[str, str]:
    created = row.get("created_at")
    if isinstance(created, datetime):
        created_key = created.isoformat()
    else:
        created_key = str(created) if created is not None else ""
    return (created_key, str(row.get("id", "")))


def _observation_day(value: Any) -> date | None:
    """Use UTC calendar dates, independent of the database session time zone."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc).date()


def _classify(ratio: Decimal) -> LagClass:
    for floor, label in LAG_BANDS:
        if ratio >= floor:
            return label
    return "critical_lag"


def assess_adherence(
    logs: Sequence[dict[str, Any]],
    *,
    student_id: Any,
    planned_minutes: Optional[int] = None,
    daily_capacity_minutes: Optional[int] = None,
    min_observation_days: int = MIN_OBSERVATION_DAYS,
) -> dict[str, Any]:
    """Classify multi-day adherence from immutable progress logs.

    Args:
        logs: Rows from ``daily_progress_logs`` for one student.
        student_id: The student the caller is authorised for. Required, and every row
            must match it: a cross-tenant row is a caller bug, not analysable data.
        planned_minutes: Optional planned minutes for the observed window. Without it
            (and without ``daily_capacity_minutes``) the time dimension is reported as
            unknown instead of being guessed.
        daily_capacity_minutes: Optional fallback denominator, multiplied by the number
            of distinct observation days.
        min_observation_days: Evidence threshold; overridable for tests only.

    Returns:
        A plain dict with the classification, the evidence state, and the reasons
        behind it. Safe to serialise and to log (it contains no free-text notes).
    """
    if student_id is None:
        raise ValueError("student_id is required for adherence analysis.")

    ordered = sorted(logs, key=_sort_key)
    reasons: list[str] = []
    warnings: list[str] = []

    # --- Tenant isolation: fail loudly rather than analyse mixed evidence ---------
    for index, row in enumerate(ordered):
        row_student = row.get("student_id")
        if row_student is not None and str(row_student) != str(student_id):
            raise ValueError(
                f"Progress log at index {index} belongs to a different student; "
                "refusing to analyse mixed-tenant evidence."
            )

    # --- Strict field validation --------------------------------------------------
    completed_total = 0
    missed_total = 0
    actual_minutes_total = 0
    observation_days: set[date] = set()
    usable_rows = 0
    dropped: list[dict[str, str]] = []

    for index, row in enumerate(ordered):
        missing = [field for field in REQUIRED_LOG_FIELDS if row.get(field) is None]
        completed = _unit_ids(row.get("completed_units"))
        missed = _unit_ids(row.get("missed_units"))
        minutes = _as_decimal(row.get("duration_spent_minutes"))

        if missing:
            dropped.append({"index": str(index), "reason": "missing_field:" + ",".join(missing)})
            continue
        if completed is None or missed is None:
            dropped.append({"index": str(index), "reason": "malformed_unit_list"})
            continue
        if minutes is None or minutes < 0 or minutes != minutes.to_integral_value():
            dropped.append({"index": str(index), "reason": "invalid_duration"})
            continue
        if not completed and not missed:
            dropped.append({"index": str(index), "reason": "empty_observation"})
            continue

        day = _observation_day(row.get("created_at"))
        if day is None:
            dropped.append({"index": str(index), "reason": "invalid_observation_timestamp"})
            continue

        completed_total += len(completed)
        missed_total += len(missed)
        actual_minutes_total += int(minutes)
        usable_rows += 1
        observation_days.add(day)

    coverage = (
        Decimal(usable_rows) / Decimal(len(ordered)) if ordered else Decimal("0")
    )

    # --- Evidence sufficiency (DEC-MIN-EVIDENCE) ---------------------------------
    # Multiple usable reports on the same UTC date contribute only one day to D-16.
    sufficient = True
    if not ordered:
        sufficient = False
        reasons.append("no_progress_logs")
    if len(observation_days) < min_observation_days:
        sufficient = False
        reasons.append("insufficient_observation_days")
    if coverage < MIN_REQUIRED_FIELD_COVERAGE:
        sufficient = False
        reasons.append("incomplete_required_fields")

    units_total = completed_total + missed_total
    completion_ratio = (
        Decimal(completed_total) / Decimal(units_total) if units_total else Decimal("0")
    )

    # --- Time dimension: only with a real denominator ----------------------------
    denominator: Optional[int] = None
    if planned_minutes is not None:
        denominator = int(planned_minutes)
    elif daily_capacity_minutes is not None:
        denominator = int(daily_capacity_minutes) * len(observation_days)

    time_ratio: Optional[Decimal] = None
    direction: DeviationDirection = "unknown"
    if denominator is not None and denominator > 0:
        time_ratio = Decimal(actual_minutes_total) / Decimal(denominator)
        delta = time_ratio - Decimal("1")
        if delta < -TIME_DEVIATION_TOLERANCE:
            direction = "time_deficit"
        elif delta > TIME_DEVIATION_TOLERANCE:
            direction = "time_surplus"
        else:
            direction = "aligned"
    elif usable_rows:
        warnings.append("time_denominator_unavailable")

    lag_class: Optional[LagClass] = _classify(completion_ratio) if sufficient else None
    if not sufficient:
        lag_class = None
        direction = "unknown"

    revision_recommended = bool(
        sufficient and lag_class in REVISION_RECOMMENDED_CLASSES
    )

    return {
        "evidence_state": "sufficient" if sufficient else "insufficient_evidence",
        "insufficient_evidence_reasons": [] if sufficient else reasons,
        "warnings": warnings,
        "lag_class": lag_class,
        "completion_ratio": str(completion_ratio.quantize(Decimal("0.0001"))),
        "completion_rate_percent": str(
            (completion_ratio * 100).quantize(Decimal("0.01"))
        ),
        "completed_units": completed_total,
        "missed_units": missed_total,
        "actual_minutes": actual_minutes_total,
        "planned_minutes": denominator,
        "time_completion_ratio": (
            str(time_ratio.quantize(Decimal("0.0001"))) if time_ratio is not None else None
        ),
        "deviation_direction": direction,
        "observation_days": len(observation_days),
        "distinct_observations": usable_rows,  # Report count for diagnostics, not the D-16 gate.
        "usable_rows": usable_rows,
        "total_rows": len(ordered),
        "field_coverage": str(coverage.quantize(Decimal("0.0001"))),
        "dropped_rows": dropped,
        "revision_recommended": revision_recommended,
        "thresholds": {
            "min_observation_days": min_observation_days,
            "min_required_field_coverage": str(MIN_REQUIRED_FIELD_COVERAGE),
            "lag_bands": [[str(floor), label] for floor, label in LAG_BANDS],
            "time_deviation_tolerance": str(TIME_DEVIATION_TOLERANCE),
        },
    }
