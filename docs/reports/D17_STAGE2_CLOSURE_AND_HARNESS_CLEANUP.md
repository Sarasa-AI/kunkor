# D-17 Stage 2 closure + TASK-HARNESS-DB-CLEANUP

**Status: LOCALLY VERIFIED, not pushed.** Branch `chore/d17-stage2-closure-and-drill-cleanup`, based on `origin/main` `6f06e30`.

## D-17 — Stage 2 closed, boundary stated explicitly

Before this decision two incompatible definitions of "Stage 2" were both live in the repo:

- `ROADMAP_10_PHASES_MVP.md` — Stage 2 = "identity, security, profile + owner content infrastructure".
- The high-level architecture doc — additionally lists a daily check-in scheduler and parent communication.

D-17 resolves it per the owner's Option B: **Stage 2 is closed** against the Roadmap v2.1 exit criteria (`TASK-S2-01` + `TASK-S2-02` + `D-16`), and the two architectural items are moved to explicitly tracked backlog:

| Deferred item | Verified state |
| --- | --- |
| `TASK-S2.5-01` — daily check-in scheduler / reminders | **Not implemented.** `grep -rn 'scheduler\|reminder\|check_in\|cron' services/api/app` → zero matches |
| `TASK-S2.5-02` — parent communication endpoint/delivery | **Not implemented.** Only a `guardian_consent` boolean on the profile; no endpoint, no guardian delivery path |

D-17 states plainly that closure rests on the roadmap exit criteria, **not** on a claim that every architectural item is built. Both gaps are recorded as deferred, not vanished.

## TASK-HARNESS-DB-CLEANUP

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
| Byte exactness | 0 `***` artifacts, `git diff --check` clean | **VERIFIED** |

## Not done

- **No push.** Awaiting `PUSH APPROVED` for PR #7.
- No production behaviour changed; no migration added; no schema change.
