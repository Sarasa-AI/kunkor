"""Hermetic test-harness regressions.

These tests fail if a developer's untracked ``services/api/.env`` can influence the
suite. CI never has a ``.env``, so without isolation a local green run would not
predict the merge gate. Each assertion is written to hold in both environments.
"""

import os
import subprocess
import sys
from pathlib import Path

from app.core.config import Settings, settings

API_ROOT = Path(__file__).resolve().parents[1]

NEUTRAL_CORS_ORIGINS = [
    "http://localhost:3002",
    "http://127.0.0.1:3002",
    "http://localhost:3000",
]


def test_suite_ignores_local_env_file():
    """The loaded singleton must not carry values from a developer's .env file."""
    assert os.environ.get("KUNKOR_ENV_FILE") == "", "conftest must pin the env file off"
    assert Settings.ENV_FILE is None, "Settings must not resolve a .env file in tests"

    configured = {origin.rstrip("/") for origin in settings.CORS_ALLOWED_ORIGINS}
    expected = {origin.rstrip("/") for origin in NEUTRAL_CORS_ORIGINS}
    assert configured == expected, (
        "Settings read a local .env instead of code defaults; "
        "local test results would diverge from CI"
    )


def test_env_pin_does_not_leak_into_production_settings():
    """Explicit construction keeps working after the harness pins the env file off."""
    prod = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        DATABASE_URL="postgresql://user:placeholder@db.internal/app",
        ADMIN_API_KEY="synthetic-admin-key",
    )
    assert prod.CORS_ALLOWED_ORIGINS == []

    with_env_file = Settings(_env_file=".env", ENVIRONMENT="development")
    assert isinstance(with_env_file.CORS_ALLOWED_ORIGINS, list)


def test_child_processes_inherit_the_env_pin():
    """A subprocess pytest run resolves the same settings as this process."""
    script = (
        "import json;"
        "from app.core.config import settings;"
        "print(json.dumps(sorted(settings.CORS_ALLOWED_ORIGINS)))"
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(API_ROOT),
        "TEST_DATABASE_URL": os.environ.get("TEST_DATABASE_URL", ""),
    }
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=API_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert sorted(NEUTRAL_CORS_ORIGINS) == sorted(
        __import__("json").loads(result.stdout.strip())
    )
