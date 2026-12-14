"""Run the real backup drill and verify cleanup on success and injected failures."""

import os
import shutil
import subprocess
from types import SimpleNamespace

import psycopg
import pytest

from scripts import execute_backup_restore_drill as drill


@pytest.fixture(scope="module", autouse=True)
def require_pg16_drill():
    tools = ("pg_dump", "pg_restore")
    docker = shutil.which("docker")
    container = os.getenv("DOCKER_PG_CONTAINER")

    def has_pg16_tool(tool):
        if drill.is_pg16_binary(shutil.which(tool) or f"/opt/homebrew/bin/{tool}"):
            return True
        if not (docker and container):
            return False
        result = subprocess.run(
            [docker, "exec", container, tool, "--version"], capture_output=True, text=True
        )
        return result.returncode == 0 and " 16." in result.stdout

    with psycopg.connect(drill.get_base_dsn()) as conn:
        pg16_server = conn.info.server_version // 10000 == 16
    if not (pg16_server and all(has_pg16_tool(tool) for tool in tools)):
        reason = "Backup cleanup regression requires a PostgreSQL 16 server and client tools"
        if os.getenv("GITHUB_ACTIONS") == "true":
            pytest.fail(reason)
        pytest.skip(reason)


def leftover_backup_databases():
    with psycopg.connect(drill.get_base_dsn()) as conn:
        return {row[0] for row in conn.execute(
            "SELECT datname FROM pg_database WHERE left(datname, 14) = 'kunkor_backup_';"
        )}


def test_drill_leaves_no_temporary_databases():
    before = leftover_backup_databases()
    result = drill.execute_drill()
    assert result["status"] == "PASS"
    assert result["fingerprint_sha256_match"] is True
    after = leftover_backup_databases()
    assert after == before
    assert {result["source_database"], result["target_database"]}.isdisjoint(after)


@pytest.mark.parametrize("failure", ["second_database", "dump_directory"])
def test_partial_allocation_leaves_no_new_databases(monkeypatch, failure):
    before = leftover_backup_databases()
    create = drill.create_database
    attempts = []

    class AllocationFailed(RuntimeError):
        pass

    def create_or_fail(dsn, name):
        attempts.append(name)
        if failure == "second_database" and len(attempts) == 2:
            assert leftover_backup_databases() - before == {attempts[0]}
            raise AllocationFailed("second database")
        create(dsn, name)

    def fail_directory(**kwargs):
        assert leftover_backup_databases() - before == set(attempts)
        raise AllocationFailed("dump directory")

    monkeypatch.setattr(drill, "create_database", create_or_fail)
    if failure == "dump_directory":
        monkeypatch.setattr(drill, "tempfile", SimpleNamespace(mkdtemp=fail_directory))
    with pytest.raises(AllocationFailed):
        drill.execute_drill()
    assert len(attempts) == 2
    assert leftover_backup_databases() == before


@pytest.mark.parametrize("drill_failed", [False, True])
def test_cleanup_failure_is_visible_and_other_resources_are_cleaned(
    monkeypatch, tmp_path, drill_failed
):
    before = leftover_backup_databases()
    drop = drill.drop_database
    drop_attempts = []
    dump_directory = tmp_path / "drill"
    dump_directory.mkdir()

    class DrillFailed(RuntimeError):
        pass

    def fail_work(*args):
        raise DrillFailed("original drill failure")

    def fail_first_drop(dsn, name):
        drop_attempts.append(name)
        if len(drop_attempts) == 1:
            raise OSError("injected cleanup failure")
        drop(dsn, name)

    monkeypatch.setattr(drill, "tempfile", SimpleNamespace(mkdtemp=lambda **_: str(dump_directory)))
    monkeypatch.setattr(drill, "drop_database", fail_first_drop)
    if drill_failed:
        monkeypatch.setattr(drill, "apply_migrations", fail_work)
    try:
        expected_error = DrillFailed if drill_failed else RuntimeError
        expected_message = (
            "original drill failure" if drill_failed else "Backup drill cleanup failed"
        )
        with pytest.raises(expected_error, match=expected_message) as error:
            drill.execute_drill()
        if drill_failed:
            assert "Backup drill cleanup failed" in error.value.__notes__[0]
        assert len(drop_attempts) == 2
        assert leftover_backup_databases() - before == {drop_attempts[0]}
        assert not dump_directory.exists()
    finally:
        # Undo the deliberately injected drop failure, using the original function.
        if drop_attempts:
            drop(drill.get_base_dsn(), drop_attempts[0])
    assert leftover_backup_databases() == before
