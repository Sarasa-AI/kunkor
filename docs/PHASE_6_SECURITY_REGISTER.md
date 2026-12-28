# Phase 6 — Security Follow-Up Register

**Status:** Active  
**As of:** `68ddf61` (`TASK-S4-01b` merged) + local `TASK-S4-02a` candidate
**Governing Standard:** ADR-0005, D-11 Principle 4 (Defense-in-Depth)

> **Closure rule.** An item is only `CLOSED` when a committed regression test or a
> reproducible local command proves it on real PostgreSQL 16. Anything requiring an
> external party, a live provider, or the production cluster stays `OPEN`.

---

## Prioritized Security Items

| # | Priority | Item | Risk & Rationale | Verification / Remediation Needed | Blocks Synthetic Testing? | Blocks Controlled Pilot? | Blocks Production Release? |
|---|----------|------|------------------|-----------------------------------|---------------------------|--------------------------|----------------------------|
| 1 | **P1 (High)** | **Independent External Security Review** | Unknown blind spots in retention privilege boundary, trigger state machine, and transaction binding. Automated tests verify model behavior, not subtle PostgreSQL implementation quirks. | Engage qualified third-party firm for penetration test and formal review of migration 0006 and retention architecture. | ❌ No | ⚠️ Recommended | ✅ **Yes** |
| 2 | **P2 (Medium)** | **Schema-Qualify Table Reference in Trigger** | `prevent_append_only_mutation` referenced `retention_erasure_authorizations` without an explicit `public.` prefix. Safe due to locked `search_path`, but violated strict defense-in-depth. | **CLOSED** in `0014_erasure_coverage`: every relation reference in all five trigger functions and the erasure function is schema-qualified. Round-trip proven by `migrate-check` (14 migrations up/down/up). | ❌ No | ❌ No | ✅ **Yes** |
| 3 | **P2 (Medium)** | **Constant-Time Token Comparison** | Preimage hash comparison used the SQL `=` operator instead of a constant-time comparison. | **CLOSED** in `0014_erasure_coverage`: `public.retention_digest_matches(bytea, bytea)` accumulates the full 32-byte XOR difference with no early exit; the erasure function compares through it. `test_retention_digest_matches_is_constant_time_semantics` asserts all 32 single-bit differences are detected. | ❌ No | ❌ No | ⚠️ Recommended |
| 4 | **P2 (Medium)** | **Concurrent Authorization / Replay Testing** | Two parallel erasure requests for one student could race on `active_in_transaction_id` before consumption. | **CLOSED** for the offline-verifiable cases in `tests/test_concurrency_and_replay.py`: concurrent erasure yields exactly one winner, a consumed token cannot be replayed, concurrent idempotency keys yield one winner, and quota contention never exceeds its cap or resurrects a counter for an erased identity. | ❌ No | ⚠️ Recommended | ✅ **Yes** |
| 5 | **P2 (Medium)** | **Production Role & Effective Privilege Verification** | In staging/production the role may not exist, or may hold excessive grants; non-superuser execution was not proven. | **PARTIAL.** `scripts/runtime_roles.sql` now fails closed unless two fresh unprivileged roles exist, and `tests/test_runtime_role_isolation.py` proves on isolated PG16 that the runtime role succeeds on the real write paths and is denied superuser, DDL, `DELETE`, audit mutation, and the erasure boundary, while the operator can file an authorization and execute one erasure. **Still OPEN:** verification against the *actual* production cluster and its role catalogue. | ❌ No | ⚠️ Recommended | ✅ **Yes** |
| 6 | **P3 (Low)** | **Formal Threat Model (STRIDE/LINDDUN)** | Architecture references security principles (D-11) and ADRs, but lacks structured threat model documenting assets, threat actors, attack vectors, and mitigations. | Produce formal threat model document for consultation, planning, and retention subsystems using STRIDE/LINDDUN methodology. | ❌ No | ❌ No | ⚠️ Recommended |
| 7 | **P1 (High)** | **Incomplete Student Erasure Coverage** | Student erasure did not clear `ai_daily_usage.scope_key = 'student:<uuid>'`, which has no foreign key and therefore survived as a durable per-student pseudo-identifier. Transport deduplication markers (`student_id IS NULL`) could also retain the subject UUID and message text in `response_body`. Separately, audit redaction could never succeed, so erasing any student that owned a `student.identity.created` event raised `42501` and rolled back. | **CLOSED** in `0014_erasure_coverage`: the erasure function deletes the per-student quota counter, scrubs subject references out of transport dedup payloads while keeping the markers, and the append-only guard now permits the sanctioned audit redaction and student-linked history removal inside the authorized transaction. `tests/test_erasure_coverage.py` asserts a zero-row result for the complete inventory. | ❌ No | ⚠️ Recommended | ✅ **Yes** |
| 8 | **P1 (High)** | **Student Field Encryption** | A database snapshot can expose private intake and messages. | **PARTIAL:** Tier A/B application encryption; production key custody, storage/media controls and deployment verification remain open. | ❌ No | ⚠️ Review | ✅ **Yes** |

---

## Detailed Item Profiles

### Item 1: Independent External Security Review
- **Priority:** P1 (High)
- **Component:** PostgreSQL retention architecture (`migration 0006`, `scripts/student_retention.py`)
- **Risk:** Agent review cannot substitute for independent security expertise. Undiscovered vulnerabilities in privilege boundaries could lead to unauthorized data erasure or append-only log tampering.
- **Remediation:** Scope third-party engagement: (1) privilege boundary testing, (2) transaction isolation and race conditions, (3) SQL injection vectors via GUC or dynamic SQL, (4) backup/restore integrity.
- **Gate Impact:** Does not block synthetic tests. Recommended before pilot. **Blocks production release.**

### Item 2: Schema-Qualify Table Reference in Trigger — **CLOSED**
- **Priority:** P2 (Medium)
- **Component:** `services/api/migrations/0014_erasure_coverage.up.sql`
- **Resolution:** `prevent_append_only_mutation`, `prevent_retention_auth_tampering`, `prevent_study_plan_rewrite`, `prevent_study_plan_item_rewrite` and `execute_student_retention_erasure` now reference every relation as `public.<name>`, so no lookup depends on `search_path` precedence. Applied migrations `0006` and `0012` were left byte-identical.
- **Proof:** `make migrate-check` — 14 migrations, full `up -> down -> up` symmetry.

### Item 3: Constant-Time Token Comparison — **CLOSED**
- **Priority:** P2 (Medium)
- **Component:** `0014_erasure_coverage.up.sql::public.retention_digest_matches`
- **Resolution:** the stored hex commitment is decoded and compared through a fixed 32-iteration XOR accumulator with no early exit, instead of the SQL `=` operator. Non-32-byte input fails closed.
- **Proof:** `test_retention_digest_matches_is_constant_time_semantics` asserts equality, inequality, wrong-length rejection, and that each of the 32 individual bit differences is detected.

### Item 4: Concurrent Authorization / Replay Testing — **CLOSED (offline-verifiable scope)**
- **Priority:** P2 (Medium)
- **Component:** `tests/test_concurrency_and_replay.py`
- **Resolution:** deterministic races driven by `threading.Barrier` and explicit locks rather than sleeps. Covered: two concurrent erasures of one student produce exactly one winner; a consumed token cannot be replayed; concurrent identical idempotency keys produce exactly one winner and losing racers never overwrite the winner's hash; quota contention stops exactly at the cap; and a reservation racing an erasure never resurrects the student's counter row.
- **Residual:** adversarial testing against the deployed cluster's connection pool remains part of the external review (Item 1).

### Item 5: Production Role & Effective Privilege Verification — **PARTIAL**
- **Priority:** P2 (Medium)
- **Component:** `services/api/scripts/runtime_roles.sql`, `tests/test_runtime_role_isolation.py`
- **Resolution:** the provisioning script now raises unless both `kunkor_runtime` and `kunkor_operator` exist as fresh roles that are non-superuser, cannot create databases/roles, cannot replicate, cannot bypass RLS, own nothing in the database, and belong to no other role. Grants are then least-privilege: the runtime role receives no `DELETE` anywhere and no `UPDATE` on append-only history; the operator may only `INSERT` an authorization and `SELECT` its id.
- **Proof on isolated PG16:** the runtime role completes the real application write paths and is denied superuser, DDL, `DELETE`, audit mutation, ledger reads, and the erasure function. The operator files an authorization, is denied ledger `UPDATE`/`DELETE`, and can execute a real erasure to completion without superuser.
- **Still OPEN:** inspection of the actual production cluster's role catalogue and effective privileges.

### Item 6: Formal Threat Model
- **Priority:** P3 (Low)
- **Component:** Documentation (`docs/THREAT_MODEL.md`)
- **Risk:** Without a structured threat model, future feature additions (e.g., Phase 7 pilot, Phase 8 release) may inadvertently introduce architectural vulnerabilities that violate D-11 principles.
- **Remediation:** Document STRIDE analysis covering:
  - Spoofing (Telegram identity, webhook secrets, operator credentials)
  - Tampering (progress logs, plan history, retention authorizations)
  - Repudiation (audit events, operator actions)
  - Information Disclosure (PII in logs, catalog metadata vs content, student notes)
  - Denial of Service (intake spam, AI provider exhaustion, DB connection exhaustion)
  - Elevation of Privilege (application role to operator, student cross-access)
- **Gate Impact:** Recommended for Phase 8; does not block pilot.

---

## Status Tracking

| Item | Status | Assigned To | Target Date | Resolution |
|------|--------|-------------|-------------|------------|
| 1. External Security Review | **OPEN** — Not Started | Product Owner / Security Firm | TBD | No third-party engagement has occurred |
| 2. Schema-Qualify Trigger Ref | **CLOSED** (`0014_erasure_coverage`) | Engineering | — | All trigger bodies fully schema-qualified; `migrate-check` 14/14 |
| 3. Constant-Time Comparison | **CLOSED** (`0014_erasure_coverage`) | Engineering | — | `retention_digest_matches` XOR accumulator; bit-difference test |
| 4. Concurrent Replay Test | **CLOSED** (offline scope) | Engineering | — | `tests/test_concurrency_and_replay.py` (7 regressions) |
| 5. Role Verification | **PARTIAL** | DevOps / Engineering | Next Sprint | Proven on isolated PG16; production cluster inspection **OPEN** |
| 6. Formal Threat Model | **OPEN** — Not Started | Security Lead | Phase 8 | Authored by a human security owner |
| 7. Student Erasure Coverage | **CLOSED** (`0014_erasure_coverage`) | Engineering | — | `scope_key`, dedup payload, audit redaction; zero-row proof |
| 8. Student Field Encryption | **PARTIAL** | Engineering / DevOps | Before deployment | Local design in [TASK-S4-01b](reports/TASK_S4_01B_FIELD_ENCRYPTION.md); production key custody, cutover and restore are **UNTESTED** |

### Item 7: Incomplete Student Erasure Coverage — **CLOSED**
- **Priority:** P1 (High)
- **Component:** `0014_erasure_coverage.up.sql::execute_student_retention_erasure`, `tests/test_erasure_coverage.py`
- **Defects found:**
  1. `ai_daily_usage.scope_key = 'student:<uuid>'` has no foreign key and was never deleted, so a durable per-student pseudo-identifier outlived erasure.
  2. Transport deduplication markers are keyed with `student_id IS NULL` and could keep the subject UUID and message text inside `response_body`.
  3. Audit redaction was unreachable: the append-only guard raised on every `UPDATE`, so erasing any student that owned a `student.identity.created` event aborted with `42501`. Student history on `study_plans` / `study_plan_items` could not be removed for the same reason.
  4. `study_plan_items` was pruned through a join on the plan rather than on the item's own `student_id`.
- **Resolution:** the erasure now removes the per-student quota counter, scrubs subject references from transport dedup payloads while preserving the marker rows, and the guard permits exactly two sanctioned mutations inside an authorized transaction: redaction of `audit_events` subject columns, and deletion of student-owned append-only history. The revoke-then-grant on `retention_erasure_authorizations` was replaced with a delete inside the erasure transaction, so no reusable credential or linkable ledger row survives.
- **Proof:** `tests/test_erasure_coverage.py` asserts a zero count across the full 14-probe inventory after erasure, that global aggregates and other students are untouched, that the receipt keeps its non-identifying envelope, that an unauthorized caller reaches none of it, and that a rolled-back erasure leaves the counter intact.

### Item 8: Student Field Encryption — **PARTIAL**

- **Tier A:** `students.first_name`, `students.telegram_username`, `daily_progress_logs.student_notes`, `outbox_events.payload`.
- **Tier B:** `intake_sessions.slots`, `study_plans.intake_slots`, `study_plans.raw_proposal`.
- **Tier C (operational plaintext):** Telegram `telegram_chat_id` and `telegram_user_id`, `grade`, `track`, `guardian_consent`, operational UUIDs, `ai_daily_usage.scope_key`, and `outbox_events.telegram_message_id`. These are not anonymous. HMAC-indexed pseudonymization of Telegram IDs (with a separate reversible routing value) is a deferred option, not implemented by this task. No phone-number collection.
- **Boundary:** The application holds the keys. A database-only logical read does not expose the seven protected fields after 0016; this does not protect against compromised application credentials/key custody, residual copies in old heap pages/WAL/snapshots, or authorized API reads. Normal database logging must not capture plaintext parameters during expansion/backfill. Production key custody (D-05), backup/key retention, storage encryption, residual-media handling and deployment verification remain **OPEN**.
- **Evidence and cutover procedure:** [TASK-S4-01b](reports/TASK_S4_01B_FIELD_ENCRYPTION.md).

### TASK-S4-02a follow-up: quota and delivery boundaries

- **Token accounting:** `ai_token_reservations` contains a student FK and operational counts, not prompts or provider identifiers. `0017` cascades reservation rows on erasure; `0014` still deletes the student aggregate while preserving the global aggregate. The routed model's input bound, accounting compatibility, and production privileges remain **UNTESTED** in the deployment environment.
- **Outbox:** at-least-once attempt semantics do not eliminate a duplicate after provider acceptance but before database commit. A durable lease for live-but-hung workers is **DEFERRED** by owner decision. Revisit only if staging or production evidence warrants it. No production or live Telegram verification is implied.
- **Evidence and rollout constraints:** [TASK-S4-02a](reports/TASK_S4_02A_TOKEN_CAPS_AND_WORKER_RECOVERY.md).

### TASK-S4-03a: CI secret, dependency and workflow-lint gate — **PARTIAL**

- **What is enforced now:** the `Secret & Dependency Scan` job fails on (a) any
  unallowlisted secret in full git history (`gitleaks` 8.30.1, pinned release
  asset verified by SHA-256), (b) any Python advisory or unresolvable requirement
  in `services/api/requirements.txt` (`pip-audit` 2.9.0, `--strict` — pip-audit
  has no severity filter, so every mapped advisory blocks), (c) any HIGH/CRITICAL
  Node advisory in the production dependency set (`npm audit --omit=dev
  --audit-level=high`), and (d) any `actionlint` 1.7.12 finding in the workflow
  definitions.
- **Pinned, never `latest`, never `gitleaks-action`:** the organization-owned
  repository cannot use `gitleaks/gitleaks-action` without a commercial
  `GITLEAKS_LICENSE`, so the workflow installs the pinned CLI release and verifies
  the recorded SHA-256 before use. Checksums are recorded in `ci.yml` next to the
  version and must be updated together.
- **Current known advisories (measured, not ignored):** `apps/web` production
  dependencies carry two **moderate** advisories — `next` via
  `GHSA-7qx7-33qx-rqx2`, `GHSA-f3mh-rxg3-f5g2`, `GHSA-pc58-hwjq-p385`, and
  `semver` via `GHSA-rfgr-cjwv-66j6`. They are below the HIGH/CRITICAL threshold
  and therefore do not fail the gate. `services/api/requirements.txt` reports no
  known vulnerabilities. Raising the threshold to `moderate` needs a Next.js
  upgrade and is **OPEN**.
- **Allowlist policy:** an allowlist entry requires a pull-request review, a
  written justification, an expiry date, and the narrowest scope that works (a
  path, a rule, or one advisory ID). Documented non-secrets may be allowlisted;
  a real credential is removed and rotated, never allowlisted. Project-specific
  coverage of the literal `kunkor_prod_secret` is preserved through one
  `.gitleaks.toml` rule with the same `*.md`/`.github` exclusions the former
  `git grep` step applied.
- **Boundary:** a local pass proves the scanners and policies, not the deployed
  pipeline. The first execution on a GitHub runner is PR #14's CI run. Branch
  protection, required-check enforcement, and secret rotation on finding remain
  **OPEN**; dependency scanners cover declared dependency sets, not the runtime
  image (that is `TASK-S4-03b`).
- **Evidence:** [TASK-S4-03a](reports/TASK_S4_03A_CI_SECURITY_GATE.md).

### TASK-S4-03b: production non-root images and image scanning — **PARTIAL**

- **Images:** `services/api/Dockerfile` and `apps/web/Dockerfile` are now
  multi-stage production builds running as UID `1001`, with base images pinned by
  digest (`python:3.11-slim` `sha256:7032841967d0…`, `node:20-alpine`
  `sha256:fb4cd12c85ee…`, both re-verified against the registry). The API image
  installs `requirements.txt` only, so pytest/ruff/mypy are absent from the
  shipped artifact. The web image serves the `output: "standalone"` build via
  `node server.js`; the previous `npm run dev` command never served a production
  build.
- **Health contracts:** the API `HEALTHCHECK` targets `/healthz`
  (dependency-free); the web `HEALTHCHECK` targets `/api/healthz`, which proxies
  to the API and returns 502 when the backend is unreachable. Both were exercised
  in both directions outside Docker. Neither contacts 9router or Telegram.
- **Scanning:** a new CI job builds both images, asserts a non-root UID, asserts
  the absence of development dependencies, runs an offline startup/healthcheck
  smoke, then scans both images with pinned Trivy `0.77.0` (release asset verified
  by SHA-256, no `@latest`, no `trivy-action`). The gate fails on **fixable**
  HIGH/CRITICAL with `--exit-code 1`; `--ignore-unfixed` is deliberate and
  documented below. There is **no `.trivyignore`**; any ignore needs a reviewed,
  expiring justification. The scan table is uploaded as an artifact with
  `if: always()`.
- **Why `--ignore-unfixed`:** measured, not assumed. The API image carries 49 HIGH
  findings with no fixed version published upstream (Debian `util-linux`, `curl`,
  `sqlite`, `ncurses`, `systemd`, `acl`, `dpkg`). Failing on those makes the job
  permanently red for something no image author can patch. Fixable HIGH/CRITICAL
  still fail, and the unfixable set is archived as JSON and summarised in the log
  as `(accepted, recorded)` so the exposure stays measurable.
- **Accepted exposure, measured:** after the fixes below, both images report
  **0 fixable** HIGH/CRITICAL. The API image retains **49 unfixable HIGH, 0
  CRITICAL**, all from pinned Debian base packages. This is accepted risk, not a
  clean scan; it should be revisited when the base digest is bumped.
- **Findings fixed at the cause, not allowlisted:** build tooling upgraded and
  then removed from the API runtime (`pip`, `setuptools`, `wheel`); npm removed
  from the web runtime, which deleted **37** findings that all belonged to npm's
  own vendored packages (`tar` CRITICAL, `cross-spawn` CRITICAL, `sigstore`,
  `pacote`, `glob`); `apk upgrade` in the web runtime cleared 14 Alpine findings;
  `apt-get upgrade` in the API runtime cleared 15 Debian findings. One reported
  `setuptools 70.3.0` `CVE-2025-47273` was a **false positive** from pip's static
  `_vendor/bom.cdx.json` manifest while the image actually shipped setuptools
  84.2.1; removing pip removed the manifest and the finding.
- **Deployment definition:** `docker-compose.prod.yml` is additive; the
  development compose file is unchanged. It publishes no database port, requires
  `POSTGRES_PASSWORD` and `DATABASE_URL` (fails closed when absent), sets
  `read_only` with `tmpfs` for `/tmp`, and disables 9router and Telegram delivery.
- **Verified locally with a running daemon:** both images build; both run as UID
  `1001`; no development dependencies in the API image; both containers reach
  `healthy` and both published routes return `{"status":"ok"}` with no 9router,
  Telegram or database. Two real smoke-test defects were found and fixed that way:
  the web container was pointed at `127.0.0.1` for the API (unreachable from its
  own namespace) and both containers joined the network only after startup, so
  name resolution was absent for the first health probes.
- **Still untested:** the committed `npm ci` line never completed locally (the
  Docker Desktop VM repeatedly reset registry connections), so the web image was
  built with dependencies staged from the host in a test-only Dockerfile; that
  line's first real run is CI. Local scans used `trivy` 0.76.2 against CI's pinned
  0.77.0, so CI numbers are authoritative. `docker-compose.prod.yml` was not
  started end to end. All builds were arm64; no Linux/amd64 execution yet.
  Deployment, registry push, runtime secret injection, pod security context and
  base-image refresh cadence remain **OPEN**.
- **Evidence:** [TASK-S4-03b](reports/TASK_S4_03B_PROD_IMAGES_AND_TRIVY.md).

### TASK-S4-02b: DR, backup freshness and alerting — **PARTIAL (off-site OPEN)**

- **Backup encryption at rest:** the drill's dump artifact is encrypted with
  AES-256-GCM under a **separate key namespace** — `KUNKOR_BACKUP_KEYS` /
  `KUNKOR_BACKUP_KEY_CURRENT`, key id prefix `kunkor-backup-v1:`. The backup
  provider refuses a field key identifier, and the field provider rejects a
  backup identifier, so the two keyrings cannot be silently interchanged. A backup
  file contains every table, so reusing `KUNKOR_FIELD_KEYS` would make one leaked
  key expose both live column values and every archived copy. Tests prove both
  directions of that separation, plus wrong-key and tampered-ciphertext failures.
- **Integrity before restore:** a `.sha256` sidecar is written next to the
  encrypted artifact and verified **before** decrypt and before `pg_restore`.
  A missing artifact, missing sidecar, malformed sidecar or checksum mismatch all
  fail closed. The decrypted dump lives only in a `0700` temporary directory and
  the drill removes it in `finally`, along with its two disposable databases.
- **Freshness check:** `scripts/check_backup_freshness.py` takes
  `--manifest` and `--max-age-hours` and exits 1 for stale, missing or invalid
  manifests (including checksum mismatch against a listed artifact). Missing
  artifacts are failures, not skips.
- **Timed recovery:** `execute_backup_restore_drill.py` records
  `phase_duration_ms` for `dump`, `restore`, `verify`, plus `recovery_total_ms`
  and a configurable `rto_ceiling_ms` (default 120 000). Exceeding the ceiling
  fails the drill, and cleanup still runs. Measured locally on PG16:
  dump 73.41 ms, restore 113.48 ms, verify 20.20 ms, total 207.10 ms.
- **Alert dispatch:** `app.core.alerts` defines an `AlertSink` protocol with an
  in-memory test sink, a no-op sink and an append-only JSONL file sink; the
  freshness check routes its failures through it. A raising sink becomes a
  `False` delivery result and never changes the check's exit code. **No live
  paging transport, on-call routing or off-site schedule is implemented** — that
  stays behind D-05 (hosting, still `open`).
- **Boundary:** the crypto, checksum and freshness logic is verified offline on
  disposable PG16; the drill remains loopback-only synthetic data. An off-site
  backup target, retention/rotation schedule, restore rehearsal from that target,
  and on-call escalation are **OPEN**. The drill's encryption holds the artifact
  in memory, so multi-gigabyte dumps would need streaming AEAD — a deliberate
  follow-up, not claimed here.
- **Evidence:** [TASK-S4-02b](reports/TASK_S4_02B_DR_FRESHNESS_AND_ALERTING.md).

### TASK-S4-04: student Telegram Mini App — **PARTIAL (TMA only)**

- **Auth surface unchanged.** `/student` is a Telegram Mini App page. It sends
  `Authorization: TMA <initData>`, verified by the existing
  `require_student_access`; the proxy validates only header shape and forwards it
  untouched. The 52-route authz matrix is unchanged and no new credential exists.
- **Proxy allowlist.** `apps/web/src/app/api/student/[...path]` permits only the
  eight student endpoints (GET×5, PATCH×1, POST×2). `/admin`, `/content`,
  `/operations`, `/telegram/webhook` and traversal paths return 404 before any
  fetch; `X-Admin-Api-Key` and `cookie` are never forwarded; same-origin enforced
  on mutations; 64 KB cap; 10 s timeout; `no-store`; upstream diagnostics and
  validation payloads are never reflected.
- **Deferred — Option B (standalone browser login).** A cookie/password session
  would add a new auth surface and require reopening the authz matrix. Not
  implemented; explicitly out of scope. Opening `/student` outside Telegram shows
  a Persian notice and no login form.
- **Deferred — self-service erasure.** Erasure remains the operator CLI
  `scripts/student_retention.py`. No HTTP endpoint was added.
- **Untested:** no live Telegram Mini App session (no bot token here, live calls
  off); the page has no automated DOM test — `lint`, `typecheck` and `build` are
  the static coverage. The bot must be configured to open the Mini App URL before
  students can reach it.
- **Evidence:** [TASK-S4-04](reports/TASK_S4_04_STUDENT_TMA_WEBAPP.md).

### D-18: Stage 5 automation surface (n8n + `kunkor-operations-mcp`) — **PARTIAL — scoped ops API + MCP adapter landed (PR #24); n8n workflow 00 migrated; 01/02 unchanged; 03 deferred/quarantined; stdio MCP entrypoint and org/ tools/ ports deferred post-pilot**

- **Scope.** TASK-S5-02 authorizes a local n8n automation layer and an in-monolith
  `kunkor-operations-mcp` adapter that call only authenticated, scoped Backend APIs.
  The layer is proposal-only: it is not a database writer and holds zero direct
  student DB access. All five governance boundaries (Data / Decision / Permission /
  Integration / Automation ownership) remain in FastAPI + PostgreSQL.
- **Landed (TASK-S5-02a, [report](reports/TASK_S5_02A_SCOPED_OPERATIONS_API.md)).**
  Dedicated `X-Kunkor-Operations-Key` credential (`secrets.compare_digest`) with a
  fixed scope vocabulary (`ops:health:read`, `ops:outbox:read`, `ops:audit:write`) in
  `KUNKOR_OPERATIONS_SCOPES`; fail-closed `503`/`401`/`403`; production config
  refuses an unusable key or one equal to `ADMIN_API_KEY`. Three routes under
  `/api/v1/operations` (health, aggregate-only outbox health, append-only audit event
  with forced `student_id`/`actor_user_id = NULL`) plus the allowlisted in-monolith
  MCP adapter (`services/api/app/modules/operations/mcp_adapter.py`). Authz matrix
  moved `52 -> 55` routes, 100% deny-by-default. Existing `/api/v1/admin/*` routes and
  `require_admin_auth` are untouched.
- **00 MIGRATED — `POST /api/v1/operations/audit-events` with `X-Kunkor-Operations-Key` (`201`).**
- **01 UNCHANGED — webhook bridge + `GET /healthz` only.**
- **02 UNCHANGED — mock 9router adapter, no backend admin routes.**
- **03 DEFERRED/QUARANTINED — still posts an audit-shaped payload to the legacy `/api/v1/admin/outbox/retry`; not migrated in PR-F because no scoped outbox-retry write endpoint exists or is authorized; tracked with a reason and a D-18 link (`docs/decisions.md` (D-18)).**
- **`mcp_adapter.py` stdio/JSON-RPC, `org/` and `tools/org-dashboard/` ports deferred post-pilot.**
- **Authz surface.** Any new operations route or MCP-facing endpoint must be added
  to the 55-route deny-by-default authz matrix with an explicit policy and covered
  by tests; n8n must never reach `/api/v1/admin/*` directly.
- **Status.** `PARTIAL — scoped ops API + MCP adapter landed (PR #24); n8n workflow 00 migrated; 01/02 unchanged; 03 deferred/quarantined; stdio MCP entrypoint and org/ tools/ ports deferred post-pilot` — 00 MIGRATED, 03 DEFERRED/QUARANTINED per `docs/decisions.md` (D-18). Closes when remaining quarantined workflows move off legacy admin routes with zero-direct-DB-access evidence. Live 9router and Telegram remain OFF (`NINEROUTER_ENABLED=false`, `TELEGRAM_DELIVERY_ENABLED=false`). VPS hosting (D-05) stays deferred post-budget; local staging (`docker-compose.local.yml`) is the target environment for this register item.
- **Evidence.** `docs/decisions.md` (D-18) · `docs/audit/N8N_ENV_VERIFICATION_REPORT.md`
  · `infra/n8n/docker-compose.n8n.yml` · `automation/n8n/workflows/` ·
  `docs/reports/TASK_S5_02A_SCOPED_OPERATIONS_API.md`.
````