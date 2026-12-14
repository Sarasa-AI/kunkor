"""Durable conservative quotas; synthetic HTTP clients only."""

import random
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest

from app.ai.provider import NineRouterProvider
from app.core import ai_usage as usage
from app.core.config import Settings, settings
from app.core.db import get_db_connection
from app.schemas.planning import IntakeSlots
from tests.synthetic_catalog import get_resources_for_stage


@pytest.fixture(autouse=True)
def synthetic_enabled_provider(monkeypatch):
    monkeypatch.setattr(settings, "NINEROUTER_ENABLED", True)
    monkeypatch.setattr(settings, "NINEROUTER_API_KEY", "synthetic-provider-key")


def test_unpriced_or_unbound_usage_never_opens_database(monkeypatch):
    def unexpected_connection():
        raise AssertionError("No DB without identity and price ceiling")

    monkeypatch.setattr(usage, "get_db_connection", unexpected_connection)
    monkeypatch.setattr(settings, "NINEROUTER_ATTEMPT_COST_CEILING_USD", Decimal("0"))
    assert not usage.reserve_daily_attempt(uuid4())
    monkeypatch.setattr(settings, "NINEROUTER_ATTEMPT_COST_CEILING_USD", Decimal("0.01"))
    assert not usage.reserve_daily_attempt(None)


@pytest.mark.parametrize(
    "field,value",
    [
        ("NINEROUTER_GLOBAL_DAILY_CALLS", -1),
        ("NINEROUTER_STUDENT_DAILY_CALLS", 10001),
        ("NINEROUTER_ATTEMPT_COST_CEILING_USD", "NaN"),
        ("NINEROUTER_ATTEMPT_COST_CEILING_USD", "0.000000001"),
        ("NINEROUTER_GLOBAL_DAILY_RESERVED_USD", "Infinity"),
        ("NINEROUTER_STUDENT_DAILY_RESERVED_USD", -1),
    ],
)
def test_quota_configuration_rejects_invalid_limits(field, value):
    with pytest.raises(ValueError):
        Settings(_env_file=None, **{field: value})


@pytest.mark.asyncio
async def test_every_http_retry_requires_reservation():
    reservations = []
    calls = []
    student = uuid4()

    def reserve(student_id):
        reservations.append(student_id)
        return len(reservations) == 1

    async def handler(request):
        calls.append(request)
        return httpx.Response(503)

    intake = IntakeSlots(stage_code="konkur", grade="G12", daily_study_capacity_minutes=60)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = NineRouterProvider(client=client, usage_reserver=reserve)
        provider.bind_student(student)
        result = await provider.propose_study_plan(
            intake, get_resources_for_stage(intake.stage_code, grade=intake.grade)
        )
    assert reservations == [student, student]
    assert len(calls) == 1
    assert result["source"] == "deterministic_fallback_planner"
    assert str(student) not in calls[0].content.decode()


@pytest.mark.asyncio
async def test_reservation_failure_prevents_http():
    async def handler(request):
        raise AssertionError("Quota backend failure must fail closed")

    def broken_reservation(student):
        raise RuntimeError("synthetic backend unavailable")

    intake = IntakeSlots(stage_code="konkur", grade="G12", daily_study_capacity_minutes=60)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = NineRouterProvider(client=client, usage_reserver=broken_reservation)
        result = await provider.propose_study_plan(
            intake, get_resources_for_stage(intake.stage_code, grade=intake.grade)
        )
    assert result["source"] == "deterministic_fallback_planner"


@pytest.fixture
def quota_store(monkeypatch):
    monkeypatch.setattr(settings, "NINEROUTER_ATTEMPT_COST_CEILING_USD", Decimal("0.10"))
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_CALLS", 20)
    monkeypatch.setattr(settings, "NINEROUTER_STUDENT_DAILY_CALLS", 2)
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_RESERVED_USD", Decimal("10"))
    monkeypatch.setattr(settings, "NINEROUTER_STUDENT_DAILY_RESERVED_USD", Decimal("1"))
    with get_db_connection() as conn:
        conn.execute("DELETE FROM ai_daily_usage")
        conn.commit()
    yield
    with get_db_connection() as conn:
        conn.execute("DELETE FROM ai_daily_usage")
        conn.commit()


@pytest.fixture
def quota_students():
    """Real committed identities, because reservation now requires a live student.

    A quota counter keyed to an identity that does not exist would be an orphaned
    pseudo-identifier, so ``reserve_daily_attempt`` refuses it. These tests therefore
    create real rows instead of random UUIDs.
    """
    created: list[UUID] = []

    def make(count: int = 1) -> list[UUID]:
        with get_db_connection() as conn:
            for _ in range(count):
                chat_id = random.randint(100000000, 999999999)
                row = conn.execute(
                    "INSERT INTO students (telegram_chat_id, telegram_user_id) "
                    "VALUES (%s, %s) RETURNING id",
                    (chat_id, chat_id),
                ).fetchone()
                created.append(UUID(str(row["id"])))
            conn.commit()
        return created[-count:]

    yield make
    with get_db_connection() as conn:
        if created:
            conn.execute("DELETE FROM students WHERE id = ANY(%s)", (created,))
            conn.commit()


def test_durable_quota_survives_caller_rollback_and_new_connection(quota_store, quota_students):
    (student,) = quota_students()
    with get_db_connection() as caller:
        caller.execute("SELECT 1")
        assert usage.reserve_daily_attempt(student)
        caller.rollback()
    assert usage.reserve_daily_attempt(student)
    assert not usage.reserve_daily_attempt(student)
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT attempts, reserved_usd FROM ai_daily_usage WHERE scope_key = %s",
            (f"student:{student}",),
        ).fetchone()
    assert row == {"attempts": 2, "reserved_usd": Decimal("0.20")}


def test_durable_global_call_and_reserved_cost_caps(quota_store, quota_students, monkeypatch):
    students = quota_students(3)
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_CALLS", 1)
    assert usage.reserve_daily_attempt(students[0])
    assert not usage.reserve_daily_attempt(students[1])
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_CALLS", 20)
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_RESERVED_USD", Decimal("0.15"))
    assert not usage.reserve_daily_attempt(students[2])


def test_durable_student_cost_cap(quota_store, quota_students, monkeypatch):
    students = quota_students(2)
    monkeypatch.setattr(settings, "NINEROUTER_STUDENT_DAILY_RESERVED_USD", Decimal("0.15"))
    student = students[0]
    assert usage.reserve_daily_attempt(student)
    assert not usage.reserve_daily_attempt(student)
    assert usage.reserve_daily_attempt(students[1])


def test_durable_concurrent_reservations_never_exceed_global_cap(
    quota_store, quota_students, monkeypatch
):
    students = quota_students(6)
    monkeypatch.setattr(settings, "NINEROUTER_GLOBAL_DAILY_CALLS", 3)
    with ThreadPoolExecutor(max_workers=6) as pool:
        accepted = list(pool.map(usage.reserve_daily_attempt, students))
    assert sum(accepted) == 3


def test_reservation_requires_a_live_student(quota_store):
    """A counter must never be created for an identity that does not exist."""
    assert not usage.reserve_daily_attempt(uuid4())
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM ai_daily_usage WHERE scope_key LIKE 'student:%%'"
        ).fetchone()
    assert row["c"] == 0
