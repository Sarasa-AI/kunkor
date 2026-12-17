"""Executable PostgreSQL backup and restoration verification drill.

Executes a complete, reproducible backup-and-restore drill between two
isolated, disposable loopback test databases:
1. Creates unique source and target databases on an explicit loopback test host.
2. Applies all discovered migrations on the source database.
3. Seeds representative synthetic data across all required tables.
4. Dumps source database using pg_dump.
5. Restores dump into target database using pg_restore.
6. Verifies exact SHA-256 fingerprints, triggers, and constraints using verify_restore.
7. Executes application queries on restored database to verify runtime functionality.
8. Verifies append-only triggers remain active and enforced on restored database.
"""

import json
import logging
import os
import secrets
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from app.core.backup_encryption import (
    BackupKeyProvider,
    InMemoryBackupKeyProvider,
    decrypt_backup_bytes,
    encrypt_backup_bytes,
    verify_sidecar,
    write_sidecar,
)
from app.core.field_encryption import InMemoryKeyProvider, KeyProvider, decrypt_field, encrypt_field
from scripts.migrate import apply_migrations
from scripts.migrate_check import require_test_database
from scripts.verify_restore import fingerprint

logger = logging.getLogger(__name__)

# Default restore-time budget; overridable for tests and for a slower host.
DEFAULT_RTO_CEILING_SECONDS = 120.0


def get_base_dsn() -> str:
    test_db = os.getenv("TEST_DATABASE_URL", "")
    require_test_database(test_db)
    base = os.getenv("TEST_PG_HOST_DSN") or make_conninfo(test_db, dbname="postgres")
    if conninfo_to_dict(base).get("host") not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Backup drills require an explicit loopback test host.")
    return make_conninfo(base, dbname="postgres")


def build_db_url(base_dsn: str, dbname: str) -> str:
    return make_conninfo(base_dsn, dbname=dbname)


def create_database(base_dsn: str, dbname: str) -> None:
    require_test_database(build_db_url(base_dsn, dbname))
    if conninfo_to_dict(base_dsn).get("host") not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Backup drills require an explicit loopback test host.")
    with psycopg.connect(base_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Never drop or reuse a database that might belong to another run.
            cur.execute(sql.SQL("CREATE DATABASE {};").format(sql.Identifier(dbname)))


def drop_database(base_dsn: str, dbname: str) -> None:
    """Drop a drill-owned database, tolerating an already-absent one."""
    require_test_database(build_db_url(base_dsn, dbname))
    with psycopg.connect(base_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE);").format(
                    sql.Identifier(dbname)
                )
            )


def seed_synthetic_data(db_url: str, *, provider: KeyProvider) -> dict[str, int]:
    student_a, student_b = uuid4(), uuid4()
    intake_a, intake_b = uuid4(), uuid4()
    plan_a, plan_b = uuid4(), uuid4()
    event_a, event_b = uuid4(), uuid4()
    now = datetime.now(timezone.utc)

    with psycopg.connect(db_url) as conn:
        with conn.cursor() as cur:
            # 1. Students
            cur.execute(
                """
                INSERT INTO students (
                    id, telegram_chat_id, telegram_user_id, first_name_enc, created_at, updated_at
                )
                VALUES (%s, 111111101, 111111101, %s, %s, %s),
                       (%s, 111111102, 111111102, %s, %s, %s);
                """,
                (
                    student_a,
                    encrypt_field("students", "first_name", student_a, "دانش‌آموز الف",
                                  provider=provider),
                    now, now, student_b,
                    encrypt_field("students", "first_name", student_b, "دانش‌آموز ب",
                                  provider=provider),
                    now, now,
                ),
            )

            # 2. Intake sessions
            cur.execute(
                """
                INSERT INTO intake_sessions
                    (id, student_id, current_step, slots_enc, is_completed, created_at)
                VALUES (%s, %s, 'completed', %s, TRUE, %s),
                       (%s, %s, 'completed', %s, TRUE, %s);
                """,
                (
                    intake_a, student_a,
                    encrypt_field("intake_sessions", "slots", intake_a,
                                  {"stage_code": "konkur", "grade": "G12"}, provider=provider),
                    now, intake_b, student_b,
                    encrypt_field("intake_sessions", "slots", intake_b,
                                  {"stage_code": "upper_secondary", "grade": "G10"},
                                  provider=provider),
                    now,
                ),
            )

            # 3. Study plans
            cur.execute(
                """
                INSERT INTO study_plans
                    (id, student_id, revision_no, stage_code, status, intake_slots_enc,
                     raw_proposal_enc, created_at)
                VALUES (%s, %s, 1, 'konkur', 'active', %s, %s, %s),
                       (%s, %s, 1, 'upper_secondary', 'active', %s, %s, %s);
                """,
                (
                    plan_a, student_a,
                    encrypt_field("study_plans", "intake_slots", plan_a, {"grade": "G12"},
                                  provider=provider),
                    encrypt_field("study_plans", "raw_proposal", plan_a, {}, provider=provider),
                    now, plan_b, student_b,
                    encrypt_field("study_plans", "intake_slots", plan_b, {"grade": "G10"},
                                  provider=provider),
                    encrypt_field("study_plans", "raw_proposal", plan_b, {}, provider=provider),
                    now,
                ),
            )

            # 4. Study plan items
            cur.execute(
                """
                INSERT INTO study_plan_items
                    (id, plan_id, student_id, item_order, resource_version_id,
                     stage_code, duration_minutes)
                VALUES (gen_random_uuid(), %s, %s, 1, 'konkur_bio_g12_ch1', 'konkur', 60),
                       (gen_random_uuid(), %s, %s, 2, 'konkur_chem_g12_ch1', 'konkur', 60),
                       (gen_random_uuid(), %s, %s, 1, 'upper_math_g10_ch1', 'upper_secondary', 45),
                       (gen_random_uuid(), %s, %s, 2, 'upper_phys_g10_ch1', 'upper_secondary', 45);
                """,
                (plan_a, student_a, plan_a, student_a, plan_b, student_b, plan_b, student_b),
            )

            # 5. Daily progress logs
            cur.execute(
                """
                INSERT INTO daily_progress_logs
                    (student_id, plan_id, revision_no, completed_units, missed_units,
                     duration_spent_minutes, created_at)
                VALUES (%s, %s, 1, '["konkur_bio_g12_ch1"]'::jsonb, '[]'::jsonb, 60, %s),
                       (%s, %s, 1, '["upper_math_g10_ch1"]'::jsonb, '[]'::jsonb, 45, %s);
                """,
                (student_a, plan_a, now, student_b, plan_b, now),
            )

            # 6. Outbox events
            cur.execute(
                """
                INSERT INTO outbox_events
                    (id, student_id, event_type, aggregate_type, aggregate_id,
                     payload_enc, occurred_at)
                VALUES (%s, %s, 'STUDY_PLAN_DELIVERY_REQUESTED', 'study_plan', %s, %s, %s),
                       (%s, %s, 'STUDY_PLAN_DELIVERY_REQUESTED', 'study_plan', %s, %s, %s);
                """,
                (
                    event_a, student_a, str(plan_a),
                    encrypt_field("outbox_events", "payload", event_a, {"chat_id": 111111101},
                                  provider=provider),
                    now, event_b, student_b, str(plan_b),
                    encrypt_field("outbox_events", "payload", event_b, {"chat_id": 111111102},
                                  provider=provider),
                    now,
                ),
            )

            # 7. Idempotency keys
            cur.execute(
                """
                INSERT INTO idempotency_keys (student_id, key, request_hash, created_at)
                VALUES (%s, 'seed_key_a', 'hash_seed_a', %s),
                       (%s, 'seed_key_b', 'hash_seed_b', %s);
                """,
                (student_a, now, student_b, now),
            )

            # 8. Entitlements
            cur.execute(
                """
                INSERT INTO entitlements (student_id, feature_key, is_granted, created_at)
                VALUES (%s, 'ai_consultant', TRUE, %s),
                       (%s, 'ai_consultant', TRUE, %s);
                """,
                (student_a, now, student_b, now),
            )

            # 9. Audit events
            cur.execute(
                """
                INSERT INTO audit_events (action, resource_type, metadata, occurred_at)
                VALUES ('seed.initialization', 'database', '{"seed_run": true}'::jsonb, %s),
                       ('consultation.started', 'student', '{"test": true}'::jsonb, %s);
                """,
                (now, now),
            )

            # 10. AI daily usage
            cur.execute(
                """
                INSERT INTO ai_daily_usage (usage_day, scope_key, attempts, reserved_usd)
                VALUES (CURRENT_DATE, 'global', 2, 0.01000000);
                """
            )

            # 11. Feature flags
            cur.execute(
                """
                INSERT INTO feature_flags (name, is_enabled, description)
                VALUES ('seed_flag_active', TRUE, 'Flag created during backup drill')
                ON CONFLICT (name) DO NOTHING;
                """
            )
        conn.commit()

    return {
        "students": 2,
        "study_plans": 2,
        "study_plan_items": 4,
        "daily_progress_logs": 2,
        "outbox_events": 2,
        "audit_events": 2,
    }


def is_pg16_binary(bin_path: str | None) -> bool:
    if not bin_path or not Path(bin_path).is_file():
        return False
    try:
        out = subprocess.check_output([bin_path, "--version"], text=True)
        return " 16." in out
    except Exception:
        return False


def run_dump(dump_file: Path, db_name: str, conn_info: dict) -> None:
    env = os.environ.copy()
    if conn_info.get("password"):
        env["PGPASSWORD"] = conn_info["password"]
    host_bin = shutil.which("pg_dump") or "/opt/homebrew/bin/pg_dump"
    if is_pg16_binary(host_bin):
        cmd = [
            host_bin,
            "-h", str(conn_info.get("host", "127.0.0.1")),
            "-p", str(conn_info.get("port", "5435")),
            "-U", str(conn_info.get("user", "kunkor")),
            "-F", "c",
            "-b",
            "-v",
            "-f", str(dump_file),
            db_name,
        ]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if proc.returncode == 0:
            return

    container = os.getenv("DOCKER_PG_CONTAINER")
    docker_bin = shutil.which("docker")
    if docker_bin and container:
        container_tmp = f"/tmp/dump_{db_name}.dump"
        cmd = [
            docker_bin,
            "exec",
            "-e", f"PGPASSWORD={conn_info.get('password', 'kunkor_dev_password')}",
            container,
            "pg_dump",
            "-U", str(conn_info.get("user", "kunkor")),
            "-F", "c",
            "-b",
            "-f", container_tmp,
            db_name,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"docker pg_dump failed (exit {proc.returncode}).")
        # Copy to host
        cp_proc = subprocess.run(
            [docker_bin, "cp", f"{container}:{container_tmp}", str(dump_file)],
            capture_output=True,
            text=True,
        )
        subprocess.run([docker_bin, "exec", container, "rm", "-f", container_tmp])
        if cp_proc.returncode != 0:
            raise RuntimeError(f"docker cp failed (exit {cp_proc.returncode}).")
        return
    raise RuntimeError("Neither compatible host pg_dump nor docker pg_dump succeeded.")


def run_restore(dump_file: Path, db_name: str, conn_info: dict) -> None:
    env = os.environ.copy()
    if conn_info.get("password"):
        env["PGPASSWORD"] = conn_info["password"]
    host_bin = shutil.which("pg_restore") or "/opt/homebrew/bin/pg_restore"
    if is_pg16_binary(host_bin):
        cmd = [
            host_bin,
            "-h", str(conn_info.get("host", "127.0.0.1")),
            "-p", str(conn_info.get("port", "5435")),
            "-U", str(conn_info.get("user", "kunkor")),
            "-d", db_name,
            "-v",
            str(dump_file),
        ]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if proc.returncode == 0:
            return
        raise RuntimeError(f"pg_restore failed (exit {proc.returncode}).")

    container = os.getenv("DOCKER_PG_CONTAINER")
    docker_bin = shutil.which("docker")
    if docker_bin and container:
        container_tmp = f"/tmp/restore_{db_name}.dump"
        # Copy dump to container
        cp_proc = subprocess.run(
            [docker_bin, "cp", str(dump_file), f"{container}:{container_tmp}"],
            capture_output=True,
            text=True,
        )
        if cp_proc.returncode != 0:
            raise RuntimeError(f"docker cp failed (exit {cp_proc.returncode}).")
        cmd = [
            docker_bin,
            "exec",
            "-e", f"PGPASSWORD={conn_info.get('password', 'kunkor_dev_password')}",
            container,
            "pg_restore",
            "-U", str(conn_info.get("user", "kunkor")),
            "-d", db_name,
            container_tmp,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        subprocess.run([docker_bin, "exec", container, "rm", "-f", container_tmp])
        if proc.returncode == 0:
            return
        raise RuntimeError(f"docker pg_restore failed (exit {proc.returncode}).")
    raise RuntimeError("Neither compatible host pg_restore nor docker pg_restore succeeded.")


def execute_drill(
    *,
    backup_keys: BackupKeyProvider | None = None,
    rto_ceiling_seconds: float = DEFAULT_RTO_CEILING_SECONDS,
) -> dict:
    base_dsn = get_base_dsn()
    run_id = uuid4().hex
    source_db = f"kunkor_backup_source_{run_id}_test"
    target_db = f"kunkor_backup_target_{run_id}_test"
    source_url = build_db_url(base_dsn, source_db)
    target_url = build_db_url(base_dsn, target_db)

    if backup_keys is None:
        # Per-run synthetic backup key. The drill never reads real key material.
        backup_kid = "kunkor-backup-v1:backup-drill"
        backup_keys = InMemoryBackupKeyProvider({backup_kid: secrets.token_bytes(32)}, backup_kid)

    phases: dict[str, float] = {}
    created_databases: list[str] = []
    temp_dir: str | None = None
    drill_error: BaseException | None = None
    # Bound before the try block: the success payload below reads them, and mypy
    # must not treat them as possibly-undefined.
    encrypted_file = Path("unset")
    encrypted_size_bytes: int | None = None
    total_recovery_seconds = 0.0
    try:
        # Track only successful allocations; never drop a pre-existing database.
        for db_name in (source_db, target_db):
            create_database(base_dsn, db_name)
            created_databases.append(db_name)
        # 0700 by construction: the decrypted dump lives here, so no other
        # account on the host may read or traverse it.
        temp_dir = tempfile.mkdtemp(prefix="kunkor_backup_drill_")
        os.chmod(temp_dir, 0o700)

        # Step 2: Apply migrations on source
        applied_migrations = apply_migrations(source_url)
        assert applied_migrations >= 5, (
            f"Expected at least 5 migrations applied, got {applied_migrations}"
        )

        # The seed and restore checks share a per-run, in-memory synthetic key.
        # Running the drill as a subprocess never requires application key material.
        kid = "kunkor-field-v1:backup-drill"
        provider = InMemoryKeyProvider({kid: secrets.token_bytes(32)}, kid)
        seed_stats = seed_synthetic_data(source_url, provider=provider)

        # Step 4: Dump source database using pg_dump, then encrypt at rest.
        dump_file = Path(temp_dir) / "kunkor_source.dump"
        encrypted_file = Path(temp_dir) / "kunkor_source.dump.enc"

        src_info = conninfo_to_dict(source_url)
        started = time.perf_counter()
        run_dump(dump_file, source_db, src_info)
        phases["dump"] = time.perf_counter() - started

        dump_size_bytes = dump_file.stat().st_size
        assert dump_size_bytes > 0, "Dump file is empty!"

        # Encrypt the dump, write a sidecar checksum, then remove the plaintext.
        encrypted_file.write_bytes(
            encrypt_backup_bytes(dump_file.read_bytes(), provider=backup_keys)
        )
        write_sidecar(encrypted_file)
        # Record the size now: the temp dir is removed in `finally`, so the
        # success payload cannot stat it later.
        encrypted_size_bytes = encrypted_file.stat().st_size
        dump_file.unlink()

        # Step 5: Verify the sidecar checksum, decrypt, and restore into target.
        started = time.perf_counter()
        verify_sidecar(encrypted_file)
        restored_plain = decrypt_backup_bytes(encrypted_file.read_bytes(), provider=backup_keys)
        dump_file.write_bytes(restored_plain)
        tgt_info = conninfo_to_dict(target_url)
        run_restore(dump_file, target_db, tgt_info)
        phases["restore"] = time.perf_counter() - started

        # Step 6: Verify exact fingerprints using verify_restore.fingerprint()
        started = time.perf_counter()
        source_fp = fingerprint(source_url)
        target_fp = fingerprint(target_url)

        assert source_fp == target_fp, (
            f"Fingerprint mismatch between source and restored databases!\n"
            f"Source: {source_fp}\nTarget: {target_fp}"
        )
        phases["verify"] = time.perf_counter() - started

        # Restore-time recovery objective: dump+restore+verify must fit the budget.
        total_recovery_seconds = phases["dump"] + phases["restore"] + phases["verify"]
        if total_recovery_seconds > rto_ceiling_seconds:
            raise AssertionError(
                f"Recovery time {total_recovery_seconds:.3f}s exceeded the ceiling "
                f"of {rto_ceiling_seconds:.3f}s."
            )

        # Step 7: Verify runtime functionality on restored database
        with psycopg.connect(target_url) as conn:
            with conn.cursor() as cur:
                # Read and authenticate restored ciphertext with its original row ID.
                cur.execute("SELECT id, first_name_enc FROM students ORDER BY telegram_chat_id")
                student_names = [
                    decrypt_field("students", "first_name", student_id, envelope, provider=provider)
                    for student_id, envelope in cur.fetchall()
                ]
                assert student_names == ["دانش‌آموز الف", "دانش‌آموز ب"]

                # Query study plans
                cur.execute("SELECT COUNT(*) FROM study_plans;")
                plan_count = cur.fetchone()
                assert plan_count is not None and plan_count[0] == 2

                # Test insert on restored audit_events
                cur.execute(
                    """
                    INSERT INTO audit_events (action, resource_type, metadata)
                    VALUES ('restore_drill.verification', 'system', '{"verified": true}'::jsonb)
                    RETURNING id;
                    """
                )
                inserted = cur.fetchone()
                assert inserted is not None
                inserted_id = inserted[0]
                assert inserted_id is not None

                # Verify append-only trigger still active and rejects UPDATE on restored DB
                try:
                    cur.execute(
                        "UPDATE audit_events SET action = 'tampered' WHERE id = %s;",
                        (inserted_id,),
                    )
                    raise AssertionError(
                        "Append-only trigger failed to reject UPDATE on restored database!"
                    )
                except psycopg.Error as exc:
                    assert "append-only" in str(exc).lower()

            conn.commit()
    except BaseException as exc:
        drill_error = exc
        raise
    finally:
        cleanup_errors: list[str] = []
        for db_name in reversed(created_databases):
            try:
                drop_database(base_dsn, db_name)
            except Exception as exc:
                cleanup_errors.append(f"database {db_name}: {type(exc).__name__}")
        if temp_dir is not None:
            try:
                shutil.rmtree(temp_dir)
            except Exception as exc:
                cleanup_errors.append(f"temporary dump directory: {type(exc).__name__}")
        if cleanup_errors:
            message = "Backup drill cleanup failed: " + "; ".join(cleanup_errors)
            if drill_error is None:
                raise RuntimeError(message)
            drill_error.add_note(message)
            logger.warning("%s", message)

    return {
        "status": "PASS",
        "drill_timestamp": datetime.now(timezone.utc).isoformat(),
        "source_database": source_db,
        "target_database": target_db,
        "dump_format": "pg_dump -Fc (custom compressed)",
        "dump_size_bytes": dump_size_bytes,
        "encrypted_artifact_bytes": encrypted_size_bytes,
        "backup_encryption": "AES-256-GCM (kunkor-backup-v1)",
        "artifact_checksum_verified": True,
        "applied_migrations": applied_migrations,
        "seeded_records": seed_stats,
        "tables_fingerprinted": len(source_fp) - 2,
        "fingerprint_sha256_match": True,
        "triggers_verified_match": source_fp["_triggers"] == target_fp["_triggers"],
        "constraints_verified_match": source_fp["_constraints"] == target_fp["_constraints"],
        "restored_runtime_query_test": "PASS",
        "restored_append_only_enforcement_test": "PASS",
        "phase_duration_ms": {name: round(seconds * 1000, 3) for name, seconds in phases.items()},
        "recovery_total_ms": round(total_recovery_seconds * 1000, 3),
        "rto_ceiling_ms": round(rto_ceiling_seconds * 1000, 3),
        "rto_within_ceiling": True,
    }


if __name__ == "__main__":
    result = execute_drill()
    print(json.dumps(result, indent=2, ensure_ascii=False))
