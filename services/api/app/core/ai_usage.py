"""Conservative UTC quota accounting, independent of the consultation transaction."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

from psycopg import Cursor

from app.core.config import settings
from app.core.db import get_db_connection

MAX_REPORTED_TOKENS = 2**63 - 1


def _lock_usage(cur: Cursor[Any]) -> None:
    cur.execute("SET LOCAL lock_timeout = '1s'")
    cur.execute("SET LOCAL statement_timeout = '2s'")
    # Shared with the authorized erasure path (0014). Take this before any row lock.
    cur.execute("SELECT pg_advisory_xact_lock(110031, 5)")


def _usage_day(cur: Cursor[Any]) -> date:
    # Read after the lock, not from a transaction timestamp set before waiting.
    cur.execute("SELECT (clock_timestamp() AT TIME ZONE 'UTC')::date AS day")
    row = cur.fetchone()
    if row is None:
        raise RuntimeError("Usage day unavailable.")
    day: date = row["day"]
    return day


def reserve_daily_attempt(
    student_id: UUID | None, input_upper_bound: int, output_cap: int
) -> UUID | None:
    """Commit both quota holds before an external HTTP attempt, or return no ticket."""
    cost = settings.NINEROUTER_ATTEMPT_COST_CEILING_USD
    if (
        not isinstance(student_id, UUID)
        or cost <= 0
        or type(input_upper_bound) is not int
        or not 0 < input_upper_bound <= 10**7
        or type(output_cap) is not int
        or not 0 < output_cap <= 10**7
    ):
        return None
    tokens = input_upper_bound + output_cap
    limits = (
        (
            "global",
            settings.NINEROUTER_GLOBAL_DAILY_CALLS,
            settings.NINEROUTER_GLOBAL_DAILY_RESERVED_USD,
            settings.NINEROUTER_GLOBAL_DAILY_TOKENS,
        ),
        (
            f"student:{student_id}",
            settings.NINEROUTER_STUDENT_DAILY_CALLS,
            settings.NINEROUTER_STUDENT_DAILY_RESERVED_USD,
            settings.NINEROUTER_STUDENT_DAILY_TOKENS,
        ),
    )
    if any(calls == 0 or cost > usd or tokens > cap for _, calls, usd, cap in limits):
        return None
    attempt_id = uuid4()
    with get_db_connection() as conn, conn.transaction(), conn.cursor() as cur:
        _lock_usage(cur)
        cur.execute("SELECT 1 FROM public.students WHERE id = %s", (student_id,))
        if cur.fetchone() is None:
            return None
        day = _usage_day(cur)
        for scope, calls, usd, cap in limits:
            cur.execute(
                "SELECT attempts, reserved_usd, accounted_tokens FROM public.ai_daily_usage "
                "WHERE usage_day = %s AND scope_key = %s FOR UPDATE",
                (day, scope),
            )
            row = cur.fetchone()
            if row is not None and (
                row["attempts"] >= calls
                # A populated pre-0017 day has unknown usage; don't reopen its budget.
                or (row["attempts"] > 0 and row["accounted_tokens"] == 0)
                or row["reserved_usd"] + cost > usd
                or row["accounted_tokens"] + tokens > cap
            ):
                return None
        for scope, *_ in limits:
            cur.execute(
                "INSERT INTO public.ai_daily_usage "
                "(usage_day, scope_key, attempts, reserved_usd, accounted_tokens) "
                "VALUES (%s, %s, 1, %s, %s) ON CONFLICT (usage_day, scope_key) DO UPDATE SET "
                "attempts = ai_daily_usage.attempts + 1, "
                "reserved_usd = ai_daily_usage.reserved_usd + EXCLUDED.reserved_usd, "
                "accounted_tokens = ai_daily_usage.accounted_tokens + EXCLUDED.accounted_tokens",
                (day, scope, cost, tokens),
            )
        cur.execute(
            "INSERT INTO public.ai_token_reservations "
            "(attempt_id, student_id, usage_day, reserved_tokens) VALUES (%s, %s, %s, %s)",
            (attempt_id, student_id, day, tokens),
        )
    return attempt_id


def reconcile_daily_attempt(attempt_id: UUID, actual_tokens: int) -> bool:
    """Settle a still-live ticket at most once, strictly on its original UTC day.

    Erasure retires tickets by cascade. A late report cannot recreate a ticket or
    a per-student counter; the global amount already accounted remains charged.
    """
    if (
        not isinstance(attempt_id, UUID)
        or type(actual_tokens) is not int
        or not 0 < actual_tokens <= MAX_REPORTED_TOKENS
    ):
        return False
    with get_db_connection() as conn, conn.transaction(), conn.cursor() as cur:
        _lock_usage(cur)
        cur.execute(
            "SELECT student_id, usage_day, reserved_tokens FROM public.ai_token_reservations "
            "WHERE attempt_id = %s AND actual_tokens IS NULL FOR UPDATE",
            (attempt_id,),
        )
        row = cur.fetchone()
        if row is None:
            return False
        delta = actual_tokens - row["reserved_tokens"]
        for scope in ("global", f"student:{row['student_id']}"):
            cur.execute(
                "UPDATE public.ai_daily_usage SET accounted_tokens = accounted_tokens + %s "
                "WHERE usage_day = %s AND scope_key = %s",
                (delta, row["usage_day"], scope),
            )
            if cur.rowcount != 1:
                raise RuntimeError("Quota counter missing for an active reservation.")
        cur.execute(
            "UPDATE public.ai_token_reservations SET actual_tokens = %s WHERE attempt_id = %s",
            (actual_tokens, attempt_id),
        )
    return True
