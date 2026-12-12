# TASK-S0-03 — Test-harness environment isolation (VERIFIED)

**Branch** `fix/test-env-isolation` · **base** `192f2a4` · **commit** `f053379a0931ed6db4fa98e64581507336122a40` · **pushed** no.

## Problem (REFUTED as a code defect, VERIFIED as a harness defect)

`Settings.model_config` declared `env_file=".env"`, which took priority over field
defaults. A developer's untracked `services/api/.env` therefore changed
`CORS_ALLOWED_ORIGINS` and `DATABASE_URL` during tests. CI has no `.env` file, so a local
green run did not predict the merge gate.

- Observed in `services/api` with the local `.env`: **2 failed, 385 passed**.
- Reproduced deterministically in an isolated worktree at base `192f2a4` with a synthetic
  4-key `.env` (CORS on port 3002): **2 failed** — `test_sec_01_cors_allowed_origin` and
  `test_web_write_preflight_allows_auth_and_idempotency`.
- Same sources without `.env`: **387 passed**. The failure was configuration leakage.

## Fix

| File | Change |
| --- | --- |
| `services/api/app/core/config.py` | `ENV_FILE` is a `ClassVar` resolved once from `KUNKOR_ENV_FILE` (default `.env`; empty ⇒ `None`). `__init__` supplies `_env_file` only when the caller did not, so `Settings(_env_file=None | ".env")` and every production guard behave exactly as before. |
| `services/api/tests/conftest.py` | Sets `KUNKOR_ENV_FILE=""` before `app.core.config` is imported, so collection and tests resolve code defaults. Exported, so subprocess pytest runs inherit it. |
| `services/api/tests/test_test_harness_isolation.py` | Three regressions: loaded singleton equals code defaults; production still denies all origins; a child process inherits the pin. |

## Gates

| Check | Result | Status |
| --- | --- | --- |
| `pytest` with hostile `.env` | `386 passed` (exit 0) | **VERIFIED** |
| `pytest` without `.env` (CI parity) | `386 passed` (exit 0) — identical | **VERIFIED** |
| `pytest` composed with uncommitted intake slice + hostile `.env` | `390 passed` (exit 0) | **VERIFIED** |
| New regression file | `3 passed` | **VERIFIED** |
| Previously failing pair | `2 passed` | **VERIFIED** |
| `ruff check .` | `All checks passed!` | **VERIFIED** |
| `mypy app` | `no issues found in 45 source files` | **VERIFIED** |
| `make migrate-check` | applied 11 / rolled back 11 / re-applied 11 | **VERIFIED** |
| `make authz-matrix` | `Evaluated 47 routes`, 100% authorized | **VERIFIED** (structural) |
| `make import-check` | 0 violations | **VERIFIED** |
| `gitleaks dir .` | no leaks found | **VERIFIED** |
| `gitleaks git --all` | 34 commits, no leaks found | **VERIFIED** (reachable refs) |
| `.env` tracked? | ignored by `.gitignore:47`; 0 staged | **VERIFIED** |

**Test-count arithmetic.** Base `192f2a4` excluding the PG16 backup drill collects 383;
plus 3 new harness tests = **386**. The earlier `387` figure belongs to the uncommitted
Phase 5 intake slice (1 resumable-intake test + 3 missing-required-slot cases). Applying
this fix on top of that slice yields **390** — no test was lost.

Raw gates: [gates.json](evidence/task-s0-03-harness-isolation/gates.json).

## Still open

- The workflow does not provision `pg_dump`/`pg_restore` 16, which remains the sole cause
  of the failing remote API job (see TASK-R01 below).
- No push was performed. PG16 execution of the full suite was not repeated.

## Ledger after this task

| Task | Status | Reason |
| --- | --- | --- |
| TASK-R01 remote CI | **VERIFIED / DONE** | Remote run `48989978915` on `8655894` is fully green: `387 passed`, PG16 client `16.16-1.pgdg26.04+1` installed, all three jobs success. PR #1 open, not merged. See `docs/R01_CI_VERIFICATION_REPORT.md`. |
| TASK-S0-01 inventory | **VERIFIED** | `docs/STAGE_0_REPOSITORY_INVENTORY.md` separates runtime code from documentation, with HEAD and hashes. |
| TASK-S0-02 RBAC / isolation | **VERIFIED** | 47-route matrix, startup rejection of unguarded routes, 32 + 19 negative isolation tests. |
| TASK-S0-03 secrets / migrations / worker | **VERIFIED** | Gitleaks 34 commits clean; 11 up/down/up; 13 worker tests. Harness determinism closed by `f053379`. |
| TASK-S0.5-01 D-11 + IntakeSlots | **VERIFIED** (slice uncommitted) | Provider receives an allowlisted educational payload only; required slots enforced with 422. |
| TASK-S0.5-02 9router client | **VERIFIED** (mock only) | 17 `MockTransport` cases; provider disabled; live calls **NOT AUTHORIZED**. |
| TASK-S0.5-03 catalog size / 15 scenarios | **REFUTED** as requirements | D-13 removes population thresholds; 30 + 11 scenarios exist, not 15. |
| TASK-S0.5-04 age/consent + PII | **REFUTED** gate / **VERIFIED** PII | Consent approval dependency removed by TASK-P1-REMOVE-01; 24 privacy tests pass. |
| TASK-S1-01..04 end-to-end | **VERIFIED** (slice uncommitted) | Webhook secret, dedup, per-student lock, resumable intake, validator + local repair, versioned plans, idempotent outbox; 139 focused / 390 composed. |
| TASK-S1 repair-retry wording | **OPEN** | Current repair is one local deterministic fallback, not two model-assisted retries; model-assisted retry needs budget/owner approval. |
