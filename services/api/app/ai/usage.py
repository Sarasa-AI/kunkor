"""Compatibility export; quota persistence belongs to the backend."""

from app.core.ai_usage import reconcile_daily_attempt, reserve_daily_attempt

__all__ = ["reconcile_daily_attempt", "reserve_daily_attempt"]
