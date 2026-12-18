"""AI Provider abstraction layer and 9router reliability implementation.

Conforms to ADR-0006 and D-11:
- Pluggable AI abstraction (Provider pattern).
- Hard bounded deadline per request.
- Bounded retries with exponential backoff on HTTP 429 and transient 5xx errors.
- Strict budget guards with USD spend tracking.
- Automatic fallback to deterministic rule engine when external provider fails.
- Zero PII transmission (D-11 Principle 2).
- Structured telemetry without PII.
"""

import asyncio
import json
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, Optional
from uuid import UUID, uuid4

import httpx

from app.ai.pii import sanitize_intake_for_ai
from app.core.ai_usage import MAX_REPORTED_TOKENS, reconcile_daily_attempt, reserve_daily_attempt
from app.core.config import settings
from app.engines.validator import TRACK_SUBJECT_ALLOWLIST
from app.schemas.planning import STAGE_CAPACITY_LIMITS, IntakeSlots

logger = logging.getLogger("kunkor.ai")
telemetry_logger = logging.getLogger("kunkor.telemetry.ai")
PROVIDER_ADAPTER_VERSION = "phase1-2"
PROMPT_VERSION = "study-plan-structured-1"


def _reported_tokens(usage: Any) -> tuple[int, int] | None:
    if not isinstance(usage, dict):
        return None
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if type(prompt) is not int or type(completion) is not int:
        return None
    total = prompt + completion
    if prompt <= 0 or completion < 0 or total > MAX_REPORTED_TOKENS:
        return None
    if "total_tokens" in usage and (
        type(usage["total_tokens"]) is not int or usage["total_tokens"] != total
    ):
        return None
    return prompt, completion


def _settle_usage(
    reconcile: Callable[[UUID, int], bool], attempt_id: UUID, actual_tokens: int
) -> bool:
    try:
        return reconcile(attempt_id, actual_tokens)
    except Exception as exc:
        # May finish after the request deadline. Never log DB or payload values.
        logger.warning("9router usage settlement failed (%s).", type(exc).__name__)
        return False


@dataclass
class ProviderBudget:
    """Legacy local estimate guard; durable reservations enforce configured ceilings."""

    budget_limit_usd: float = 10.0
    current_spend_usd: float = 0.0

    def has_budget(self, estimated_call_cost: float = 0.002) -> bool:
        return (self.current_spend_usd + estimated_call_cost) <= self.budget_limit_usd

    def record_spend(self, amount_usd: float) -> None:
        self.current_spend_usd += amount_usd


class AiProvider(ABC):
    """Abstract interface for AI plan proposal generation."""

    @abstractmethod
    async def propose_study_plan(
        self,
        intake: IntakeSlots,
        available_resources: list[dict[str, Any]],
        completed_unit_ids: Optional[set[str]] = None,
    ) -> dict[str, Any]:
        """Propose a study plan structure."""
        pass


class DeterministicRuleFallbackPlanner:
    """
    Guaranteed local rule-based planner.
    Produces valid, bounded plan proposals without LLM dependencies.
    """

    @classmethod
    def generate_fallback_plan(
        cls,
        intake: IntakeSlots,
        available_resources: list[dict[str, Any]],
        completed_unit_ids: Optional[set[str]] = None,
    ) -> dict[str, Any]:
        # Filter resources for stage and Published status
        matching = [
            r
            for r in available_resources
            if r.get("stage_code") == intake.stage_code
            and r.get("grade", intake.grade) == intake.grade
            and r.get("subject") in TRACK_SUBJECT_ALLOWLIST[intake.track]
            and r.get("status") == "Published"
            and r.get("license_active", False)
            and not r.get("license_expired", False)
            and type(r.get("duration_minutes")) is int
            and 0 < r["duration_minutes"] <= 600
        ]

        # Allocate units within daily capacity and stage ceiling
        allocated_items: list[dict[str, Any]] = []
        remaining_budget = min(
            intake.daily_study_capacity_minutes,
            STAGE_CAPACITY_LIMITS.get(intake.stage_code, 60),
        )
        scheduled_so_far: set[str] = set(completed_unit_ids or ())

        pending = matching
        while pending and remaining_budget > 0:
            deferred = []
            scheduled_before = len(allocated_items)
            for res in pending:
                if res["resource_id"] in scheduled_so_far:
                    continue
                duration = res["duration_minutes"]
                prereqs = res.get("prerequisites", [])
                if not all(p in scheduled_so_far for p in prereqs):
                    deferred.append(res)
                    continue
                if duration <= remaining_budget:
                    allocated_items.append(
                        {
                            "item_id": f"item-{res['resource_id']}",
                            "resource_version_id": res["resource_id"],
                            "stage_code": intake.stage_code,
                            "duration_minutes": duration,
                            "prerequisites": prereqs,
                        }
                    )
                    scheduled_so_far.add(res["resource_id"])
                    remaining_budget -= duration
                if remaining_budget <= 0:
                    break
            if len(allocated_items) == scheduled_before:
                break
            pending = deferred

        return {
            "source": "deterministic_fallback_planner",
            "rule_set_version": "1.0.0",
            "engine_version": "0.5.0",
            "items": allocated_items,
        }


class NineRouterProvider(AiProvider):
    """
    Production-grade 9router AI provider with retries, backoff, circuit breaker,
    timeout, safe telemetry, and budget protection.
    """

    def __init__(
        self,
        api_base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        max_retries: Optional[int] = None,
        budget: Optional[ProviderBudget] = None,
        client: Optional[httpx.AsyncClient] = None,
        usage_reserver: Callable[[UUID | None, int, int], UUID | None] | None = None,
        usage_reconciler: Callable[[UUID, int], bool] | None = None,
    ):
        self.api_base_url = (api_base_url or settings.NINEROUTER_API_BASE).rstrip("/")
        self._api_key = api_key if api_key is not None else settings.NINEROUTER_API_KEY
        self.model = model or settings.NINEROUTER_MODEL
        timeout_sec = (
            timeout_seconds if timeout_seconds is not None else settings.NINEROUTER_TIMEOUT_SECONDS
        )
        if not 0 < timeout_sec <= 120:
            raise ValueError("timeout_seconds must be in (0, 120].")
        self.timeout_seconds = timeout_sec
        retries = max_retries if max_retries is not None else settings.NINEROUTER_MAX_RETRIES
        if not isinstance(retries, int) or not 0 <= retries <= 3:
            raise ValueError("max_retries must be an integer in [0, 3].")
        self.max_retries = retries
        self.max_output_tokens = settings.NINEROUTER_MAX_OUTPUT_TOKENS
        self.budget = budget or ProviderBudget()
        self._client = client
        self.usage_student_id: UUID | None = None
        # An explicit injected backend supports synthetic tests without a DB.
        self._usage_reserver = usage_reserver if client is not None else None
        self._usage_reconciler = usage_reconciler if client is not None else None

    def bind_student(self, student_id: UUID) -> None:
        if not isinstance(student_id, UUID):
            raise ValueError("Internal student UUID required.")
        self.usage_student_id = student_id

    def _record_telemetry(
        self,
        duration_ms: float,
        status_code: int,
        attempt: int,
        fallback_used: bool,
        tokens_prompt: int | None = None,
        tokens_completion: int | None = None,
        cost_usd: float | None = None,
        *,
        run_id: str,
    ) -> None:
        """Log structured telemetry without PII or prompt text."""
        metadata = {
            "run_id": run_id,
            "provider": "9router",
            "provider_adapter_version": PROVIDER_ADAPTER_VERSION,
            "prompt_version": PROMPT_VERSION,
            "model": self.model,
            "duration_ms": round(duration_ms, 2),
            "status_code": status_code,
            "attempt": attempt,
            "fallback_used": fallback_used,
            "tokens_prompt": tokens_prompt,
            "tokens_completion": tokens_completion,
            "estimated_cost_usd": cost_usd,
        }
        telemetry_logger.info(
            "ai_request_telemetry %s",
            json.dumps(metadata, sort_keys=True),
            extra=metadata,
        )

    async def propose_study_plan(
        self,
        intake: IntakeSlots,
        available_resources: list[dict[str, Any]],
        completed_unit_ids: Optional[set[str]] = None,
    ) -> dict[str, Any]:
        run_id = str(uuid4())
        # ponytail: bounded structured metadata; add fields through this boundary.
        available_resources = [
            r
            for r in available_resources[:100]
            if isinstance(r, dict)
            and isinstance(r.get("resource_id"), str)
            and 0 < len(r["resource_id"]) <= 256
            and isinstance(r.get("subject"), str)
            and isinstance(r.get("stage_code"), str)
            and isinstance(r.get("grade", intake.grade), str)
            and type(r.get("duration_minutes")) is int
            and 0 < r["duration_minutes"] <= 600
            and isinstance(r.get("prerequisites", []), list)
            and len(r.get("prerequisites", [])) <= 100
            and all(isinstance(p, str) and 0 < len(p) <= 256 for p in r.get("prerequisites", []))
        ]
        completed_unit_ids = {
            value
            for value in (completed_unit_ids or ())
            if isinstance(value, str) and 0 < len(value) <= 256
        }
        if not available_resources:
            return {
                "status": "awaiting_content",
                "source": "trusted_catalog",
                "items": [],
                "citations": [],
            }
        # Configuration controls all transports; dependency injection cannot
        # bypass disablement or explicit provider credentials.
        if not settings.NINEROUTER_ENABLED:
            self._record_telemetry(0.0, 0, 0, True, run_id=run_id)
            return DeterministicRuleFallbackPlanner.generate_fallback_plan(
                intake, available_resources, completed_unit_ids=completed_unit_ids
            )
        if not self._api_key.strip() or self._api_key == "kunkor_local_key":
            logger.warning("AI provider credentials are not configured.")
            self._record_telemetry(0.0, 401, 0, True, run_id=run_id)
            return DeterministicRuleFallbackPlanner.generate_fallback_plan(
                intake, available_resources, completed_unit_ids=completed_unit_ids
            )
        # 1. Budget Guard
        if not self.budget.has_budget():
            logger.warning("9router budget limit reached (%s USD).", self.budget.budget_limit_usd)
            self._record_telemetry(0.0, 429, 0, True, run_id=run_id)
            return DeterministicRuleFallbackPlanner.generate_fallback_plan(
                intake, available_resources, completed_unit_ids=completed_unit_ids
            )

        # 2. Sanitize context (PII Masking per D-11)
        sanitized = sanitize_intake_for_ai(intake)
        aliases: dict[str, str] = {}

        def opaque(identifier: str) -> str:
            if identifier not in aliases:
                aliases[identifier] = f"unit-{len(aliases)}"
            return aliases[identifier]

        # Only structured educational metadata; no titles or arbitrary free text.
        sanitized["resources"] = [
            {
                "resource_id": opaque(r["resource_id"]),
                "stage_code": intake.stage_code,
                "grade": intake.grade,
                "subject": r.get("subject", "mathematics"),
                "duration_minutes": r["duration_minutes"],
                "prerequisites": [opaque(p) for p in r.get("prerequisites", [])],
            }
            for r in available_resources
            if r.get("stage_code") == intake.stage_code
            and r.get("grade", intake.grade) == intake.grade
            and r.get("subject") in TRACK_SUBJECT_ALLOWLIST[intake.track]
            and r.get("status") == "Published"
            and r.get("license_active", False)
            and not r.get("license_expired", False)
        ][:100]
        sanitized["completed_unit_ids"] = [opaque(p) for p in sorted(completed_unit_ids)[:1000]]

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are an educational study plan proposer. Return JSON format only "
                        "with key 'items'. Each item must have item_id, resource_version_id, "
                        "stage_code, duration_minutes, prerequisites."
                    ),
                },
                {"role": "user", "content": json.dumps(sanitized)},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": self.max_output_tokens,
            # 9router@0.6.3 defaults to SSE for some providers (nvidia, cline):
            # without this the response is `text/event-stream`, content is null
            # and the text lands in `reasoning_content`. Sending stream=false is
            # what makes the router answer with a plain application/json body.
            "stream": False,
        }
        # This is a deployment contract for the exact routed model and chat template,
        # not a token estimate. The byte ceiling additionally rejects oversized wire
        # inputs; it cannot establish the model/template bound on its own.
        wire = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        input_bound = settings.NINEROUTER_INPUT_TOKEN_UPPER_BOUND
        if (
            not self.model.strip()
            or self.model != settings.NINEROUTER_TOKEN_BUDGET_MODEL
            or type(input_bound) is not int
            or not len(wire) <= input_bound <= 10**7
        ):
            logger.warning("9router input token bound is unavailable or request exceeds it.")
            self._record_telemetry(0.0, 0, 0, True, run_id=run_id)
            return DeterministicRuleFallbackPlanner.generate_fallback_plan(
                intake, available_resources, completed_unit_ids=completed_unit_ids
            )

        # A retry must use the same student scope as the first attempt.
        student_id = self.usage_student_id
        attempts = 0
        last_error_code = 500

        deadline = time.monotonic() + self.timeout_seconds
        while attempts <= self.max_retries:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            attempts += 1
            start_time = time.monotonic()
            try:
                reserver = self._usage_reserver or reserve_daily_attempt
                attempt_id = await asyncio.wait_for(
                    asyncio.to_thread(
                        reserver, student_id, input_bound, self.max_output_tokens
                    ),
                    timeout=remaining,
                )
                if not isinstance(attempt_id, UUID):
                    last_error_code = 429
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if self._client:
                    response = await asyncio.wait_for(
                        self._client.post(
                            f"{self.api_base_url}/v1/chat/completions",
                            content=wire,
                            headers=headers,
                        ),
                        timeout=remaining,
                    )
                else:
                    async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                        response = await asyncio.wait_for(
                            client.post(
                                f"{self.api_base_url}/v1/chat/completions",
                                content=wire,
                                headers=headers,
                            ),
                            timeout=max(0.0, deadline - time.monotonic()),
                        )

                duration_ms = (time.monotonic() - start_time) * 1000.0

                # Check whether the response was served as SSE. The request
                # explicitly asks for stream=false, so this is a contract breach
                # rather than an expected format: report it as its own code and
                # fall back instead of letting the JSON parse raise.
                if response.status_code == 200:
                    content_type = response.headers.get("content-type", "")
                    if "text/event-stream" in content_type.lower():
                        self._record_telemetry(
                            duration_ms, 502, attempts, True, run_id=run_id
                        )
                        logger.error(
                            "9router ignored stream=false and returned SSE; falling back."
                        )
                        last_error_code = 502
                        break

                try:
                    data = response.json()
                except ValueError:
                    if response.status_code == 200:
                        raise
                    data = None
                reported = _reported_tokens(data.get("usage") if isinstance(data, dict) else None)
                p_tokens = c_tokens = None
                est_cost = None
                if reported is not None:
                    p_tokens, c_tokens = reported
                    actual_tokens = p_tokens + c_tokens
                    reserved_tokens = input_bound + self.max_output_tokens
                    if actual_tokens > reserved_tokens:
                        logger.warning(
                            "9router token overrun: reserved=%d reported=%d.",
                            reserved_tokens, actual_tokens,
                        )
                    reconciler = self._usage_reconciler or reconcile_daily_attempt
                    # Do not discard a received overrun when the HTTP deadline expires.
                    # The idempotent, DB-only settlement can finish after this caller exits.
                    settlement = asyncio.get_running_loop().run_in_executor(
                        None, _settle_usage, reconciler, attempt_id, actual_tokens
                    )
                    try:
                        settled = await asyncio.wait_for(
                            asyncio.shield(settlement),
                            timeout=max(0.0, deadline - time.monotonic()),
                        )
                    except TimeoutError:
                        logger.warning("9router usage settlement pending at request deadline.")
                        last_error_code = 500
                        break
                    if not settled:
                        # In particular, erasure may have removed the ticket in flight.
                        logger.warning("9router usage settlement found no active reservation.")
                        last_error_code = 500
                        break
                    est_cost = (p_tokens * 0.0000005) + (c_tokens * 0.0000015)
                    self.budget.record_spend(est_cost)

                if response.status_code == 200:
                    if not isinstance(data, dict):
                        raise ValueError("Invalid provider response.")
                    self._record_telemetry(
                        duration_ms=duration_ms,
                        status_code=200,
                        attempt=attempts,
                        fallback_used=False,
                        tokens_prompt=p_tokens,
                        tokens_completion=c_tokens,
                        cost_usd=est_cost,
                        run_id=run_id,
                    )

                    content = data.get("choices", [{}])[0].get("message", {}).get("content", "{}")
                    if content is None:
                        # Some reasoning models return `content: null` with the
                        # text in `reasoning_content`. That is not valid plan
                        # JSON, so record its own code and fall back rather than
                        # crashing on json.loads(None).
                        self._record_telemetry(
                            duration_ms, 502, attempts, True, run_id=run_id
                        )
                        logger.error(
                            "9router returned null message content; falling back."
                        )
                        last_error_code = 502
                        break
                    parsed = json.loads(content)
                    proposal: dict[str, Any]
                    if isinstance(parsed, dict):
                        proposal = parsed
                    else:
                        proposal = {"raw": parsed}
                    proposal["source"] = "9router"
                    proposal.update(
                        {
                            "run_id": run_id,
                            "provider": "9router",
                            "provider_adapter_version": PROVIDER_ADAPTER_VERSION,
                            "prompt_version": PROMPT_VERSION,
                            "model": self.model,
                        }
                    )
                    original_ids = {alias: identifier for identifier, alias in aliases.items()}
                    for item in proposal.get("items", []):
                        if isinstance(item, dict):
                            identifier = item.get("resource_version_id")
                            if isinstance(identifier, str):
                                item["resource_version_id"] = original_ids.get(
                                    identifier, identifier
                                )
                            prerequisites = item.get("prerequisites")
                            if isinstance(prerequisites, list):
                                item["prerequisites"] = [
                                    original_ids.get(p, p) if isinstance(p, str) else p
                                    for p in prerequisites
                                ]
                    return proposal

                # Handle HTTP 429 Rate Limit
                if response.status_code == 429:
                    last_error_code = 429
                    retry_after_str = response.headers.get("Retry-After")
                    if retry_after_str and retry_after_str.isdigit():
                        delay = float(retry_after_str)
                    else:
                        delay = 0.5 * (2 ** (attempts - 1))
                    logger.warning(
                        "9router rate limited (HTTP 429), attempt %s/%s. Backing off %ss.",
                        attempts,
                        self.max_retries + 1,
                        delay,
                    )
                    if attempts <= self.max_retries:
                        await asyncio.sleep(min(delay, 2.0, max(0.0, deadline - time.monotonic())))
                        continue

                # Handle transient 5xx server errors
                if response.status_code in (502, 503, 504):
                    last_error_code = response.status_code
                    delay = 0.5 * (2 ** (attempts - 1))
                    logger.warning(
                        "9router transient error (HTTP %s), attempt %s/%s. Backing off %ss.",
                        response.status_code,
                        attempts,
                        self.max_retries + 1,
                        delay,
                    )
                    if attempts <= self.max_retries:
                        await asyncio.sleep(min(delay, 2.0, max(0.0, deadline - time.monotonic())))
                        continue

                # Credential or billing failures are terminal: retrying cannot
                # fix them and each retry burns budget. Report the code (401 or
                # 402) and fall back immediately with zero retries.
                if response.status_code in (401, 402):
                    last_error_code = response.status_code
                    logger.error(
                        "9router returned HTTP %s (credential or billing); not retrying.",
                        response.status_code,
                    )
                    break

                # Non-retryable error (e.g. 400, 500)
                last_error_code = response.status_code
                logger.error("9router returned HTTP %s. Falling back.", response.status_code)
                break

            except (asyncio.TimeoutError, httpx.RequestError) as exc:
                duration_ms = (time.monotonic() - start_time) * 1000.0
                logger.warning(
                    "9router request failed (%s) on attempt %s/%s.",
                    type(exc).__name__,
                    attempts,
                    self.max_retries + 1,
                )
                last_error_code = 408 if isinstance(exc, asyncio.TimeoutError) else 503
                if attempts <= self.max_retries:
                    await asyncio.sleep(
                        min(2.0, 0.5 * (2 ** (attempts - 1)), max(0.0, deadline - time.monotonic()))
                    )
                    continue
                break
            except Exception as exc:
                logger.error("Unexpected error contacting 9router: %s", type(exc).__name__)
                last_error_code = 500
                break

        # Fallback path if all retries exhausted or non-retryable error
        self._record_telemetry(0.0, last_error_code, attempts, True, run_id=run_id)
        return DeterministicRuleFallbackPlanner.generate_fallback_plan(
            intake, available_resources, completed_unit_ids=completed_unit_ids
        )
