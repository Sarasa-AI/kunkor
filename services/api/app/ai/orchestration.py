"""Run bounded planning advisors in parallel and let the Supervisor select.

TASK-S5-01a (D-18, ADR-0009 §2.1/§2.2/§2.7):
- ``PlanningOrchestrator`` accepts an extensible list of ``AdvisorSpec`` callables
  and runs them concurrently via ``asyncio.gather``; each advisor is bounded by
  ``asyncio.wait_for`` and isolated from every other advisor's timeout or error.
- ``Supervisor`` validates each raw proposal with the deterministic validator and
  selects one candidate, producing a traceable ``SupervisorDecision`` serialized
  as ``orchestration`` version 2. The v1 keys (``selected``, ``outcomes``,
  ``score``) are retained unchanged for backward compatibility.
- The decision travels only inside the existing encrypted ``study_plans.raw_proposal``
  payload; no schema, router, or endpoint changes are involved.
"""

import asyncio
import time
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal

from app.ai.provider import AiProvider, DeterministicRuleFallbackPlanner
from app.core.config import settings
from app.engines.catalog import catalog_from_resources
from app.engines.validator import (
    DeterministicValidationError,
    DeterministicValidator,
    ResourceMeta,
)
from app.schemas.planning import IntakeSlots, StudyPlan

Strategy = Literal["provider", "priority"]

# An advisor receives (intake, resources, completed, preferred) copies and
# returns a raw proposal (a dict shaped like {"items": [...]}) or raises.
AdvisorCallable = Callable[
    [IntakeSlots, list[dict[str, Any]], set[str], set[str]],
    Awaitable[Any],
]


@dataclass(frozen=True)
class AdvisorSpec:
    """One named planning strategy the orchestrator can run concurrently."""

    name: str
    propose: AdvisorCallable
    model: str | None = None


@dataclass(frozen=True)
class PlanningCandidate:
    strategy: str
    plan: StudyPlan
    score: tuple[int, int, int]
    duration_ms: float = 0.0
    model: str | None = None


@dataclass(frozen=True)
class SupervisorDecision:
    """Traceable result of one Supervisor pass, serialized as orchestration v2."""

    selected: str
    outcomes: dict[str, str]
    score: list[int]
    advisors: list[dict[str, Any]]
    rationale: str
    version: int = 2
    supervisor_version: int = 1

    def to_payload(self) -> dict[str, Any]:
        return {
            "version": self.version,
            # v1 keys retained unchanged for backward compatibility.
            "selected": self.selected,
            "outcomes": self.outcomes,
            "score": self.score,
            # v2 structured decision fields.
            "supervisor_version": self.supervisor_version,
            "rationale": self.rationale,
            "advisors": self.advisors,
        }


class Supervisor:
    """Validate advisor proposals and select one candidate deterministically.

    Selection rule (unchanged from Stage 4): among validated candidates, the
    highest score tuple wins, where the tuple is
    ``(preferred-unit overlap, weak-subject coverage, total scheduled minutes)``.
    An exact score tie keeps the first declared advisor (``max`` stability in
    declaration order). The Supervisor never bypasses the deterministic
    validator: an invalid proposal is recorded as ``rejected`` and skipped.
    """

    version = 1

    def decide(
        self,
        *,
        intake: IntakeSlots,
        catalog: dict[str, ResourceMeta],
        order: list[str],
        proposals: dict[str, Any],
        outcomes: dict[str, str],
        durations_ms: dict[str, float],
        models: dict[str, str | None],
        completed: set[str] | None,
        preferred: set[str],
    ) -> tuple[PlanningCandidate | None, SupervisorDecision]:
        focus = set(intake.weak_subjects)
        candidates: list[PlanningCandidate] = []
        for name in order:
            if name not in proposals:
                continue
            proposal = proposals[name]
            try:
                plan = DeterministicValidator.validate_and_parse_proposal(
                    {"items": proposal.get("items")} if isinstance(proposal, dict) else None,
                    intake,
                    catalog,
                    completed_unit_ids=completed,
                )
            except (ValueError, DeterministicValidationError):
                outcomes[name] = "rejected"
                continue
            outcomes[name] = "validated"
            ids = {item.resource_version_id for item in plan.items}
            weak_subjects = {catalog[resource_id].subject for resource_id in ids} & focus
            score = (
                len(ids & preferred),
                len(weak_subjects),
                sum(item.duration_minutes for item in plan.items),
            )
            candidates.append(
                PlanningCandidate(
                    strategy=name,
                    plan=plan,
                    score=score,
                    duration_ms=durations_ms.get(name, 0.0),
                    model=models.get(name),
                )
            )

        selected: PlanningCandidate | None = None
        rationale = "no_valid_candidate"
        if candidates:
            best_score = max(candidate.score for candidate in candidates)
            tied = [candidate for candidate in candidates if candidate.score == best_score]
            # `max` keeps the first declared advisor when scores are identical.
            selected = max(candidates, key=lambda candidate: candidate.score)
            rationale = "tie_break_first_declared" if len(tied) > 1 else "highest_score"

        advisor_runs: list[dict[str, Any]] = []
        for name in order:
            candidate = next((c for c in candidates if c.strategy == name), None)
            advisor_runs.append(
                {
                    "advisor": name,
                    "outcome": outcomes.get(name, "pending"),
                    "duration_ms": round(durations_ms.get(name, 0.0), 2),
                    "model": models.get(name) or "",
                    "score": list(candidate.score) if candidate is not None else None,
                    "engine_version": candidate.plan.engine_version if candidate else "",
                    "rule_set_version": candidate.plan.rule_set_version if candidate else "",
                    "validated": candidate is not None,
                    "selected": (
                        candidate is not None
                        and selected is not None
                        and candidate.strategy == selected.strategy
                    ),
                }
            )

        ordered_outcomes = {name: outcomes[name] for name in order if name in outcomes}
        decision = SupervisorDecision(
            selected=selected.strategy if selected is not None else "",
            outcomes=ordered_outcomes,
            score=list(selected.score) if selected is not None else [],
            advisors=advisor_runs,
            rationale=rationale,
        )
        return selected, decision


class PlanningOrchestrator:
    """Fan out planning advisors concurrently and decide through the Supervisor."""

    def __init__(
        self,
        provider: AiProvider,
        advisors: list[AdvisorSpec] | None = None,
        timeout_seconds: float | None = None,
        supervisor: Supervisor | None = None,
    ) -> None:
        self.provider = provider
        self.advisors = list(advisors) if advisors is not None else None
        self.timeout_seconds = timeout_seconds
        self.supervisor = supervisor or Supervisor()

    async def propose(
        self,
        intake: IntakeSlots,
        resources: list[dict[str, Any]],
        completed: set[str] | None = None,
        preferred: set[str] | None = None,
    ) -> dict[str, Any]:
        preferred = preferred or set()
        focus = set(intake.weak_subjects)
        catalog = catalog_from_resources(resources)
        ranked = sorted(
            resources,
            key=lambda item: (
                item["resource_id"] not in preferred,
                item.get("subject") not in focus,
            ),
        )
        local = DeterministicRuleFallbackPlanner.generate_fallback_plan(intake, ranked, completed)
        if not local["items"]:
            # No schedulable resource: skip every advisor, including the provider.
            return local

        specs = self.advisors if self.advisors is not None else self._default_advisors(local)
        results = await asyncio.gather(
            *(
                self._run_advisor(spec, intake, resources, completed or set(), preferred)
                for spec in specs
            )
        )

        order: list[str] = []
        proposals: dict[str, Any] = {}
        outcomes: dict[str, str] = {}
        durations: dict[str, float] = {}
        models: dict[str, str | None] = {}
        for spec, proposal, failure, duration_ms in results:
            order.append(spec.name)
            durations[spec.name] = duration_ms
            models[spec.name] = spec.model
            if failure is not None:
                outcomes[spec.name] = failure
            else:
                proposals[spec.name] = proposal

        selected, decision = self.supervisor.decide(
            intake=intake,
            catalog=catalog,
            order=order,
            proposals=proposals,
            outcomes=outcomes,
            durations_ms=durations,
            models=models,
            completed=completed,
            preferred=preferred,
        )
        if selected is None:
            return {"items": []}
        return {
            "source": selected.strategy,
            "engine_version": selected.plan.engine_version,
            "rule_set_version": selected.plan.rule_set_version,
            "items": [item.model_dump() for item in selected.plan.items],
            "orchestration": decision.to_payload(),
        }

    def _default_advisors(self, local: dict[str, Any]) -> list[AdvisorSpec]:
        provider = self.provider

        async def provider_advisor(
            intake: IntakeSlots,
            resources: list[dict[str, Any]],
            completed: set[str],
            preferred: set[str],
        ) -> Any:
            return await provider.propose_study_plan(intake, resources, completed)

        async def priority_advisor(
            intake: IntakeSlots,
            resources: list[dict[str, Any]],
            completed: set[str],
            preferred: set[str],
        ) -> Any:
            return deepcopy(local)

        model = getattr(provider, "model", None)
        return [
            AdvisorSpec(
                "provider",
                provider_advisor,
                model=model if isinstance(model, str) else None,
            ),
            AdvisorSpec("priority", priority_advisor, model=None),
        ]

    async def _run_advisor(
        self,
        spec: AdvisorSpec,
        intake: IntakeSlots,
        resources: list[dict[str, Any]],
        completed: set[str],
        preferred: set[str],
    ) -> tuple[AdvisorSpec, Any, str | None, float]:
        timeout = (
            self.timeout_seconds
            if self.timeout_seconds is not None
            else settings.NINEROUTER_TIMEOUT_SECONDS
        )
        started = time.monotonic()
        try:
            proposal = await asyncio.wait_for(
                spec.propose(
                    intake.model_copy(deep=True),
                    deepcopy(resources),
                    set(completed),
                    set(preferred),
                ),
                timeout=timeout,
            )
        except TimeoutError:
            return spec, None, "timeout", (time.monotonic() - started) * 1000.0
        except Exception:
            return spec, None, "error", (time.monotonic() - started) * 1000.0
        return spec, proposal, None, (time.monotonic() - started) * 1000.0
