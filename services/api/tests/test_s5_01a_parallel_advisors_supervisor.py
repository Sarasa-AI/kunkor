"""TASK-S5-01a offline tests: parallel advisors and the Supervisor decision.

All cases are pure/offline: no network, no 9router, no Telegram, synthetic
resources only. NINEROUTER_ENABLED stays false; the StubProvider is injected.
"""

import asyncio
import time

import pytest

from app.ai.orchestration import (
    AdvisorSpec,
    PlanningOrchestrator,
    SupervisorDecision,
)
from app.ai.provider import AiProvider
from app.core.config import settings
from app.schemas.planning import IntakeSlots


def _intake(**overrides):
    payload = {
        "stage_code": "konkur",
        "grade": "G12",
        "track": "experimental",
        "daily_study_capacity_minutes": 60,
        "weak_subjects": ["physics", "biology"],
    }
    payload.update(overrides)
    return IntakeSlots(**payload)


def _resources():
    return [
        {
            "resource_id": subject,
            "subject": subject,
            "duration_minutes": 30,
            "stage_code": "konkur",
            "grade": "G12",
            "status": "Published",
            "license_active": True,
        }
        for subject in ("physics", "biology", "chemistry")
    ]


def _plan(subject, minutes=30):
    return {
        "items": [
            {
                "item_id": f"item-{subject}",
                "resource_version_id": subject,
                "stage_code": "konkur",
                "duration_minutes": minutes,
            }
        ]
    }


class _StubProvider(AiProvider):
    def __init__(self, delay=0.0, result=None, error=None, model="stub-model"):
        self.delay = delay
        self.result = result
        self.error = error
        self.model = model
        self.calls = 0

    async def propose_study_plan(self, intake, resources, completed_unit_ids=None):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.result


def _two_advisors(**provider_kwargs):
    """Orchestrator with two custom advisors plus the default provider stub."""

    def make(delay=0.0, result=None, error=None, model="advisor-model"):
        async def advisor(intake, resources, completed, preferred):
            if delay:
                await asyncio.sleep(delay)
            if error is not None:
                raise error
            return result

        return AdvisorSpec("advisor", advisor, model=model)

    return make(**provider_kwargs)


@pytest.mark.asyncio
async def test_parallel_fan_out_runs_concurrently_not_sequentially():
    """Three 120 ms advisors must finish in ~one delay, not 360 ms."""
    delay = 0.12
    calls: list[str] = []

    def advisor(name):
        async def run(intake, resources, completed, preferred):
            calls.append(name)
            await asyncio.sleep(delay)
            return _plan("physics")

        return AdvisorSpec(name, run)

    orchestrator = PlanningOrchestrator(
        _StubProvider(result=_plan("physics")),
        advisors=[advisor("a1"), advisor("a2"), advisor("a3")],
    )
    started = time.monotonic()
    result = await orchestrator.propose(_intake(), _resources())
    elapsed = time.monotonic() - started

    assert sorted(calls) == ["a1", "a2", "a3"]
    assert elapsed < delay * 2.5, f"advisors ran sequentially: {elapsed:.3f}s"
    assert elapsed >= delay * 0.9
    assert result["orchestration"]["version"] == 2
    assert result["orchestration"]["selected"] == "a1"
    assert result["orchestration"]["outcomes"] == {
        "a1": "validated",
        "a2": "validated",
        "a3": "validated",
    }
    runs = {run["advisor"]: run for run in result["orchestration"]["advisors"]}
    assert set(runs) == {"a1", "a2", "a3"}
    for run in runs.values():
        assert run["outcome"] == "validated"
        assert run["validated"] is True
        assert run["duration_ms"] >= delay * 1000 * 0.5
        assert run["model"] == ""
        assert run["selected"] is (run["advisor"] == "a1")


@pytest.mark.asyncio
async def test_per_advisor_timeout_isolated_from_other_advisors():
    async def slow(intake, resources, completed, preferred):
        await asyncio.sleep(0.5)
        return _plan("physics")

    orchestrator = PlanningOrchestrator(
        _StubProvider(),
        advisors=[
            AdvisorSpec("slow", slow),
            AdvisorSpec("fast", _two_advisors(result=_plan("biology")).propose),
        ],
        timeout_seconds=0.05,
    )
    result = await orchestrator.propose(_intake(), _resources())

    assert result["orchestration"]["outcomes"]["slow"] == "timeout"
    assert result["orchestration"]["outcomes"]["fast"] == "validated"
    assert result["orchestration"]["selected"] == "fast"
    assert result["items"][0]["resource_version_id"] == "biology"


@pytest.mark.asyncio
async def test_per_advisor_exception_isolated_from_other_advisors():
    async def boom(intake, resources, completed, preferred):
        raise RuntimeError("advisor exploded")

    orchestrator = PlanningOrchestrator(
        _StubProvider(),
        advisors=[
            AdvisorSpec("boom", boom),
            AdvisorSpec("good", _two_advisors(result=_plan("physics")).propose),
        ],
    )
    result = await orchestrator.propose(_intake(), _resources())

    assert result["orchestration"]["outcomes"]["boom"] == "error"
    assert result["orchestration"]["outcomes"]["good"] == "validated"
    assert result["orchestration"]["selected"] == "good"


@pytest.mark.asyncio
async def test_provider_timeout_still_falls_back_to_priority():
    """Existing Stage 4 contract: provider timeout -> priority wins unchanged."""
    provider = _StubProvider(delay=1.0, result=_plan("physics"))
    orchestrator = PlanningOrchestrator(provider, timeout_seconds=0.01)
    result = await orchestrator.propose(_intake(), _resources())

    assert provider.calls == 1
    assert result["orchestration"]["selected"] == "priority"
    assert result["orchestration"]["outcomes"]["provider"] == "timeout"
    assert result["orchestration"]["outcomes"]["priority"] == "validated"
    assert result["orchestration"]["version"] == 2
    assert result["orchestration"]["rationale"] in {
        "highest_score",
        "tie_break_first_declared",
    }


@pytest.mark.asyncio
async def test_deterministic_tie_break_keeps_first_declared_advisor():
    """Two identical proposals: the first advisor declared wins, always."""

    def advisor(name, subject):
        async def run(intake, resources, completed, preferred):
            return _plan(subject)

        return AdvisorSpec(name, run)

    orchestrator = PlanningOrchestrator(
        _StubProvider(),
        advisors=[advisor("first", "physics"), advisor("second", "physics")],
    )
    first = await orchestrator.propose(_intake(), _resources())
    second = await orchestrator.propose(_intake(), _resources())

    assert first["orchestration"]["selected"] == "first"
    assert second["orchestration"]["selected"] == "first"
    assert first["orchestration"]["rationale"] == "tie_break_first_declared"
    assert first["orchestration"]["score"] == second["orchestration"]["score"] == [0, 1, 30]
    runs = {run["advisor"]: run for run in first["orchestration"]["advisors"]}
    assert runs["first"]["selected"] is True
    assert runs["second"]["selected"] is False


@pytest.mark.asyncio
async def test_supervisor_prefers_higher_score_and_records_rationale():
    async def weak(intake, resources, completed, preferred):
        # chemistry is neither preferred nor a weak subject
        return _plan("chemistry")

    async def strong(intake, resources, completed, preferred):
        # preferred unit + weak subject coverage, longer duration
        return {
            "items": [
                {
                    "item_id": "item-physics",
                    "resource_version_id": "physics",
                    "stage_code": "konkur",
                    "duration_minutes": 30,
                }
            ]
        }

    orchestrator = PlanningOrchestrator(
        _StubProvider(),
        advisors=[AdvisorSpec("weak", weak), AdvisorSpec("strong", strong)],
    )
    result = await orchestrator.propose(_intake(), _resources(), preferred={"physics"})

    decision = result["orchestration"]
    assert decision["selected"] == "strong"
    assert decision["rationale"] == "highest_score"
    runs = {run["advisor"]: run for run in decision["advisors"]}
    assert runs["strong"]["score"] == [1, 1, 30]
    assert runs["weak"]["score"] == [0, 0, 30]
    assert runs["strong"]["selected"] is True and runs["weak"]["selected"] is False


@pytest.mark.asyncio
async def test_supervisor_decision_v2_keeps_v1_keys_and_stamps_metadata():
    provider = _StubProvider(result=_plan("physics"), model="combo-model")
    orchestrator = PlanningOrchestrator(provider)
    result = await orchestrator.propose(_intake(), _resources())

    decision = result["orchestration"]
    # v1 compatibility keys
    assert decision["version"] == 2
    assert set(("selected", "outcomes", "score")) <= set(decision)
    assert decision["selected"] == result["source"] == "priority"
    # priority schedules both weak subjects in 60 min; provider offered only physics
    assert decision["score"] == [0, 2, 60]
    # v2 structured fields
    assert decision["supervisor_version"] == 1
    assert decision["rationale"] == "highest_score"
    runs = {run["advisor"]: run for run in decision["advisors"]}
    assert runs["provider"]["model"] == "combo-model"
    assert runs["provider"]["score"] == [0, 1, 30]
    assert runs["priority"]["score"] == [0, 2, 60]
    assert runs["provider"]["advisor"] == "provider"
    assert set(runs["provider"]) >= {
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
    assert runs["priority"]["model"] == ""
    assert isinstance(decision["advisors"][0]["duration_ms"], float)


@pytest.mark.asyncio
async def test_supervisor_decision_dataclass_serializes_to_payload():
    decision = SupervisorDecision(
        selected="x",
        outcomes={"x": "validated"},
        score=[0, 1, 30],
        advisors=[{"advisor": "x"}],
        rationale="highest_score",
    )
    payload = decision.to_payload()
    assert payload == {
        "version": 2,
        "selected": "x",
        "outcomes": {"x": "validated"},
        "score": [0, 1, 30],
        "supervisor_version": 1,
        "rationale": "highest_score",
        "advisors": [{"advisor": "x"}],
    }


@pytest.mark.asyncio
async def test_no_schedulable_resource_short_circuits_before_any_advisor():
    calls = []

    async def advisor(intake, resources, completed, preferred):
        calls.append(True)
        return _plan("physics")

    provider = _StubProvider(result=_plan("physics"))
    orchestrator = PlanningOrchestrator(
        provider, advisors=[AdvisorSpec("advisor", advisor)]
    )
    result = await orchestrator.propose(_intake(), [])

    assert result["items"] == []
    assert provider.calls == 0
    assert calls == []
    assert "orchestration" not in result


@pytest.mark.asyncio
async def test_all_advisor_failures_yield_empty_proposal_without_decision():
    async def boom(intake, resources, completed, preferred):
        raise RuntimeError("boom")

    orchestrator = PlanningOrchestrator(
        _StubProvider(), advisors=[AdvisorSpec("boom", boom)]
    )
    result = await orchestrator.propose(_intake(), _resources())

    assert result == {"items": []}


@pytest.mark.asyncio
async def test_advisor_receives_isolated_copies_of_inputs():
    """An advisor mutating its arguments must not corrupt the caller or peers."""
    observed = {}
    intake = _intake()
    resources = _resources()

    async def mutating(intake_arg, resources_arg, completed, preferred):
        intake_arg.weak_subjects.clear()
        resources_arg.clear()
        return _plan("physics")

    async def observer(intake_arg, resources_arg, completed, preferred):
        observed["weak"] = list(intake_arg.weak_subjects)
        observed["resources"] = len(resources_arg)
        return _plan("physics")

    orchestrator = PlanningOrchestrator(
        _StubProvider(),
        advisors=[AdvisorSpec("mutating", mutating), AdvisorSpec("observer", observer)],
    )
    await orchestrator.propose(intake, resources)

    assert len(resources) == 3
    assert intake.weak_subjects == ["physics", "biology"]
    # Each advisor gets its own deep copy; the observer still sees the full list.
    assert observed == {"weak": ["physics", "biology"], "resources": 3}


def test_supervisor_defaults_do_not_touch_network_configuration():
    """NINEROUTER must stay off by default in the offline test environment."""
    assert settings.NINEROUTER_ENABLED is False
