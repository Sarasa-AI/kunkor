"""Live-compatibility hardening for 9router (TASK-S4-05).

Covers the five behaviours added after the 2026-12-17 diagnostic on 9router
0.6.3: the request must ask for a non-streaming body, credential/billing errors
must not retry, an unexpected SSE body must fall back with its own code, a null
message content must fall back rather than raise, and the output-token cap is
configurable. Also checks `_reported_tokens` against the real measured usage
object.
"""

import json
from uuid import uuid4

import httpx
import pytest

from app.ai.provider import NineRouterProvider, _reported_tokens
from app.core.config import settings
from app.schemas.planning import IntakeSlots

_MEASURED_USAGE = {
    "prompt_tokens": 2044,
    "completion_tokens": 335,
    "total_tokens": 2379,
    "prompt_tokens_details": {"cached_tokens": 0},
    "completion_tokens_details": {"reasoning_tokens": 298},
}


@pytest.fixture(autouse=True)
def synthetic_enabled_provider(monkeypatch):
    monkeypatch.setattr(settings, "NINEROUTER_ENABLED", True)
    monkeypatch.setattr(settings, "NINEROUTER_API_KEY", "synthetic-provider-key")
    monkeypatch.setattr(settings, "NINEROUTER_TOKEN_BUDGET_MODEL", settings.NINEROUTER_MODEL)
    monkeypatch.setattr(settings, "NINEROUTER_INPUT_TOKEN_UPPER_BOUND", 4096)


@pytest.fixture
def sample_intake():
    return IntakeSlots(
        stage_code="konkur",
        grade="G12",
        track="experimental",
        daily_study_capacity_minutes=180,
        weak_subjects=["mathematics"],
    )


@pytest.fixture
def sample_catalog():
    return [
        {
            "resource_id": "res_math_1",
            "subject": "mathematics",
            "stage_code": "konkur",
            "status": "Published",
            "license_active": True,
            "duration_minutes": 60,
        }
    ]


def _provider(client, **kwargs):
    return NineRouterProvider(
        client=client,
        usage_reserver=lambda *_: uuid4(),
        max_retries=kwargs.pop("max_retries", 0),
        timeout_seconds=kwargs.pop("timeout_seconds", 5.0),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_request_asks_for_a_non_streaming_body(sample_intake, sample_catalog):
    captured = {}

    async def handler(request):
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps({"items": []})}}],
                "usage": _MEASURED_USAGE,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = _provider(client)
        await provider.propose_study_plan(sample_intake, sample_catalog)

    # Without this 9router answers as text/event-stream with content: null.
    assert captured["stream"] is False
    assert captured["response_format"] == {"type": "json_object"}
    assert captured["max_tokens"] == settings.NINEROUTER_MAX_OUTPUT_TOKENS


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 402])
async def test_credential_and_billing_errors_never_retry(
    sample_intake, sample_catalog, status_code
):
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(status_code, json={"error": {"message": "billing"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = _provider(client, max_retries=3)
        proposal = await provider.propose_study_plan(sample_intake, sample_catalog)

    # One attempt only even though max_retries=3.
    assert len(calls) == 1
    assert proposal["source"] == "deterministic_fallback_planner"


@pytest.mark.asyncio
async def test_sse_body_falls_back_instead_of_raising(sample_intake, sample_catalog):
    async def handler(request):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'{"choices":[]}data: [DONE]',
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = _provider(client)
        proposal = await provider.propose_study_plan(sample_intake, sample_catalog)

    assert proposal["source"] == "deterministic_fallback_planner"


@pytest.mark.asyncio
async def test_null_message_content_falls_back(sample_intake, sample_catalog):
    async def handler(request):
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": None, "reasoning_content": "thinking..."}}
                ],
                "usage": _MEASURED_USAGE,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = _provider(client)
        proposal = await provider.propose_study_plan(sample_intake, sample_catalog)

    assert proposal["source"] == "deterministic_fallback_planner"


@pytest.mark.asyncio
async def test_max_output_tokens_is_configurable(sample_intake, sample_catalog, monkeypatch):
    captured = {}

    async def handler(request):
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps({"items": []})}}],
                "usage": _MEASURED_USAGE,
            },
        )

    monkeypatch.setattr(settings, "NINEROUTER_MAX_OUTPUT_TOKENS", 4096)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = _provider(client)
        await provider.propose_study_plan(sample_intake, sample_catalog)

    assert captured["max_tokens"] == 4096
    assert provider.max_output_tokens == 4096


def test_reported_tokens_parses_the_measured_9router_usage():
    assert _reported_tokens(_MEASURED_USAGE) == (2044, 335)
    assert _reported_tokens({"prompt_tokens": 2044, "completion_tokens": 0}) == (2044, 0)
    assert _reported_tokens({"prompt_tokens": 0, "completion_tokens": 5}) is None
    mismatched = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 99}
    assert _reported_tokens(mismatched) is None
    assert _reported_tokens(None) is None


def test_timeout_default_and_ceiling():
    fresh = type(settings)(_env_file=None)
    assert fresh.NINEROUTER_TIMEOUT_SECONDS == 45.0
    with pytest.raises(ValueError):
        type(settings)(_env_file=None, NINEROUTER_TIMEOUT_SECONDS=121)
    with pytest.raises(ValueError):
        type(settings)(_env_file=None, NINEROUTER_MAX_OUTPUT_TOKENS=8193)
    with pytest.raises(ValueError):
        type(settings)(_env_file=None, NINEROUTER_MAX_OUTPUT_TOKENS=255)
