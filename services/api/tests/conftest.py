"""Shared test fixtures.

Environment isolation: a developer's untracked ``services/api/.env`` must not change
test outcomes. CI has no ``.env``, so a local run that reads one can pass or fail
differently from the merge gate. ``KUNKOR_ENV_FILE`` is set to an empty value *before*
``app.core.config`` is imported, which makes ``Settings.ENV_FILE`` resolve to ``None``.
"""

import os

os.environ["KUNKOR_ENV_FILE"] = ""

import pytest  # noqa: E402

from scripts.migrate import apply_migrations  # noqa: E402
from scripts.migrate_check import require_test_database  # noqa: E402

TEST_DB_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql://kunkor:kunkor_dev_password@localhost:5435/kunkor_test",
)


@pytest.fixture(scope="session", autouse=True)
def setup_test_database():
    require_test_database(TEST_DB_URL)
    apply_migrations(TEST_DB_URL)
    yield


@pytest.fixture
def offline_observe(request):
    """Opt-in scorecard sink; regular pytest runs keep the original assertions."""
    from scripts.evaluate_plans import OBSERVER_PLUGIN

    observer = request.config.pluginmanager.get_plugin(OBSERVER_PLUGIN)
    if observer is not None:
        return observer
    return lambda _case_id, _actual: None


@pytest.fixture
def revision_clock():
    """Set insert timestamps on the disposable DB, without rewriting historical rows."""
    from datetime import datetime, timedelta, timezone

    import psycopg
    from psycopg import sql

    start = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    tables = ("study_plans", "daily_progress_logs")

    def set_day(day: int) -> None:
        stamp = sql.Literal(start + timedelta(days=day))
        statement = sql.SQL(
            "CREATE OR REPLACE FUNCTION test_revision_clock() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN NEW.created_at := {}; RETURN NEW; END; $$"
        ).format(stamp)
        with psycopg.connect(TEST_DB_URL) as conn:
            conn.execute(statement)

    set_day(0)
    try:
        with psycopg.connect(TEST_DB_URL) as conn:
            for table in tables:
                conn.execute(sql.SQL(
                    "CREATE TRIGGER test_revision_clock BEFORE INSERT ON {} "
                    "FOR EACH ROW EXECUTE FUNCTION test_revision_clock()"
                ).format(sql.Identifier(table)))
        yield set_day
    finally:
        with psycopg.connect(TEST_DB_URL) as conn:
            for table in tables:
                conn.execute(sql.SQL("DROP TRIGGER IF EXISTS test_revision_clock ON {}").format(
                    sql.Identifier(table)
                ))
            conn.execute("DROP FUNCTION test_revision_clock()")


@pytest.fixture
def synthetic_planner_catalog(monkeypatch):
    """Opt-in test catalog; empty-catalog acceptance never requests this fixture."""
    from app.engines import catalog
    from app.modules.consultation import router, service
    from tests import synthetic_catalog

    for module in (catalog, router, service):
        monkeypatch.setattr(
            module, "get_resources_for_stage", synthetic_catalog.get_resources_for_stage
        )
    monkeypatch.setattr(catalog, "get_default_catalog", synthetic_catalog.get_default_catalog)
    monkeypatch.setattr(
        service.ContentService, "lock_agent_resources", lambda *args: None, raising=False
    )
