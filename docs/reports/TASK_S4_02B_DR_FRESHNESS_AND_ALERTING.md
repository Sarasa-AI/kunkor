# TASK-S4-02b — DR, backup freshness and alerting

**Status:** local verification complete on disposable PG16; remote CI, merge and
any off-site deployment are separate, unapproved gates.

## 1. What this task adds

| File | Change |
| --- | --- |
| `services/api/app/core/backup_encryption.py` | new — AES-256-GCM backup envelope, separate key namespace, `.sha256` sidecar |
| `services/api/app/core/alerts.py` | new — `AlertSink` protocol, in-memory/no-op/file sinks, `dispatch()` |
| `services/api/scripts/check_backup_freshness.py` | new — manifest freshness check, exit 1 on stale/missing/invalid |
| `services/api/scripts/execute_backup_restore_drill.py` | encrypt + checksum + 0700 temp dir + timed phases + RTO ceiling |
| `services/api/app/core/config.py` | `KUNKOR_BACKUP_KEYS`, `KUNKOR_BACKUP_KEY_CURRENT` |
| `services/api/tests/test_backup_encryption_and_alerts.py` | new — 36 tests |
| `services/api/tests/test_backup_restore.py` | 7 tests, expanded from 1 |
| `docs/PHASE_8_RELEASE_READINESS.md` | DR verdict corrected; off-site remains OPEN |
| `docs/PHASE_6_SECURITY_REGISTER.md` | S4-02b item added |

## 2. Key separation (the important invariant)

A backup file contains every table — including the encrypted field envelopes and
the operational identifiers the field keys do not protect. Reusing
`KUNKOR_FIELD_KEYS` would mean one leaked key exposes both live column values and
every archived copy.

- Backup keys come only from `KUNKOR_BACKUP_KEYS` / `KUNKOR_BACKUP_KEY_CURRENT`.
- Backup key ids use the prefix `kunkor-backup-v1:`; field ids use
  `kunkor-field-v1:`.
- The backup provider **rejects** a field id; the field provider **rejects** a
  backup id.
- The AAD domain separator differs: `kunkor-backup\x00` vs the field envelope's
  table/field/row-id binding.

Both directions are covered by tests, so a misconfiguration fails rather than
silently reusing a key.

## 3. Envelope and integrity

```
[version = 1][kid length][kid bytes][nonce 12][ciphertext || tag 16]
```

One AEAD message for the whole artifact. A truncated or tampered file cannot
authenticate. Before decrypt the sidecar `.sha256` is verified; a missing
artifact, missing sidecar, malformed sidecar, or a checksum mismatch all fail
closed **before** `pg_restore` runs.

The decrypted dump exists only inside a `0700` temporary directory, which the
drill removes in `finally` together with both disposable databases.

**Known limit, stated rather than hidden:** the artifact is held in memory while
encrypting. Fine for the drill and for backup artifacts inside the host's memory
budget; streaming AEAD for multi-gigabyte dumps is a follow-up.

## 4. Timed recovery

`execute_drill()` records per-phase duration and asserts an RTO ceiling
(`rto_ceiling_seconds`, default 120.0, `DEFAULT_RTO_CEILING_SECONDS`). Exceeding it
raises, and cleanup still runs — proven by a test that tightens the ceiling to
~1 µs and then checks no databases were left.

Real run on PG16:

```
"phase_duration_ms": {"dump": 73.41, "restore": 113.484, "verify": 20.203},
"recovery_total_ms": 207.097,
"rto_ceiling_ms": 120000.0,
"rto_within_ceiling": true,
"encrypted_artifact_bytes": 122320,
"dump_size_bytes": 122261,
"artifact_checksum_verified": true,
"backup_encryption": "AES-256-GCM (kunkor-backup-v1)"
```

## 5. Freshness check

`scripts/check_backup_freshness.py --manifest <path> --max-age-hours <n>`

Exit 1 on: stale, missing manifest, missing artifact, malformed manifest, naive
timestamp, invalid `sha256` field, or checksum mismatch against a listed artifact.
Exit 0 only when the newest listed artifact is inside the window and verified.
On failure it dispatches an `Alert` through the sink (`backup.stale`,
`backup.missing`, `backup.checksum_mismatch`, `backup.invalid_manifest`).

## 6. Alert sinks

`AlertSink` protocol; `NoopAlertSink`, `InMemoryAlertSink`, `FileAlertSink`
(append-only JSONL). `dispatch()` converts a raising sink into `False` so a
transport failure never masks the check result. **No live paging transport,
on-call routing or off-site schedule is implemented** — that stays behind D-05.

## 7. Local verification (disposable PG16, arm64)

| Gate | Result |
| --- | --- |
| `pytest -v` | **579 passed, 0 skipped** |
| 7 role-isolation tests | all passed |
| 5 backup-cleanup tests | all passed |
| new S4-02b tests | 36 + 7 = 43 |
| `ruff check .` | pass |
| `mypy app` | `Success: no issues found in 50 source files` |
| migrations | 17 applied on test + role DBs |

Negative and regression coverage:

- `.sha256` tamper → checksum mismatch; missing sidecar → fail closed; missing
  artifact → fail closed; malformed sidecar → fail closed
- ciphertext tamper → `BackupIntegrityError: authentication`
- truncated envelope → rejected
- wrong backup key → rejected, no plaintext leak
- field kid offered as backup key → rejected
- backup kid offered as field key → rejected
- backup provider with only field settings → fails (ignores `KUNKOR_FIELD_KEYS`)
- freshness: fresh ok, stale, missing manifest, missing artifact, invalid JSON,
  empty artifacts, naive timestamp, checksum mismatch
- RTO: tight ceiling fails; cleanup still removes both databases
- AlertSink: in-memory ordering, no-op, JSONL file content, raising sink → `False`
- drill: default and explicit backup key provider; password-free output

## 8. Honest gaps

- **Off-site target, retention schedule, restore rehearsal from that copy, and
  on-call escalation are OPEN** under D-05 (hosting). Nothing here claims them.
- The alert transport is offline-only by design; a real pager integration needs
  credentials and a provider decision.
- The drill remains loopback-only synthetic data; it does not authenticate against
  a production backup store.
- Encryption buffers the artifact in memory (see §3).

## 9. Scope boundaries

No `apps/web` change, no migration, no dependency change (`cryptography==51.0.1`
already pinned). No live 9router or Telegram call. `docker-compose*.yml` untouched.
