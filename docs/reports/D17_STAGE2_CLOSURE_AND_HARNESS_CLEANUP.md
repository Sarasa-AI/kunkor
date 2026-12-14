# D-17 Stage 2 closure + TASK-HARNESS-DB-CLEANUP

**Status: PR #7 is open at `59fa678`; the cleanup follow-up is local.** Stage 2 closure on `main` remains gated on the independent D-16 correction and owner merge approval. See the follow-up below for what supersedes the original verification.

## D-17 — Stage 2 closure criteria and deferred scope

Before this decision two incompatible definitions of "Stage 2" were both live in the repo:

- `ROADMAP_10_PHASES_MVP.md` — Stage 2 = "identity, security, profile + owner content infrastructure".
- The high-level architecture doc — additionally lists a daily check-in scheduler and parent communication.

D-17 resolves the scope per the owner's Option B: the exit criteria are `TASK-S2-01`, `TASK-S2-02`, and verified `D-16` compliance on `main`. Formal closure is pending. The two architectural items move to explicitly tracked backlog:

| Deferred item | Verified state |
| --- | --- |
| `TASK-S2.5-01` — daily check-in scheduler / reminders | **Not implemented.** `grep -rn 'scheduler\|reminder\|check_in\|cron' services/api/app` → zero matches |
| `TASK-S2.5-02` — parent communication endpoint/delivery | **Not implemented.** Only a `guardian_consent` boolean on the profile; no endpoint, no guardian delivery path |

D-17 states plainly that closure rests on the roadmap exit criteria, **not** on a claim that every architectural item is built. Both gaps are recorded as deferred, not vanished.

## TASK-HARNESS-DB-CLEANUP — historical evidence at `59fa678`

`execute_backup_restore_drill.py` created two uniquely named databases (`kunkor_backup_source_<id>_test`, `kunkor_backup_target_<id>_test`) on every run and never dropped them — every drill leaked a pair.

**Change:**

- New `drop_database()` helper using `DROP DATABASE IF EXISTS … WITH (FORCE)`.
- The drill body is wrapped in `try: … finally:`, dropping **both** databases on success and on failure.
- Cleanup failures are logged and swallowed so they can never mask the drill's real result or turn a passing drill into an error.
- The dump temp directory moved into the same `finally:`, since it previously leaked on any failure.
- `logger` added (the module had none) and one pre-existing over-long line wrapped after re-indentation.

**Proof — two consecutive drills on a real PostgreSQL 16 server:**

```
BEFORE:      0 leftover kunkor_backup* databases
RUN #1       status PASS, 12 migrations applied, fingerprint_sha256_match true
AFTER RUN#1: 0 leftover
RUN #2       status PASS
AFTER RUN#2: 0 leftover
```

**Regression test** `test_harness_db_cleanup.py` asserts the invariant (no `kunkor_backup_%` database may survive a drill, and the drill's own named databases must be absent), not the implementation. It skips unless `KUNKOR_RUN_BACKUP_DRILL_TEST=1`, since it needs a PG16 client; with the flag set on PG16 it **passes**.

## Gates

| Check | Result | Status |
| --- | --- | --- |
| Full suite (drill test skipped, no PG16 client locally) | `432 passed, 1 skipped` | **VERIFIED** |
| Drill regression on PG16 | `1 passed` | **VERIFIED** |
| Drill run twice, leftovers | `0` and `0` | **VERIFIED** |
| `ruff check .` | `All checks passed!` | **VERIFIED** |
| `mypy app` | `no issues found in 47 source files` | **VERIFIED** |
| `make authz-matrix` | `Evaluated 47 routes`, 100% | **VERIFIED** |
| `make import-check` | 0 violations | **VERIFIED** |
| `make migrate-check` | 12 up / down / up | **VERIFIED** |
| Gitleaks `dir` | no leaks found | **VERIFIED** |
| Byte exactness | No redaction artifacts; `git diff --check` clean | **VERIFIED** |

## Follow-up — allocation safety and CI execution

- [CI run 49033130390](https://github.com/Sarasa-AI/kunkor/actions/runs/49033130390) passed the base PG16 drill but skipped the cleanup test: the test required `KUNKOR_RUN_BACKUP_DRILL_TEST=1`, which `.github/workflows/ci.yml` never set. The cleanup suite now detects the actual PG16 server and both compatible client tools on PATH or in the configured Docker container. An unsuitable environment skips locally and fails explicitly in GitHub Actions.
- Allocation begins inside the cleanup scope. Only successfully created databases and the created directory are eligible for cleanup. Cleanup attempts all owned resources; a cleanup-only error fails the drill, and a concurrent cleanup error is reported without replacing the original failure.
- Regression exercises the actual dump/restore, second-database and dump-directory allocation failures, and cleanup failures after successful and failed drill work. Fault injection uses disposable PostgreSQL only. No product behavior or migration changed.
- Local PostgreSQL 16.16 with the opt-in flag unset and `GITHUB_ACTIONS=true`: 438 API tests passed, including all five cleanup cases. The disposable cluster reported zero drill databases before and after the full suite. With only PG14 client tools on PATH, the cleanup case skipped locally and failed explicitly in CI mode. Ruff, Mypy, the 47-route authorization matrix, import boundaries, and all 12 migration round-trips passed.
- The follow-up has not been pushed. Remote CI must run on the new head before owner merge approval; the D-16 product fix stays on its own branch.
