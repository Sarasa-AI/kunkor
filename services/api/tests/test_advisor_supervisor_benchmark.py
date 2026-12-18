"""TASK-S5-01b offline tests: advisor/Supervisor benchmark and scorecard schema.

Covers: 24/24 benchmark cases pass, repeated-run determinism (byte-identical),
schema-shape validation (pure stdlib; no new dependency), and fail-closed exit 1
on a corrupted golden expectation while still reporting all 24 observations.
"""

import json

from scripts import evaluate_plans as runner

SCHEMA = json.loads(
    (runner.API_ROOT / "tests/fixtures/offline_scorecard.v1.schema.json").read_text(
        encoding="utf-8"
    )
)


def _validate_schema_shape(report: dict) -> None:
    """Check the report against the v1 schema using stdlib only."""
    props = SCHEMA["properties"]
    assert set(SCHEMA["required"]) <= set(report), set(SCHEMA["required"]) - set(report)
    assert SCHEMA["additionalProperties"] is False
    assert set(report) <= set(props), set(report) - set(props)
    assert report["schema_version"] == props["schema_version"]["const"] == 1
    assert report["scope"] in props["scope"]["enum"]
    assert report["synthetic_only"] is True
    assert set(report["summary"]) == {"total", "passed", "failed"}
    suite_props = props["suite_checks"]["properties"]
    assert set(report["suite_checks"]) <= set(suite_props)
    for name, entry in report["suite_checks"].items():
        assert set(entry) <= set(suite_props[name]["properties"])
        assert suite_props[name]["required"][0] in entry
    case_required = props["cases"]["items"]["required"]
    for case in report["cases"]:
        assert set(case_required) <= set(case)
        assert set(case) <= set(props["cases"]["items"]["properties"])
        assert isinstance(case["checks"], dict) and case["checks"]
        assert all(isinstance(v, bool) for v in case["checks"].values())


def test_benchmark_fixture_has_24_unique_cases_across_six_families():
    cases = runner.load_benchmark()
    assert len(cases) == 24
    assert len({case["id"] for case in cases}) == 24
    families: dict[str, int] = {}
    for case in cases:
        families[case["family"]] = families.get(case["family"], 0) + 1
    assert families == {
        "selection_quality": 5,
        "multi_advisor_lift": 4,
        "fault_recovery": 5,
        "tie_breaking": 4,
        "payload_contract": 4,
        "safety_isolation": 2,
    }


def test_benchmark_24_of_24_pass_with_repeated_run_determinism():
    report = runner.evaluate(with_benchmark=True)
    rerun = runner.evaluate(with_benchmark=True)
    assert report == rerun
    assert json.dumps(report, sort_keys=True) == json.dumps(rerun, sort_keys=True)
    assert report["scope"] == "planning_and_benchmark"
    assert report["summary"] == {"total": 36, "passed": 36, "failed": 0}
    assert report["suite_checks"]["advisor_supervisor_benchmark"] == {
        "passed": True,
        "total": 24,
        "failed": 0,
    }
    benchmark_cases = [
        case for case in report["cases"] if case["source"] == runner.BENCHMARK_SOURCE
    ]
    assert len(benchmark_cases) == 24
    assert all(case["passed"] for case in benchmark_cases)
    _validate_schema_shape(report)


def test_baseline_20_case_scorecard_is_unchanged_without_benchmark_flag():
    report = runner.evaluate()
    assert report["summary"] == {"total": 12, "passed": 12, "failed": 0}
    assert report["scope"] == "planning_only"
    assert report["suite_checks"] == {}
    assert "advisor_supervisor_benchmark" not in report["suite_checks"]
    _validate_schema_shape(report)


def test_schema_accepts_the_benchmark_scope_and_suite_check():
    assert SCHEMA["properties"]["scope"]["enum"] == [
        "planning_only",
        "planning_and_api",
        "planning_and_benchmark",
        "planning_and_api_and_benchmark",
    ]
    benchmark_suite = SCHEMA["properties"]["suite_checks"]["properties"][
        "advisor_supervisor_benchmark"
    ]
    assert benchmark_suite["additionalProperties"] is False
    assert set(benchmark_suite["properties"]) == {"passed", "total", "failed", "error_type"}
    report = runner.evaluate(with_benchmark=True)
    _validate_schema_shape(report)
    assert report["passed"] is True


def test_corrupted_benchmark_expectation_exits_one_and_reports_all_24(tmp_path):
    dataset = json.loads(runner.BENCHMARK_DATASET.read_text(encoding="utf-8"))
    target = next(
        case for case in dataset["cases"] if case["id"] == "tie_two_advisors_first_declared"
    )
    target["expected"]["selected"] = "b"  # deliberate corruption: tie must select "a"
    fixture = tmp_path / "corrupted_benchmark.json"
    fixture.write_text(json.dumps(dataset), encoding="utf-8")
    output = tmp_path / "scorecard.json"

    exit_code = runner.main(
        [
            "--benchmark",
            "--benchmark-dataset",
            str(fixture),
            "--output",
            str(output),
        ]
    )
    assert exit_code == 1
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["passed"] is False
    assert report["suite_checks"]["advisor_supervisor_benchmark"] == {
        "passed": False,
        "total": 24,
        "failed": 1,
    }
    assert report["summary"] == {"total": 36, "passed": 35, "failed": 1}
    reported = [
        case for case in report["cases"] if case["source"] == runner.BENCHMARK_SOURCE
    ]
    assert len(reported) == 24
    failed = [case for case in reported if not case["passed"]]
    assert [case["id"] for case in failed] == ["tie_two_advisors_first_declared"]
    assert failed[0]["actual"]["selected"] == "a"
    assert failed[0]["checks"]["expected.selected"] is False
    _validate_schema_shape(report)


def test_unsupported_benchmark_dataset_fails_closed_in_suite_checks(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"version": 99, "kind": "other", "cases": []}), encoding="utf-8")
    report = runner.evaluate(with_benchmark=True, benchmark_dataset=bad)
    assert report["passed"] is False
    assert report["suite_checks"]["advisor_supervisor_benchmark"] == {
        "passed": False,
        "error_type": "ValueError",
    }
    # Baseline planning cases still reported even when the benchmark dataset is bad.
    assert report["summary"]["total"] == 12
