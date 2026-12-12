"""TASK-HARNESS-DB-CLEANUP: the backup drill must not leak its temporary databases.

The drill creates two uniquely named databases per run (`kunkor_backup_source_<id>_test`
and `kunkor_backup_target_<id>_test`). Before this fix it never dropped them, so every
run leaked a pair and the local server accumulated stale databases indefinitely.

The regression asserts the invariant rather than the implementation: after a drill
completes, no `kunkor_backup_%` database may remain.
"""

import os

import psycopg
import pytest

from scripts.execute_backup_restore_drill import execute_drill, get_base_dsn

pytestmark = pytest.mark.skipif(
    os.getenv("KUNKOR_RUN_BACKUP_DRILL_TEST") != "1",
    reason=(
        "Needs a PostgreSQL 16 client (pg_dump/pg_restore 16). "
        "CI enables it via KUNKOR_RUN_BACKUP_DRILL_TEST=1."
    ),
)


def _leftover_backup_databases() -> list[str]:
    base_dsn = get_base_dsn()
    with psycopg.connect(base_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT datname FROM pg_database WHERE datname LIKE 'kunkor_backup_%';"
            )
            return [row[0] for row in cur.fetchall()]


def test_drill_leaves_no_temporary_databases():
    before = set(_leftover_backup_databases())

    result = execute_drill()
    assert result["status"] == "PASS"
    assert result["fingerprint_sha256_match"] is True

    after = set(_leftover_backup_databases())
    leaked = after - before
    assert leaked == set(), f"Backup drill leaked temporary databases: {sorted(leaked)}"
    # The drill's own databases must be gone by name, not merely absent from the diff.
    assert result["source_database"] not in after
    assert result["target_database"] not in after
