"""Automated test for PostgreSQL backup and restoration verification drill."""

from __future__ import annotations

import secrets

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

from app.core.backup_encryption import InMemoryBackupKeyProvider
from scripts import execute_backup_restore_drill as drill
from scripts.execute_backup_restore_drill import execute_drill

_RTO_CEILING_SECONDS = 120.0


def _leftovers(base_dsn: str) -> tuple[list[str], list[str]]:
    """Return (drill databases, drill artifacts) still present after a run."""
    with psycopg.connect(base_dsn, autocommit=True) as conn:
        rows = [
            r[0]
            for r in conn.execute(
                "SELECT datname FROM pg_database WHERE datname LIKE 'kunkor_backup_%_test'"
            ).fetchall()
        ]
    return rows, []


def test_backup_and_restore_reproducible_drill():
    """
    Executes a real local PostgreSQL backup and restore drill using two separate
    disposable databases (kunkor_backup_source_test and kunkor_backup_target_test).
    Verifies:
    1. Consistent dump generation via pg_dump.
    2. Accurate restoration via pg_restore.
    3. Matching table row counts and SHA-256 row fingerprints.
    4. Exact match of append-only triggers and schema constraints.
    5. Runtime query and append-only trigger enforcement on the restored database.
    6. Encrypted artifact with a verified checksum sidecar.
    7. Per-phase timing recorded and inside the RTO ceiling.
    """
    result = execute_drill()
    assert result["status"] == "PASS"
    assert result["fingerprint_sha256_match"] is True
    assert result["triggers_verified_match"] is True
    assert result["constraints_verified_match"] is True
    assert result["restored_runtime_query_test"] == "PASS"
    assert result["restored_append_only_enforcement_test"] == "PASS"

    # Encryption at rest and integrity checks are part of the drill contract.
    assert result["backup_encryption"] == "AES-256-GCM (kunkor-backup-v1)"
    assert result["artifact_checksum_verified"] is True
    assert result["encrypted_artifact_bytes"] > 0

    # Timed phases: all three present, positive, and inside the ceiling.
    phases = result["phase_duration_ms"]
    assert set(phases) == {"dump", "restore", "verify"}
    assert all(v > 0 for v in phases.values())
    assert result["rto_within_ceiling"] is True
    assert result["recovery_total_ms"] <= result["rto_ceiling_ms"]


def test_drill_leaves_no_temporary_databases_behind():
    base = conninfo_to_dict(drill.get_base_dsn())
    before, _ = _leftovers(drill.get_base_dsn())
    execute_drill()
    after, _ = _leftovers(drill.get_base_dsn())
    assert after == before, f"leftover drill databases: {set(after) - set(before)}"
    # Sanity: the query is meaningful only if it is looking at the right host.
    assert base["host"] in {"localhost", "127.0.0.1", "::1"}


def test_drill_tight_rto_ceiling_fails():
    with pytest.raises(AssertionError, match="exceeded the ceiling"):
        execute_drill(rto_ceiling_seconds=0.000_001)


def test_drill_rto_failure_still_cleans_up_databases():
    base_dsn = drill.get_base_dsn()
    before, _ = _leftovers(base_dsn)
    with pytest.raises(AssertionError):
        execute_drill(rto_ceiling_seconds=0.000_001)
    after, _ = _leftovers(base_dsn)
    assert after == before, f"leftover drill databases: {set(after) - set(before)}"


def test_drill_rejects_a_field_kid_as_backup_key():
    from app.core.backup_encryption import BackupKeyError

    with pytest.raises(BackupKeyError, match="field encryption key"):
        execute_drill(
            backup_keys=InMemoryBackupKeyProvider(
                {"kunkor-field-v1:test-1": secrets.token_bytes(32)},
                "kunkor-field-v1:test-1",
            )
        )


def test_drill_accepts_an_explicit_backup_key_provider():
    kid = "kunkor-backup-v1:explicit"
    provider = InMemoryBackupKeyProvider({kid: secrets.token_bytes(32)}, kid)
    result = execute_drill(backup_keys=provider)
    assert result["status"] == "PASS"
    assert result["artifact_checksum_verified"] is True


def test_drill_default_rto_ceiling_is_documented():
    assert drill.DEFAULT_RTO_CEILING_SECONDS == _RTO_CEILING_SECONDS
    assert _RTO_CEILING_SECONDS > 0
