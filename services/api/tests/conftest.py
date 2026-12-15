"""Shared test fixtures.

Environment isolation: a developer's untracked ``services/api/.env`` must not change
test outcomes. CI has no ``.env``, so a local run that reads one can pass or fail
differently from the merge gate. ``KUNKOR_ENV_FILE`` is set to an empty value *before*
``app.core.config`` is imported, which makes ``Settings.ENV_FILE`` resolve to ``None``.
"""

import json
import os
from base64 import b64encode

os.environ["KUNKOR_ENV_FILE"] = ""
# Never use a developer's real keys. A stable synthetic key also works in child processes.
_TEST_FIELD_KID = "kunkor-field-v1:test-1"
_TEST_FIELD_KEY = b64encode(bytes(range(32))).decode()
os.environ["KUNKOR_FIELD_KEYS"] = json.dumps({_TEST_FIELD_KID: _TEST_FIELD_KEY})
os.environ["KUNKOR_FIELD_KEY_CURRENT"] = _TEST_FIELD_KID

import pytest  # noqa: E402

from scripts.migrate import apply_migrations  # noqa: E402
from scripts.migrate_check import require_test_database  # noqa: E402

TEST_DB_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql://kunkor:kunkor_dev_password@localhost:5435/kunkor_test",
)


@pytest.fixture(scope="session", autouse=True)
def setup_test_database():
    from pydantic import SecretStr

    from app.core.config import settings

    require_test_database(TEST_DB_URL)
    # The scorecard embeds pytest after importing the Settings singleton.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings, "KUNKOR_FIELD_KEYS", {_TEST_FIELD_KID: SecretStr(_TEST_FIELD_KEY)})
        patch.setattr(settings, "KUNKOR_FIELD_KEY_CURRENT", _TEST_FIELD_KID)
        apply_migrations(TEST_DB_URL)
        yield


@pytest.fixture
def private_database():
    """Create, never reuse, a UUID-named database on the explicit test host."""
    from uuid import uuid4

    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    test_dsn = os.environ["TEST_DATABASE_URL"]
    require_test_database(test_dsn)
    info = conninfo_to_dict(test_dsn)
    assert info["host"] in {"localhost", "127.0.0.1", "::1"}
    name = f"kunkor_migration_{uuid4().hex}_test"
    admin_dsn = make_conninfo(test_dsn, dbname="postgres")
    dsn = make_conninfo(test_dsn, dbname=name)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield dsn
    finally:
        # Only this fixture's fresh database is removed; never terminate connections.
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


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
