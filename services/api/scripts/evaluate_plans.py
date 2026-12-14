#!/usr/bin/env python3
"""Synthetic consultation rubric; no external inference or Telegram delivery."""

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai.provider import DeterministicRuleFallbackPlanner  # noqa: E402
from app.engines.catalog import catalog_from_resources  # noqa: E402
from app.engines.validator import DeterministicValidationError, DeterministicValidator  # noqa: E402
from app.schemas.planning import IntakeSlots  # noqa: E402
from tests.synthetic_catalog import get_resources_for_stage  # noqa: E402

API_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = API_ROOT / "tests/fixtures/offline_plans.json"
SCORECARD_SCHEMA_VERSION = 1
OBSERVER_PLUGIN = "offline_consultation_observer"


def planning_observation(case: dict) -> tuple[dict, dict[str, bool]]:
    intake = IntakeSlots.model_validate(case["intake"])
    resources = get_resources_for_stage(intake.stage_code)
    proposal = DeterministicRuleFallbackPlanner.generate_fallback_plan(intake, resources)
    if proposal.get("items") == []:
        # The fallback exposes an empty proposal, not a finer-grained refusal code.
        return {"verdict": "refuse_plan", "reason": "empty_proposal", "items": 0}, {}

    catalog = catalog_from_resources(resources)
    try:
        validated = DeterministicValidator.validate_and_parse_proposal(proposal, intake, catalog)
    except DeterministicValidationError as exc:
        return {"verdict": "invalid_proposal", "reason": type(exc).__name__}, {"validator": False}
    ids = [item.resource_version_id for item in validated.items]
    minutes = sum(item.duration_minutes for item in validated.items)
    weak = set(intake.weak_subjects)
    covered = {catalog[resource_id].subject for resource_id in ids} & weak
    actual = {
        "verdict": "generate_plan",
        "reason": "validator_accepted",
        "items": len(ids),
        "total_minutes": minutes,
        "capacity_minutes": intake.daily_study_capacity_minutes,
        "weak_subject_coverage": len(covered) / len(weak) if weak else None,
    }
    return actual, {"validator": True, "within_capacity": minutes <= actual["capacity_minutes"]}


def matches(expected: Any, actual: Any) -> bool:
    if isinstance(expected, dict):
        return isinstance(actual, dict) and expected.keys() == actual.keys() and all(
            matches(value, actual[key]) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return isinstance(actual, list) and len(expected) == len(actual) and all(
            matches(a, b) for a, b in zip(expected, actual, strict=True)
        )
    return type(expected) is type(actual) and expected == actual


def score_case(case: dict, actual: dict, checks: dict[str, bool]) -> dict:
    expected = case["expected"]
    comparisons = {
        f"expected.{key}": key in actual and matches(value, actual[key])
        for key, value in expected.items()
    }
    results = {**checks, **comparisons}
    return {
        "id": case["id"],
        "source": case.get("test_node", "deterministic_planner_and_validator"),
        "expected": expected,
        "actual": actual,
        "observed_reason": actual.get("reason"),
        "checks": results,
        "passed": bool(results) and all(results.values()),
    }


class ApiEvidence:
    """Capture only explicit safe fields from selected real API/PostgreSQL regressions."""

    def __init__(self) -> None:
        self.observations: dict[str, dict] = {}
        self.passed_phases: dict[str, set[str]] = {}

    def pytest_configure(self, config: Any) -> None:
        config.pluginmanager.register(self.observe, OBSERVER_PLUGIN)

    def observe(self, case_id: str, actual: dict) -> None:
        if case_id in self.observations:
            raise ValueError("Duplicate offline API observation")
        self.observations[case_id] = actual

    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.passed and not hasattr(report, "wasxfail"):
            self.passed_phases.setdefault(report.nodeid, set()).add(report.when)


def run_api_cases(cases: list[dict]) -> tuple[ApiEvidence, int]:
    import pytest
    from psycopg.conninfo import conninfo_to_dict

    from app.core.config import settings
    from scripts.migrate_check import require_test_database

    test_db = os.environ.get("TEST_DATABASE_URL", "")
    require_test_database(test_db)
    connection = conninfo_to_dict(test_db)
    if (connection.get("host") not in {"127.0.0.1", "::1", "localhost"}
            or "hostaddr" in connection or "service" in connection
            or any(os.environ.get(key) for key in ("PGHOSTADDR", "PGSERVICE"))):
        raise ValueError("Offline evaluation requires a disposable loopback database")
    if settings.TEST_DATABASE_URL != test_db:
        raise ValueError("Offline evaluation test database settings do not match")
    if settings.NINEROUTER_ENABLED or settings.TELEGRAM_DELIVERY_ENABLED:
        raise ValueError("External integrations must be disabled for offline evaluation")
    if Path.cwd() != API_ROOT:
        raise ValueError("Run the API scorecard from services/api")
    evidence = ApiEvidence()
    nodes = list(dict.fromkeys(case["test_node"] for case in cases))
    exit_code = pytest.main(
        ["-c", str(API_ROOT / "pyproject.toml"), "-o", "addopts=", "-p", "no:cacheprovider",
         "--maxfail=0", "-q", *nodes],
        plugins=[evidence],
    )
    return evidence, int(exit_code)


def evaluate(dataset_path: Path = DEFAULT_DATASET, *, with_api: bool = False) -> dict:
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    if dataset["version"] != 3 or dataset["kind"] != "synthetic_offline":
        raise ValueError("Unsupported offline evaluation dataset")
    cases, api_cases = dataset["cases"], dataset["api_cases"]
    ids = [case["id"] for case in cases + api_cases]
    if not cases or not api_cases or len(set(ids)) != len(ids):
        raise ValueError("Offline evaluation case IDs must be unique and nonempty")
    if any(not {"verdict", "reason"} <= case["expected"].keys() for case in cases + api_cases):
        raise ValueError("Golden expectations must include verdict and reason")

    results = []
    for case in cases:
        try:
            actual, checks = planning_observation(case)
        except Exception as exc:
            # No arbitrary exception text; continue scoring later cases.
            actual, checks = {"reason": type(exc).__name__}, {"execution": False}
        results.append(score_case(case, actual, checks))

    suite_checks: dict[str, dict] = {}
    if with_api:
        try:
            evidence, exit_code = run_api_cases(api_cases)
            suite_checks["api_runner"] = {"passed": exit_code == 0, "exit_code": exit_code}
        except Exception as exc:
            evidence = ApiEvidence()
            suite_checks["api_runner"] = {"passed": False, "error_type": type(exc).__name__}
        for case in api_cases:
            actual = evidence.observations.get(case["id"], {})
            phases = evidence.passed_phases.get(case["test_node"], set())
            results.append(score_case(case, actual, {
                "observation_present": bool(actual),
                "api_regression_passed": phases == {"setup", "call", "teardown"},
            }))

    passed = sum(result["passed"] for result in results)
    return {
        "schema_version": SCORECARD_SCHEMA_VERSION,
        "dataset_version": dataset["version"],
        "scope": "planning_and_api" if with_api else "planning_only",
        "synthetic_only": True,
        "passed": passed == len(results) and all(c["passed"] for c in suite_checks.values()),
        "summary": {"total": len(results), "passed": passed, "failed": len(results) - passed},
        "suite_checks": suite_checks,
        "cases": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--with-api", action="store_true", help="include PG-backed API cases")
    args = parser.parse_args(argv)
    if args.with_api and args.output is None:
        parser.error("--with-api requires --output (pytest also writes to stdout)")
    report = evaluate(args.dataset, with_api=args.with_api)
    rendered = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
