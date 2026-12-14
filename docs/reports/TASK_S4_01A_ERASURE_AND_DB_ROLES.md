# TASK-S4-01a — Student erasure coverage and DB role hardening

Local candidate on `feat/task-s4-01a-erasure-and-db-roles`, based on `c608106`
(post-merge `origin/main`, PR #1–#10 closed). This work is **local only**: no push
and no merge without explicit sign-off, so no post-merge CI evidence exists yet.

## 1. What was actually broken on the baseline

The task named the `ai_daily_usage.scope_key` gap. Auditing the real schema on PG16
surfaced three further defects in the same code path, all of which are closed here:

| # | Defect | Impact |
|---|--------|--------|
| 1 | `ai_daily_usage.scope_key = 'student:<uuid>'` was never deleted (no foreign key) | A durable per-student pseudo-identifier survived erasure |
| 2 | Transport dedup markers (`student_id IS NULL`) kept the subject UUID and message text in `response_body` | Subject link and message content survived erasure |
| 3 | `audit_events` redaction was unreachable — the append-only guard raised on every `UPDATE` | Erasing any student owning a `student.identity.created` event aborted with `42501` and rolled the whole erasure back |
| 4 | Student history on `study_plans` / `study_plan_items` could not be deleted; `study_plan_items` was pruned via a join on the plan rather than its own `student_id` | Erasure could not complete for real students with plan history |

Defect 3 is the significant one: erasure was **not working at all** for a real
student, because every student is created through `get_or_create_student`, which
writes an audit event in the same transaction.

## 2. Student-linked table inventory

Enumerated from `information_schema.columns` on a fully migrated PG16 database, plus
derived (non-foreign-keyed) carriers found by reading the write paths.

| Table | Carrier | Handled by |
|-------|---------|------------|
| `students` | `id` (root) | delete |
| `intake_sessions` | `student_id` FK | delete |
| `study_plans` | `student_id` FK | delete (append-only exemption) |
| `study_plan_items` | `student_id` FK + `plan_id` | delete by own `student_id` |
| `daily_progress_logs` | `student_id` FK | delete (append-only exemption) |
| `outbox_events` | `student_id` | delete |
| `idempotency_keys` | `student_id` | delete |
| `entitlements` | `student_id` | delete |
| `retention_erasure_authorizations` | `student_id` (no FK by design) | delete in-transaction |
| **`ai_daily_usage`** | **`scope_key = 'student:<uuid>'` (no FK)** | **delete — the named gap** |
| `audit_events` | `student_id`, `actor_user_id`, `metadata`, `resource_id` | redact in place, keep envelope |
| **`idempotency_keys` (transport)** | **`response_body->>'student_id'` with `student_id IS NULL`** | **scrub payload, keep marker** |

Preserved deliberately: `ai_daily_usage.scope_key = 'global'` aggregates, `feature_flags`,
the whole content catalogue, `content_audit_events` (content-owner actions, not student
data), and the non-identifying `student.retention_erasure` receipt.

## 3. Hardening delivered

- **Schema qualification.** All five trigger/erasure functions reference every relation
  as `public.<name>`; `search_path` is `pg_catalog, pg_temp` with no implicit `public`.
- **Constant-time comparison.** `public.retention_digest_matches(bytea, bytea)` decodes
  the stored hex commitment and folds the full 32-byte XOR difference with no early
  exit; wrong-length input fails closed. `REVOKE`d from `PUBLIC`.
- **Single lock order.** The erasure takes the quota advisory lock `(110031, 5)` first,
  and takes it **again after the counter cleanup**, so a reservation already waiting on
  the lock drains before the erasure commits, observes the deleted student, and refuses
  instead of recreating the counter. `reserve_daily_attempt` performs its identity check
  *after* acquiring the lock, which is what makes that ordering sound.
- **Least-privilege roles.** `scripts/runtime_roles.sql` fails closed unless both roles
  exist as fresh, unprivileged, member-of-nothing, owner-of-nothing logins. It then
  revokes `CREATE` on `public`, revokes all table/sequence/function grants, and re-grants
  only the real application paths. The runtime role gets no `DELETE` anywhere and no
  `UPDATE` on append-only history; the operator gets `INSERT` on the ledger plus one
  column `SELECT`, and `EXECUTE` on the erasure function only.
- **Application guard.** Admin entitlement grant now returns `404` for an unknown
  student instead of writing an audit row that names a nonexistent subject (the audit
  trail is append-only, so such a row could never be corrected).

## 4. Regression tests added

| File | Tests | Proves |
|------|-------|--------|
| `tests/test_erasure_coverage.py` | 8 | Zero leftover rows across the 14-probe inventory; aggregates and other students preserved; receipt envelope intact; unauthorized caller reaches nothing; rollback leaves counters intact; digest comparison detects all 32 single-bit differences |
| `tests/test_concurrency_and_replay.py` | 7 | One winner for concurrent erasure; no token replay; one winner for concurrent idempotency keys with no hash overwrite; quota contention stops at the cap; reservation racing erasure never resurrects a counter |
| `tests/test_runtime_role_isolation.py` | 7 | Non-superuser runtime role succeeds on real write paths and is denied superuser/DDL/`DELETE`/audit mutation/ledger/erasure; operator files an authorization, cannot tamper, and executes a real erasure |

`tests/test_ai_usage.py` gained a `quota_students` fixture and one new regression
(`test_reservation_requires_a_live_student`); its four durable-quota tests previously
used random UUIDs as students, which is no longer a valid premise now that a counter
may only exist for a live identity.

`tests/test_retention.py` was updated to the new contract: the ledger row is deleted
rather than left consumed, and the receipt reports `policy_version`
`6.0_erasure_coverage`.

## 5. Local gates

All gates run on an isolated loopback PG16 cluster (Homebrew `postgresql@16` 16.16,
port 5441, temp data dir under `/tmp`), with `NINEROUTER_ENABLED=False` and
`TELEGRAM_DELIVERY_ENABLED=False`.

| Gate | Result |
|------|--------|
| `pytest` | **487 passed, 0 failed, 0 skipped** (464 baseline + 23 new) |
| `ruff check .` | clean |
| `mypy app` | `Success: no issues found in 47 source files` |
| `make authz-matrix` | 52 routes, 100% |
| `make import-check` | 0 violations |
| `make migrate-check` | 14 migrations, full `up -> down -> up` |
| `git diff --check` | clean (no whitespace errors) |
| Redaction artifacts | 0 in tracked files |
| `gitleaks` | see §7 |

Test-count arithmetic: 464 (verified baseline) + 8 (erasure coverage) + 7 (concurrency
and replay) + 7 (role isolation) + 1 (live-student reservation) = **487**.

PG16 backup/restore drill and all five `test_harness_db_cleanup.py` cases are included
in that 487, because the local cluster is PG16 with PG16 client tools on `PATH`.

## 6. Migration

`0014_erasure_coverage.{up,down}.sql`. The down migration restores the exact `0006` and
`0012` bodies, grants and function signatures, so the round-trip is symmetric.
Applied migrations `0006` and `0012` are byte-identical to `c608106`; no applied
migration was rewritten.

## 7. Deliberately still open

Honest status is recorded in `docs/PHASE_6_SECURITY_REGISTER.md`:

- **Item 1 — independent external security review: OPEN.** Cannot be closed by any
  local test.
- **Item 5 — production role verification: PARTIAL.** Proven on isolated PG16 only;
  inspecting the real production cluster's role catalogue remains open.
- **Item 6 — formal threat model: OPEN.** Needs a human security owner.
- Live `9router` calls and live Telegram `sendMessage` remain disabled; no phone-number
  collection was added; field encryption (`TASK-S4-01b`) and cumulative daily token caps
  (`TASK-S4-02a`) were **not** pulled into this diff.

## 8. Scope discipline

Deliberately out of scope, per the approved Stage 4 PR sequence: field encryption,
cumulative daily token caps and worker recovery, DR/alerting, CI security and production
images, and the minimal student WebApp.
