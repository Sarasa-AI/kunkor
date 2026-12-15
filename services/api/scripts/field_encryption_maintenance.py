r"""Offline field encryption verification/backfill (0015) and rotation (0015 or 0016).

Run from services/api with all app writers/workers and schema migration jobs
stopped. Take and test a backup first. Provision a separate maintenance login
with SET ROLE access to the protected tables' owner, or use the owner directly.
Never grant that access to the runtime or retention operator login.

    KUNKOR_ENV_FILE= python -m scripts.field_encryption_maintenance backfill \
        --database DB --execute
    KUNKOR_ENV_FILE= python -m scripts.field_encryption_maintenance rotate \
        --database DB --execute

Set KUNKOR_FIELD_MAINTENANCE_DSN explicitly via the secret store; the runtime DSN
is not a fallback. For rotation, load both key generations in KUNKOR_FIELD_KEYS
and set KUNKOR_FIELD_KEY_CURRENT to the destination key. Keep old keys until the
full scan succeeds, all writers are switched, and no retained backup needs them.
Run `verify --database DB` after backfill and before 0016, while writers remain
stopped. Neither command overwrites a legacy/ciphertext disagreement. Repeat
an interrupted operation: batches commit separately, and verified current
values are not rewritten.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row, tuple_row

if TYPE_CHECKING:
    from app.core.field_encryption import KeyProvider


class MaintenanceError(RuntimeError):
    """Maintenance precondition or invariant failure (message is safe to print)."""


Mode = Literal["backfill", "rotate", "verify"]
_JSON_FIELDS = frozenset({"slots", "intake_slots", "raw_proposal", "payload"})


def _schema_stage(conn: psycopg.Connection[Any], fields: dict[str, tuple[str, ...]]) -> bool:
    """Check effective ownership and actual columns, not migration ledger entries."""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            """
            SELECT c.relname, pg_catalog.pg_get_userbyid(c.relowner) = CURRENT_USER,
                   a.attname, a.atttypid = 'pg_catalog.bytea'::pg_catalog.regtype, a.attnotnull
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
            WHERE n.nspname = 'public' AND c.relname = ANY(%s) AND c.relkind = 'r'
              AND a.attnum > 0 AND NOT a.attisdropped
            """,
            (list(fields),),
        )
        columns = {
            (table, column): (is_owner, is_bytea, not_null)
            for table, is_owner, column, is_bytea, not_null in cur.fetchall()
        }

    legacy_flags: set[bool] = set()
    for table, table_fields in fields.items():
        for field in table_fields:
            enc = columns.get((table, f"{field}_enc"))
            if enc is None or not enc[1]:
                raise MaintenanceError("Expected encrypted columns from migration 0015 or 0016.")
            if not enc[0]:
                raise MaintenanceError("Effective database role must own all protected tables.")
            legacy = (table, field) in columns
            legacy_flags.add(legacy)
            if enc[2] != (not legacy and field in _JSON_FIELDS):
                raise MaintenanceError("Unexpected encrypted column nullability.")
    if len(legacy_flags) != 1:
        raise MaintenanceError("Partial field encryption schema.")
    return legacy_flags.pop()


def _legacy_value(field: str, value: Any) -> Any:
    if value is None or field not in _JSON_FIELDS:
        return value
    decoded = json.loads(value)
    if decoded is None:
        # SQL NULL and JSON null are distinct. The shared codec reserves Python
        # None for SQL NULL, so it cannot encode a standalone JSON null.
        raise MaintenanceError("A required legacy JSON field holds an unsupported JSON null.")
    # Do not drop precise legacy JSONB numbers silently when the Python codec
    # reads fractional numbers as binary floats.
    if not _same_value(json.loads(value, parse_float=Decimal), decoded):
        raise MaintenanceError("A legacy JSON number cannot be represented by the field codec.")
    return decoded


def _same_value(left: Any, right: Any) -> bool:
    # JSONB considers 1, 1.0 and 1e0 equal; Python == also merges booleans and
    # numbers. Preserve the boolean distinction and compare numbers exactly.
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, (int, float, Decimal)) and isinstance(right, (int, float, Decimal)):
        return Decimal(str(left)) == Decimal(str(right))
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_same_value(a, b) for a, b in zip(left, right))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same_value(left[k], right[k]) for k in left)
    return bool(left == right) if type(left) is type(right) else False


def _replacement(
    mode: Mode,
    table: str,
    field: str,
    row_id: UUID,
    envelope: bytes | None,
    legacy_value: Any,
    *,
    legacy: bool,
    keys: KeyProvider,
    current_kid: str,
) -> bytes | None:
    from app.core.field_encryption import decrypt_field, encrypt_field, envelope_kid

    if envelope is None:
        value = legacy_value
        if value is None:
            if field in _JSON_FIELDS:
                raise MaintenanceError("Required field value is missing.")
            return None
        if mode != "backfill":
            raise MaintenanceError("Encrypted field is missing; run backfill before proceeding.")
    else:
        value = decrypt_field(table, field, row_id, envelope, provider=keys)
        if value is None:
            raise MaintenanceError("Unexpected encrypted null value.")
        if legacy and not _same_value(value, legacy_value):
            raise MaintenanceError("Legacy and encrypted field values disagree; no overwrite made.")
        if mode != "rotate" or envelope_kid(envelope) == current_kid:
            return None

    replacement = encrypt_field(table, field, row_id, value, provider=keys)
    if replacement is None or envelope_kid(replacement) != current_kid:
        raise MaintenanceError("Field encryption failed or the configured current key changed.")
    if not _same_value(decrypt_field(table, field, row_id, replacement, provider=keys), value):
        raise MaintenanceError("Field encryption round-trip verification failed.")
    return replacement


def maintain_fields(
    conn: psycopg.Connection[Any],
    mode: Mode,
    *,
    provider: KeyProvider | None = None,
    batch_size: int = 500,
) -> dict[str, int]:
    """Backfill, rotate, or verify using an idle owner connection.

    Return changed row counts for backfill/rotate or checked row counts for verify.

    Use an offline database. Row locks prevent a stale read/write in each batch;
    they cannot make this cross-transaction scan complete with concurrent writers.
    The helper owns transaction boundaries and never commits the caller's work.
    """
    from app.core.field_encryption import PROTECTED_FIELDS, key_provider

    if mode not in ("backfill", "rotate", "verify"):
        raise MaintenanceError("Unknown field maintenance mode.")
    if not 1 <= batch_size <= 10_000:
        raise MaintenanceError("Batch size must be between 1 and 10000.")
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise MaintenanceError("An idle database connection is required.")

    keys = provider if provider is not None else key_provider()
    current_kid = keys.current_kid()
    with conn.transaction():
        legacy = _schema_stage(conn, dict(PROTECTED_FIELDS))
        if mode != "rotate" and not legacy:
            raise MaintenanceError("Legacy verification/backfill requires migration 0015.")

    counts: dict[str, int] = dict.fromkeys(PROTECTED_FIELDS, 0)
    for table, fields in PROTECTED_FIELDS.items():
        table_ref = sql.Identifier("public", table)
        select_columns: list[sql.Composable] = [sql.Identifier("id")]
        for field in fields:
            select_columns.append(sql.Identifier(f"{field}_enc"))
            if legacy:
                select_columns.append(
                    sql.SQL("{}::pg_catalog.text AS {}").format(
                        sql.Identifier(field), sql.Identifier(field)
                    )
                )
        select_batch = sql.SQL("SELECT {columns} FROM {table} {where} ORDER BY id LIMIT %s{lock}")
        after_id: UUID | None = None
        while True:
            # No SKIP LOCKED: do not declare completion while a row was skipped.
            where = sql.SQL("WHERE id > %s") if after_id is not None else sql.SQL("")
            params = (after_id, batch_size) if after_id is not None else (batch_size,)
            changed = 0
            with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                if mode == "verify":
                    cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(
                    select_batch.format(
                        columns=sql.SQL(", ").join(select_columns),
                        table=table_ref,
                        where=where,
                        lock=sql.SQL("") if mode == "verify" else sql.SQL(" FOR UPDATE"),
                    ),
                    params,
                )
                rows = cur.fetchall()
                if not rows:
                    break
                for row in rows:
                    updates: dict[str, bytes] = {}
                    for field in fields:
                        enc_column = f"{field}_enc"
                        replacement = _replacement(
                            mode,
                            table,
                            field,
                            row["id"],
                            row[enc_column],
                            _legacy_value(field, row[field]) if legacy else None,
                            legacy=legacy,
                            keys=keys,
                            current_kid=current_kid,
                        )
                        if replacement is not None:
                            updates[enc_column] = replacement
                    if updates:
                        assignments = sql.SQL(", ").join(
                            sql.SQL("{} = %s").format(sql.Identifier(column)) for column in updates
                        )
                        query = sql.SQL("UPDATE {} SET {} WHERE id = %s")
                        cur.execute(
                            query.format(table_ref, assignments), (*updates.values(), row["id"])
                        )
                        if cur.rowcount != 1:
                            raise MaintenanceError("Expected one row to receive ciphertext.")
                        changed += 1
                after_id = rows[-1]["id"]
            counts[table] += len(rows) if mode == "verify" else changed
    return counts


def backfill(
    dsn: str, *, batch_size: int = 500, provider: KeyProvider | None = None
) -> dict[str, int]:
    """Fill missing ciphertext at 0015 and compare previously encrypted values."""
    with psycopg.connect(dsn) as conn:
        return maintain_fields(conn, "backfill", provider=provider, batch_size=batch_size)


def rewrap(
    dsn: str, *, batch_size: int = 500, provider: KeyProvider | None = None
) -> dict[str, int]:
    """Authenticate existing envelopes and rotate to the provider's current key."""
    with psycopg.connect(dsn) as conn:
        return maintain_fields(conn, "rotate", provider=provider, batch_size=batch_size)


def verify(
    dsn: str, *, batch_size: int = 500, provider: KeyProvider | None = None
) -> dict[str, int]:
    """Check complete authenticated equality with 0015 plaintext; never write."""
    with psycopg.connect(dsn) as conn:
        return maintain_fields(conn, "verify", provider=provider, batch_size=batch_size)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("mode", choices=("backfill", "rotate", "verify"))
    parser.add_argument("--database", required=True, help="Expected database name")
    parser.add_argument("--role", help="Explicit table owner role to assume via SET ROLE")
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--execute", action="store_true", help="Authorize writes with workers off")
    args = parser.parse_args(argv)
    if args.mode != "verify" and not args.execute:
        parser.error("--execute is required; stop application writers and workers first")

    os.environ.setdefault("KUNKOR_ENV_FILE", "")  # No incidental local .env for the offline CLI.
    try:
        dsn = os.getenv("KUNKOR_FIELD_MAINTENANCE_DSN", "")
        if not dsn.strip():
            raise MaintenanceError("Set KUNKOR_FIELD_MAINTENANCE_DSN explicitly.")
        with psycopg.connect(dsn, autocommit=True) as conn:
            info = conn.execute("SELECT pg_catalog.current_database(), SESSION_USER").fetchone()
            if info is None or info[0] != args.database:
                raise MaintenanceError("Connected database does not match --database.")
            if info[1] in {"kunkor_runtime", "kunkor_operator"}:
                raise MaintenanceError("Use a separately provisioned maintenance login.")
            if args.role:
                conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(args.role)))
            counts = maintain_fields(conn, args.mode, batch_size=args.batch_size)
    except MaintenanceError as exc:
        print(f"Field maintenance failed: {exc}", file=sys.stderr)
        return 1
    except Exception:
        # Database/codec exceptions may contain diagnostics with sensitive values.
        print("Field maintenance failed: check the target, schema and keyring.", file=sys.stderr)
        return 1
    count_label = "rows_checked" if args.mode == "verify" else "rows_changed"
    print(json.dumps({"mode": args.mode, count_label: counts}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
