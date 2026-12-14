"""Deterministic lag/deviation analysis (ADR-5 evidence, ADR-4 classification only).

Every test here is pure: no database, no network, no clock. That is the point — the
analysis must be reproducible from append-only evidence alone, and it must refuse to
classify when the evidence is thin (``DEC-MIN-EVIDENCE``).

Scope note: this engine classifies only. It never recommends a revision without
sufficient evidence, and it never rewrites history (ADR-5).
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.engines.adherence import (
    LAG_BANDS,
    MIN_OBSERVATION_DAYS,
    assess_adherence,
)

STUDENT = uuid4()


def make_log(
    *,
    completed: list[str] | None = None,
    missed: list[str] | None = None,
    minutes: int = 60,
    day: int = 0,
    student_id=None,
    **overrides,
):
    row = {
        "id": uuid4(),
        "student_id": student_id or STUDENT,
        "completed_units": completed if completed is not None else [],
        "missed_units": missed if missed is not None else [],
        "duration_spent_minutes": minutes,
        "created_at": datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(days=day),
    }
    row.update(overrides)
    return row


# --- Core classification ---------------------------------------------------------


@pytest.mark.parametrize(
    "completed,missed,expected",
    [
        (3, 0, "on_track"),      # 1.00
        (2, 1, "mild_lag"),      # 0.667 -> mild band
        (1, 2, "significant_lag"),  # 0.333
        (0, 3, "critical_lag"),  # 0.00
    ],
)
def test_lag_classification_bands(completed, missed, expected):
    logs = [
        make_log(completed=[f"c{day}" for day in range(completed)],
                 missed=[f"m{day}" for day in range(missed)],
                 day=day)
        for day in range(MIN_OBSERVATION_DAYS)
    ]
    result = assess_adherence(logs, student_id=STUDENT)
    assert result["evidence_state"] == "sufficient"
    assert result["lag_class"] == expected


def test_completion_rate_is_exact_and_deterministic():
    logs = [
        make_log(completed=["a", "b"], missed=["c"], day=0),
        make_log(completed=["d", "e", "f"], missed=[], day=1),
    ]
    first = assess_adherence(logs, student_id=STUDENT)
    second = assess_adherence(list(reversed(logs)), student_id=STUDENT)

    # 5 completed of 6 total -> 83.33%, which lands in mild_lag (floor 0.60).
    assert first["completed_units"] == 5
    assert first["missed_units"] == 1
    assert first["completion_rate_percent"] == "83.33"
    assert first["lag_class"] == "mild_lag"
    # Input order must not change the verdict.
    assert first == second


def test_multi_day_totals_accumulate_across_observations():
    logs = [
        make_log(completed=["a"], missed=["b"], minutes=30, day=0),
        make_log(completed=["c", "d"], missed=[], minutes=90, day=1),
        make_log(completed=[], missed=["e"], minutes=15, day=2),
    ]
    result = assess_adherence(logs, student_id=STUDENT)
    assert result["completed_units"] == 3
    assert result["missed_units"] == 2
    assert result["actual_minutes"] == 135
    assert result["observation_days"] == 3
    assert result["total_rows"] == 3


# --- Time dimension / deviation direction ---------------------------------------


def test_time_deficit_requires_a_real_denominator():
    logs = [make_log(completed=["a"], minutes=20, day=d) for d in range(2)]

    unknown = assess_adherence(logs, student_id=STUDENT)
    assert unknown["deviation_direction"] == "unknown"
    assert unknown["time_completion_ratio"] is None
    assert "time_denominator_unavailable" in unknown["warnings"]

    derived = assess_adherence(logs, student_id=STUDENT, daily_capacity_minutes=120)
    assert derived["planned_minutes"] == 240  # 120 * 2 observation days
    assert derived["deviation_direction"] == "time_deficit"


@pytest.mark.parametrize(
    "minutes,expected",
    [(120, "aligned"), (200, "time_surplus"), (30, "time_deficit")],
)
def test_deviation_direction_from_actual_time(minutes, expected):
    logs = [make_log(completed=["a"], minutes=minutes, day=d) for d in range(2)]
    result = assess_adherence(logs, student_id=STUDENT, planned_minutes=240)
    assert result["deviation_direction"] == expected


def test_small_time_difference_is_treated_as_aligned():
    logs = [make_log(completed=["a"], minutes=110, day=d) for d in range(2)]
    result = assess_adherence(logs, student_id=STUDENT, planned_minutes=240)
    assert result["deviation_direction"] == "aligned"


# --- DEC-MIN-EVIDENCE: refuse to guess -------------------------------------------


def test_no_logs_yields_insufficient_evidence():
    result = assess_adherence([], student_id=STUDENT)
    assert result["evidence_state"] == "insufficient_evidence"
    assert result["lag_class"] is None
    assert result["revision_recommended"] is False
    assert "no_progress_logs" in result["insufficient_evidence_reasons"]


def test_single_day_is_not_enough_evidence():
    result = assess_adherence([make_log(completed=["a"], missed=["b"])], student_id=STUDENT)
    assert result["evidence_state"] == "insufficient_evidence"
    assert result["lag_class"] is None
    assert "insufficient_observation_days" in result["insufficient_evidence_reasons"]


def test_single_day_never_recommends_a_revision_even_when_performing_badly():
    result = assess_adherence([make_log(missed=["a", "b", "c"])], student_id=STUDENT)
    assert result["revision_recommended"] is False
    assert result["lag_class"] is None


@pytest.mark.parametrize(
    "second_timestamp, days, classification",
    [
        ("2026-12-01T22:00:00Z", 1, None),
        ("2026-12-02T00:30:00+02:00", 1, None),  # December 1 in UTC.
        ("2026-12-02T00:00:00Z", 2, "critical_lag"),
        ("invalid-timestamp", 1, None),
    ],
)
def test_revision_gate_counts_usable_utc_calendar_days(second_timestamp, days, classification):
    logs = [make_log(missed=["a"]), make_log(missed=["a"], created_at=second_timestamp)]
    result = assess_adherence(logs, student_id=STUDENT)
    assert result["observation_days"] == days
    assert result["usable_rows"] == (1 if second_timestamp == "invalid-timestamp" else 2)
    assert result["evidence_state"] == ("sufficient" if classification else "insufficient_evidence")
    assert result["lag_class"] == classification
    assert result["revision_recommended"] is bool(classification)


@pytest.mark.parametrize(
    "missing_field", ["completed_units", "missed_units", "duration_spent_minutes"]
)
def test_missing_required_field_blocks_classification(missing_field):
    logs = [
        make_log(completed=["a"], day=0),
        make_log(completed=["b"], day=1, **{missing_field: None}),
    ]
    result = assess_adherence(logs, student_id=STUDENT)
    assert result["evidence_state"] == "insufficient_evidence"
    assert "incomplete_required_fields" in result["insufficient_evidence_reasons"]
    assert result["dropped_rows"][0]["reason"].startswith("missing_field:")


def test_empty_observations_do_not_count_as_evidence():
    logs = [make_log(day=0), make_log(day=1), make_log(completed=["a"], day=2)]
    result = assess_adherence(logs, student_id=STUDENT)
    assert result["usable_rows"] == 1
    assert result["evidence_state"] == "insufficient_evidence"


def test_malformed_unit_lists_and_durations_are_rejected_not_coerced():
    logs = [
        make_log(completed=["a"], day=0),
        make_log(completed="not-a-list", day=1),
        make_log(minutes="45", day=2),
        make_log(minutes=True, day=3),
        make_log(minutes=-5, day=4),
    ]
    result = assess_adherence(logs, student_id=STUDENT)
    reasons = {row["reason"] for row in result["dropped_rows"]}
    assert "malformed_unit_list" in reasons
    assert "invalid_duration" in reasons
    # "45" is a string, so it must not silently become 45 minutes.
    assert result["usable_rows"] == 1


# --- Tenant isolation -----------------------------------------------------------


def test_cross_tenant_row_is_rejected():
    other = uuid4()
    logs = [make_log(completed=["a"], day=0), make_log(completed=["b"], day=1, student_id=other)]
    with pytest.raises(ValueError, match="different student"):
        assess_adherence(logs, student_id=STUDENT)


def test_missing_student_id_is_rejected():
    with pytest.raises(ValueError, match="student_id is required"):
        assess_adherence([make_log()], student_id=None)


# --- Revision recommendation gate ------------------------------------------------


def test_revision_recommended_only_for_significant_lag_with_sufficient_evidence():
    bad = [make_log(completed=["a"], missed=["b", "c"], day=d) for d in range(2)]
    assert assess_adherence(bad, student_id=STUDENT)["revision_recommended"] is True

    good = [make_log(completed=["a", "b", "c"], day=d) for d in range(2)]
    assert assess_adherence(good, student_id=STUDENT)["revision_recommended"] is False


def test_engine_is_pure_and_reports_its_thresholds():
    logs = [make_log(completed=["a"], day=d) for d in range(2)]
    before = [dict(row) for row in logs]
    result = assess_adherence(logs, student_id=STUDENT)
    assert logs == before, "analysis must not mutate the evidence it reads"
    assert result["thresholds"]["min_observation_days"] == MIN_OBSERVATION_DAYS
    assert [[str(floor), label] for floor, label in LAG_BANDS] == result["thresholds"]["lag_bands"]
