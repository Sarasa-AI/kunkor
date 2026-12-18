#!/usr/bin/env python3
"""Synthetic consultation rubric; no external inference or Telegram delivery."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai.orchestration import AdvisorSpec, PlanningOrchestrator  # noqa: E402
from app.ai.provider import AiProvider, DeterministicRuleFallbackPlanner  # noqa: E402
from app.engines.catalog import catalog_from_resources  # noqa: E402
from app.engines.validator import DeterministicValidationError, DeterministicValidator  # noqa: E402
from app.schemas.planning import IntakeSlots  # noqa: E402
from tests.synthetic_catalog import get_resources_for_stage  # noqa: E402

API_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = API_ROOT / "tests/fixtures/offline_plans.json"
BENCHMARK_DATASET = API_ROOT / "tests/fixtures/advisor_supervisor_benchmark.json"
SCORECARD_SCHEMA_VERSION = 1
OBSERVER_PLUGIN = "offline_consultation_observer"
BENCHMARK_SOURCE = "advisor_supervisor_benchmark"
ADVISOR_RUN_FIELDS = frozenset(
    {
        "advisor",
        "outcome",
        "duration_ms",
        "model",
        "score",
        "engine_version",
        "rule_set_version",
        "validated",
        "selected",
    }
)
RATIONALE_VALUES = frozenset({"highest_score", "tie_break_first_declared", "no_valid_candidate"})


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


def _plan_items(
    items: list[str], rows_by_id: dict[str, dict[str, Any]], stage_code: str
) -> dict[str, Any]:
    """Build a raw proposal from synthetic catalog rows (trusted metadata only)."""
    built = []
    for resource_id in items:
        row = rows_by_id.get(resource_id, {})
        built.append(
            {
                "item_id": f"item-{resource_id}",
                "resource_version_id": resource_id,
                "stage_code": stage_code,
                "duration_minutes": row.get("duration_minutes", 60),
                "prerequisites": list(row.get("prerequisites", [])),
            }
        )
    return {"items": built}


class _BenchmarkProvider(AiProvider):
    """Offline provider stub for the benchmark; never touches the network."""

    def __init__(
        self, spec: dict[str, Any] | None, rows_by_id: dict[str, dict[str, Any]]
    ) -> None:
        spec = spec or {}
        self.model = spec.get("model", "benchmark-stub-model")
        self._kind = spec.get("kind", "plan")
        self._items = list(spec.get("items", []))
        self._rows_by_id = rows_by_id

    async def propose_study_plan(
        self,
        intake: IntakeSlots,
        available_resources: list[dict[str, Any]],
        completed_unit_ids=None,
    ) -> dict[str, Any]:
        if self._kind == "timeout":
            await asyncio.sleep(1.0)
        elif self._kind == "error":
            raise RuntimeError("synthetic provider error")
        return _plan_items(self._items, self._rows_by_id, intake.stage_code)


def _benchmark_observation(case: dict[str, Any]) -> tuple[dict[str, Any], dict[str, bool]]:
    """Run the real orchestrator + Supervisor against declared synthetic advisors."""
    intake = IntakeSlots.model_validate(case["intake"])
    resources = get_resources_for_stage(intake.stage_code)
    if case.get("empty_resources"):
        resources = []
    resources_by_id = {row["resource_id"]: row for row in resources}
    catalog = catalog_from_resources(resources)
    preferred = set(case.get("preferred", []))
    completed = set(case.get("completed", []))
    timeout = float(case.get("timeout_seconds", 2.0))
    original_resources = len(resources)
    original_weak = list(intake.weak_subjects)
    observations: dict[str, Any] = {}
    calls: list[str] = []

    def coverage_of(items: list[dict[str, Any]]) -> float | None:
        if not items:
            return None
        subjects = {
            catalog[item["resource_version_id"]].subject
            for item in items
            if item["resource_version_id"] in catalog
        }
        weak = set(intake.weak_subjects)
        return len(subjects & weak) / len(weak) if weak else None

    def make_callable(spec: dict[str, Any]):
        name = spec["name"]
        kind = spec.get("kind", "plan")
        items = list(spec.get("items", []))
        delay = float(spec.get("delay_ms", 0)) / 1000.0

        async def run(intake_arg: IntakeSlots, resources_arg, completed_arg, preferred_arg):
            calls.append(name)
            if kind == "timeout":
                await asyncio.sleep(1.0)
                return _plan_items(items, resources_by_id, intake_arg.stage_code)
            if delay:
                await asyncio.sleep(delay)
            if kind == "error":
                raise RuntimeError("synthetic advisor error")
            if kind == "mutate_then_plan":
                intake_arg.weak_subjects.clear()
                resources_arg.clear()
                return _plan_items(items, resources_by_id, intake_arg.stage_code)
            if kind == "observe_then_plan":
                observations["resources_seen"] = len(resources_arg)
                observations["weak_seen"] = list(intake_arg.weak_subjects)
                return _plan_items(items, resources_by_id, intake_arg.stage_code)
            if kind == "fallback_ranked":
                focus = set(intake_arg.weak_subjects)
                ranked = sorted(
                    resources_arg,
                    key=lambda item: (
                        item["resource_id"] not in preferred_arg,
                        item.get("subject") not in focus,
                    ),
                )
                return DeterministicRuleFallbackPlanner.generate_fallback_plan(
                    intake_arg, ranked, set(completed_arg)
                )
            if kind == "invalid_missing":
                return {
                    "items": [
                        {
                            "item_id": "item-missing",
                            "resource_version_id": "missing_resource",
                            "duration_minutes": 60,
                        }
                    ]
                }
            if kind == "invalid_duration":
                return {
                    "items": [
                        {
                            "item_id": "item-duration",
                            "resource_version_id": items[0] if items else "missing_resource",
                            "duration_minutes": 601,
                        }
                    ]
                }
            if kind == "invalid_empty":
                return {"items": []}
            return _plan_items(items, resources_by_id, intake_arg.stage_code)

        return run

    if case.get("default_advisors"):
        provider = _BenchmarkProvider(case.get("provider"), resources_by_id)
        orchestrator = PlanningOrchestrator(provider, timeout_seconds=timeout)
        declared_order = ["provider", "priority"]
        specs: list[AdvisorSpec] | None = None
    else:
        specs = [
            AdvisorSpec(spec["name"], make_callable(spec), model=spec.get("model"))
            for spec in case["advisors"]
        ]
        declared_order = [spec.name for spec in specs]
        orchestrator = PlanningOrchestrator(
            _BenchmarkProvider(None, resources_by_id),
            advisors=specs,
            timeout_seconds=timeout,
        )

    result = asyncio.run(
        orchestrator.propose(intake, resources, completed=completed, preferred=preferred)
    )
    decision = result.get("orchestration") if isinstance(result, dict) else None
    present = isinstance(decision, dict)
    runs = decision.get("advisors", []) if present else []
    outcomes = dict(decision.get("outcomes", {})) if present else {}
    score = list(decision.get("score", [])) if present else []
    if present:
        verdict = "plan_selected"
        reason = decision.get("rationale")
        selected = decision.get("selected", "")
    elif isinstance(result, dict) and "source" in result:
        verdict = "short_circuit"
        reason = "empty_proposal"
        selected = ""
    else:
        verdict = "no_valid_candidate"
        reason = "no_valid_candidate"
        selected = ""

    checks: dict[str, bool]
    if present:
        checks = {
            "v1_keys_present": {"selected", "outcomes", "score"} <= set(decision),
            "version_is_2": decision.get("version") == 2,
            "supervisor_version_is_1": decision.get("supervisor_version") == 1,
            "rationale_valid": decision.get("rationale") in RATIONALE_VALUES,
            "advisors_contract_fields": bool(runs)
            and all(ADVISOR_RUN_FIELDS <= set(run) for run in runs),
            "durations_non_negative": all(
                isinstance(run.get("duration_ms"), (int, float)) and run["duration_ms"] >= 0
                for run in runs
            ),
            "selected_matches_source": decision.get("selected") == result.get("source"),
            "outcome_selected_validated": outcomes.get(decision.get("selected"))
            == "validated",
            "advisors_declared_order": [run["advisor"] for run in runs] == declared_order,
        }
    else:
        checks = {
            "orchestration_absent": decision is None,
            "items_empty": not (result.get("items") or []),
        }
        if verdict == "short_circuit":
            checks["short_circuit_no_advisor_calls"] = len(calls) == 0

    actual: dict[str, Any] = {
        "verdict": verdict,
        "reason": reason,
        "selected": selected,
        "outcomes": outcomes,
        "score": score,
        "version": decision.get("version") if present else None,
        "supervisor_version": decision.get("supervisor_version") if present else None,
        "weak_subject_coverage": coverage_of(result.get("items") or []),
        "advisors_reported": [run.get("advisor") for run in runs],
        "advisor_models": {run["advisor"]: run.get("model", "") for run in runs},
        "advisor_scores": {run["advisor"]: run.get("score") for run in runs},
        "advisors_called": len(calls),
        "orchestration_present": present,
        "items_count": len(result.get("items") or []),
    }

    kinds = {spec.get("kind", "plan") for spec in case.get("advisors", [])}
    if "mutate_then_plan" in kinds:
        actual["peer_resources_seen"] = observations.get("resources_seen")
        actual["peer_weak_seen"] = observations.get("weak_seen")
        actual["caller_resources_intact"] = len(resources) == original_resources
        actual["caller_intake_intact"] = list(intake.weak_subjects) == original_weak

    if case.get("baseline"):
        baseline_names = set(case["baseline"])
        baseline_specs = [spec for spec in (specs or []) if spec.name in baseline_names]
        baseline_orchestrator = PlanningOrchestrator(
            _BenchmarkProvider(None, resources_by_id),
            advisors=baseline_specs,
            timeout_seconds=timeout,
        )
        baseline_result = asyncio.run(
            baseline_orchestrator.propose(
                intake, resources, completed=completed, preferred=preferred
            )
        )
        baseline_decision = baseline_result.get("orchestration") or {}
        baseline_score = list(baseline_decision.get("score") or [])
        baseline_coverage = coverage_of(baseline_result.get("items") or [])
        actual["baseline_selected"] = baseline_decision.get("selected")
        actual["baseline_score"] = baseline_score
        actual["baseline_coverage"] = baseline_coverage
        actual["lift_ok"] = tuple(score) >= tuple(baseline_score)
        actual["lift_strict"] = tuple(score) > tuple(baseline_score)

    return actual, checks


def benchmark_observation(case: dict[str, Any]) -> tuple[dict[str, Any], dict[str, bool]]:
    """Public entry point for the offline advisor/Supervisor benchmark."""
    return _benchmark_observation(case)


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


def load_benchmark(dataset_path: Path = BENCHMARK_DATASET) -> list[dict[str, Any]]:
    """Load and validate the advisor/Supervisor benchmark fixture."""
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    if dataset["version"] != 1 or dataset["kind"] != "synthetic_offline_benchmark":
        raise ValueError("Unsupported advisor/Supervisor benchmark dataset")
    cases = dataset["cases"]
    ids = [case["id"] for case in cases]
    if not cases or len(set(ids)) != len(ids):
        raise ValueError("Benchmark case IDs must be unique and nonempty")
    if any(not {"verdict", "reason"} <= case["expected"].keys() for case in cases):
        raise ValueError("Benchmark golden expectations must include verdict and reason")
    return cases


def evaluate(
    dataset_path: Path = DEFAULT_DATASET,
    *,
    with_api: bool = False,
    with_benchmark: bool = False,
    benchmark_dataset: Path = BENCHMARK_DATASET,
) -> dict:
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

    if with_benchmark:
        try:
            benchmark_cases = load_benchmark(benchmark_dataset)
        except Exception as exc:
            suite_checks["advisor_supervisor_benchmark"] = {
                "passed": False,
                "error_type": type(exc).__name__,
            }
        else:
            benchmark_failed = 0
            for case in benchmark_cases:
                try:
                    actual, checks = benchmark_observation(case)
                except Exception as exc:
                    actual, checks = {"reason": type(exc).__name__}, {"execution": False}
                scored = score_case(case, actual, checks)
                scored["source"] = BENCHMARK_SOURCE
                results.append(scored)
                if not scored["passed"]:
                    benchmark_failed += 1
            suite_checks["advisor_supervisor_benchmark"] = {
                "passed": benchmark_failed == 0,
                "total": len(benchmark_cases),
                "failed": benchmark_failed,
            }

    passed = sum(result["passed"] for result in results)
    scope = "planning_and_api" if with_api else "planning_only"
    if with_benchmark:
        scope = "planning_and_api_and_benchmark" if with_api else "planning_and_benchmark"
    return {
        "schema_version": SCORECARD_SCHEMA_VERSION,
        "dataset_version": dataset["version"],
        "scope": scope,
        "synthetic_only": True,
        "passed": passed == len(results) and all(c["passed"] for c in suite_checks.values()),
        "summary": {"total": len(results), "passed": passed, "failed": len(results) - passed},
        "suite_checks": suite_checks,
        "cases": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--benchmark-dataset", type=Path, default=BENCHMARK_DATASET)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--with-api", action="store_true", help="include PG-backed API cases")
    parser.add_argument(
        "--benchmark",
        action="store_true",
        help="include the offline advisor/Supervisor benchmark cases",
    )
    args = parser.parse_args(argv)
    if args.with_api and args.output is None:
        parser.error("--with-api requires --output (pytest also writes to stdout)")
    report = evaluate(
        args.dataset,
        with_api=args.with_api,
        with_benchmark=args.benchmark,
        benchmark_dataset=args.benchmark_dataset,
    )
    rendered = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
