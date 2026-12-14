"""The synthetic scorecard gates behavior, not educational quality."""

import json

from scripts import evaluate_plans as runner
from tests.synthetic_catalog import SYNTHETIC_RESOURCES


def test_synthetic_catalog_never_claims_content_authorization():
    for resource in SYNTHETIC_RESOURCES:
        assert resource["verification_status"] == "UNVERIFIED"
        assert resource["domain_approval"] == "PENDING"
        assert resource["provenance"] == "local_synthetic_fixture"
        assert resource["full_content_access"] is False
        assert resource["content_license_id"] is None


def test_offline_positive_and_negative_evaluations_are_reproducible():
    report = runner.evaluate()
    assert report == runner.evaluate()
    assert report["schema_version"] == 1
    assert report["dataset_version"] == 3
    assert report["scope"] == "planning_only"
    assert report["summary"] == {"total": 12, "passed": 12, "failed": 0}
    cases = report["cases"]
    positive = [case for case in cases if case["actual"]["verdict"] == "generate_plan"]
    negative = [case for case in cases if case["actual"]["verdict"] == "refuse_plan"]
    assert len(positive) == 9 and len(negative) == 3
    assert all(c["checks"]["validator"] and c["checks"]["within_capacity"] for c in positive)
    assert all(c["observed_reason"] == "empty_proposal" for c in negative)


def test_failed_golden_expectation_does_not_replace_observation_or_abort_output(tmp_path):
    dataset = json.loads(runner.DEFAULT_DATASET.read_text())
    target = next(case for case in dataset["cases"] if case["id"] == "missing_grade")
    target["expected"]["reason"] = "deliberate_mismatch"
    fixture = tmp_path / "scenarios.json"
    fixture.write_text(json.dumps(dataset))
    output = tmp_path / "scorecard.json"
    assert runner.main(["--dataset", str(fixture), "--output", str(output)]) == 1
    report = json.loads(output.read_text())
    assert report["summary"] == {"total": 12, "passed": 11, "failed": 1}
    failed = next(case for case in report["cases"] if not case["passed"])
    assert failed["id"] == "missing_grade"
    assert failed["observed_reason"] == "empty_proposal"
    assert failed["checks"]["expected.reason"] is False
    assert report["cases"][-1]["passed"]


def test_hard_validator_rejection_is_reported_and_later_cases_run(monkeypatch):
    planner = runner.DeterministicRuleFallbackPlanner
    original = planner.generate_fallback_plan

    def over_capacity(intake, resources):
        proposal = original(intake, resources)
        if intake.stage_code == "primary_low":
            proposal["items"][0]["duration_minutes"] = 601
        return proposal

    monkeypatch.setattr(planner, "generate_fallback_plan", over_capacity)
    report = runner.evaluate()
    assert not report["passed"] and report["summary"]["failed"] == 1
    first = report["cases"][0]
    assert first["actual"]["verdict"] == "invalid_proposal"
    assert first["checks"]["validator"] is False
    assert report["cases"][-1]["passed"]


def test_api_scorecard_fails_closed_on_missing_or_unpassed_observations(monkeypatch):
    evidence = runner.ApiEvidence()
    dataset = json.loads(runner.DEFAULT_DATASET.read_text())
    first = dataset["api_cases"][0]
    evidence.observe(first["id"], {"verdict": "clarification_required", "reason": "capacity"})
    # A result alone doesn't mean pytest passed all phases of the case.
    evidence.passed_phases[first["test_node"]] = {"setup", "call"}
    monkeypatch.setattr(runner, "run_api_cases", lambda _: (evidence, 1))
    report = runner.evaluate(with_api=True)
    assert not report["passed"] and not report["suite_checks"]["api_runner"]["passed"]
    assert report["summary"] == {"total": 20, "passed": 12, "failed": 8}
    assert report["cases"][12]["checks"]["observation_present"] is True
    assert report["cases"][12]["checks"]["api_regression_passed"] is False
    assert report["cases"][-1]["checks"]["observation_present"] is False


def test_structural_diff_uses_typed_expected_fields():
    case = {"id": "revision", "expected": {"diff": {"next_revision_no": 2}}}
    for actual, passed in [(2, True), (3, False), (2.0, False)]:
        result = runner.score_case(case, {"diff": {"next_revision_no": actual}}, {})
        assert result["checks"]["expected.diff"] is passed
        assert result["passed"] is passed
