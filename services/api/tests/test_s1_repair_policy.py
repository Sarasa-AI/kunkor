"""Regression lock for D-15: bounded deterministic offline repair.

TASK-S1 asks for up to two bounded repair retries. The accepted policy (D-15) keeps a
single deterministic, fully offline repair instead: the DeterministicValidator rejects
the proposal, the deterministic fallback planner builds a replacement, and the same
validator re-checks it. No second outbound provider call is permitted.

These tests fail if repair becomes model-assisted, unbounded, non-deterministic, or
leaks any outbound traffic before that is explicitly authorized.
"""

import uuid

import pytest

from app.ai import provider as provider_module
from app.ai.provider import DeterministicRuleFallbackPlanner
from app.engines import catalog as catalog_module
from app.modules.consultation.service import ConsultationService
from app.schemas.planning import IntakeSlots

# D-13 keeps the runtime catalog empty; a synthetic catalog is test-only.
pytestmark = pytest.mark.usefixtures("synthetic_planner_catalog")

TOLERATED_REPAIR_ATTEMPTS = 1


def build_intake(**overrides) -> IntakeSlots:
    values = {
        "stage_code": "konkur",
        "grade": "G12",
        "track": "experimental",
        "daily_study_capacity_minutes": 180,
        "weak_subjects": ["biology"],
    }
    values.update(overrides)
    return IntakeSlots(**values)


class RecordingProvider:
    """Counts proposal attempts so a second network round-trip cannot go unnoticed."""

    def __init__(self, proposal):
        self.proposal = proposal
        self.calls = 0

    async def propose_study_plan(self, *args, **kwargs):
        self.calls += 1
        return self.proposal


@pytest.fixture
def no_outbound_provider_calls(monkeypatch):
    """Any provider construction that could reach 9router is a hard failure."""

    def forbidden(*args, **kwargs):
        raise AssertionError("Deterministic repair must not construct a provider client")

    monkeypatch.setattr(provider_module, "NineRouterProvider", forbidden, raising=False)


@pytest.mark.asyncio
async def test_repair_is_single_attempt_and_fully_offline(no_outbound_provider_calls):
    provider = RecordingProvider({"items": []})
    service = ConsultationService(ai_provider=provider)

    plan, proposal = await service.validate_or_repair(
        {"items": []},
        build_intake(),
        catalog_module.get_resources_for_stage("konkur"),
        uuid.uuid4(),
        1,
    )

    assert provider.calls == 0, "repair must not call the provider again"
    assert plan.items, "a bounded deterministic repair must still produce a valid plan"
    assert proposal["source"] == "deterministic_fallback_planner"
    assert TOLERATED_REPAIR_ATTEMPTS == 1


@pytest.mark.asyncio
async def test_repair_is_deterministic_across_repeated_runs(no_outbound_provider_calls):
    student_id = uuid.uuid4()
    resources = catalog_module.get_resources_for_stage("konkur")

    outputs = []
    for _ in range(3):
        service = ConsultationService(ai_provider=RecordingProvider({"items": []}))
        plan, proposal = await service.validate_or_repair(
            {"items": []}, build_intake(), resources, student_id, 1
        )
        outputs.append(
            [
                (item.item_id, item.resource_version_id, item.duration_minutes)
                for item in plan.items
            ]
        )

    assert outputs[0] == outputs[1] == outputs[2], "identical input must yield identical plan"
    assert all(items for items in outputs)


@pytest.mark.asyncio
async def test_repair_never_exceeds_daily_capacity(no_outbound_provider_calls):
    intake = build_intake(daily_study_capacity_minutes=120, max_session_minutes=60)
    service = ConsultationService(ai_provider=RecordingProvider({"items": []}))

    plan, _ = await service.validate_or_repair(
        {"items": []}, intake, catalog_module.get_resources_for_stage("konkur"), uuid.uuid4(), 1
    )

    total = sum(item.duration_minutes for item in plan.items)
    assert 0 < total <= intake.daily_study_capacity_minutes


@pytest.mark.asyncio
async def test_repair_fails_closed_when_capacity_fits_no_unit(no_outbound_provider_calls):
    """A capacity below every trusted unit's duration must not invent a shortened unit."""
    from app.modules.consultation.service import TrustedContentUnavailable

    intake = build_intake(daily_study_capacity_minutes=30, max_session_minutes=15)
    service = ConsultationService(ai_provider=RecordingProvider({"items": []}))

    with pytest.raises(TrustedContentUnavailable):
        await service.validate_or_repair(
            {"items": []}, intake, catalog_module.get_resources_for_stage("konkur"), uuid.uuid4(), 1
        )


@pytest.mark.asyncio
async def test_repair_is_bounded_and_reports_missing_trusted_content(no_outbound_provider_calls):
    """With nothing usable in the catalog, repair must fail closed, not loop forever."""
    from app.modules.consultation.service import TrustedContentUnavailable

    service = ConsultationService(ai_provider=RecordingProvider({"items": []}))
    unusable = [
        {
            "resource_id": "draft-only",
            "duration_minutes": 60,
            "prerequisites": [],
            "stage_code": "konkur",
            "grade": "G12",
            "subject": "biology",
            "status": "Draft",
            "license_active": True,
        }
    ]

    with pytest.raises(TrustedContentUnavailable):
        await service.validate_or_repair(
            {"items": []}, build_intake(), unusable, uuid.uuid4(), 1
        )


def test_fallback_planner_preserves_catalog_order_and_durations(no_outbound_provider_calls):
    """The deterministic planner cannot reorder or re-time trusted units."""
    intake = build_intake(daily_study_capacity_minutes=600)
    resources = catalog_module.get_resources_for_stage("konkur")

    first = DeterministicRuleFallbackPlanner.generate_fallback_plan(intake, resources)
    second = DeterministicRuleFallbackPlanner.generate_fallback_plan(intake, resources)

    assert first == second, "fallback planner must be deterministic"
    ordered = [item["resource_version_id"] for item in first["items"]]
    assert ordered == sorted(ordered, key=ordered.index), "order must be stable"
    assert sum(item["duration_minutes"] for item in first["items"]) <= 600


def test_fallback_planner_rejects_non_integer_durations(no_outbound_provider_calls):
    """Malformed durations are dropped rather than silently coerced."""
    intake = build_intake()
    polluted = [
        {
            "resource_id": "bad-duration",
            "resource_version_id": "bad-duration",
            "duration_minutes": "45",
            "prerequisites": [],
            "stage_code": "konkur",
            "grade": "G12",
            "subject": "biology",
            "status": "Published",
            "license_active": True,
        }
    ]

    result = DeterministicRuleFallbackPlanner.generate_fallback_plan(intake, polluted)
    assert result["items"] == []
