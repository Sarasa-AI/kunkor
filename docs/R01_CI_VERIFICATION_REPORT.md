# R01 CI Verification Report

**Status: TASK-R01 VERIFIED / DONE (pending owner merge approval)**

| Field | Value |
| --- | --- |
| Repository | `Sarasa-AI/kunkor` |
| Branch | `fix/test-env-isolation` |
| Pull request | [#1](https://github.com/Sarasa-AI/kunkor/pull/1) |
| Verified commit | `86558941e221c40499b82a9529f43b36978f9b3d` |
| Workflow run | `48989978915` — [actions/runs/48989978915](https://github.com/Sarasa-AI/kunkor/actions/runs/48989978915) |
| Conclusion | **success** (all jobs) |
| Date | 2026-12-12T15:12:28Z |
| Runner image | `ubuntu-26.04` (runner-images `ubuntu26/20261129.15`) |
| Merged | **No** — awaiting owner `MERGE APPROVED` |

## Per-job results

| Job | Status | Evidence |
| --- | --- | --- |
| API (Lint, Typecheck, Test, Authz) | **success** | 8 gate steps passed, incl. `387 passed` and the PG16 backup drill |
| Web (Lint, Typecheck) | **success** | lint, typecheck, healthz contract, content proxy, production build |
| Secret & Dependency Scan | **success** | no blocked secret patterns in tracked source |

## PostgreSQL 16 client proof

The runner now takes the PGDG fallback because `ubuntu-26.04` (codename
`resolute`) ships only `postgresql-client-18`:

```
Get:1 https://apt.postgresql.org/pub/repos/apt resolute-pgdg/main amd64
      postgresql-client-16 amd64 16.16-1.pgdg26.04+1 [1939 kB]
Setting up postgresql-client-16 (16.16-1.pgdg26.04+1) ...
pg_dump (PostgreSQL) 16.16 (Ubuntu 16.16-1.pgdg26.04+1)
pg_restore (PostgreSQL) 16.16 (Ubuntu 16.16-1.pgdg26.04+1)
```

The version assertion step passed, and `/usr/lib/postgresql/16/bin` was exported
through `$GITHUB_PATH`.

## Test and gate evidence

| Gate | Remote result |
| --- | --- |
| `Run API Tests` | `387 passed, 2 warnings in 23.48s` — includes `tests/test_backup_restore.py` |
| Backup drill | passed as part of the suite (previously the sole failure) |
| Ruff | `All checks passed!` |
| Mypy | `no issues found in 45 source files` |
| Authz matrix | `Evaluated 47 routes` / `SUCCESS: 100% ... meet authorization criteria` |
| Import boundaries | `SUCCESS: Modular boundary check passed (0 violations)` |

Note: the remote suite collects **387** tests because CI runs the committed tree only,
while the local worktree additionally held an uncommitted Phase 5 intake slice (390).

## Attempt history

| Attempt | Commit | Run | Result | Cause |
| --- | --- | --- | --- | --- |
| 1 | `d511ad6` | [48987650150](https://github.com/Sarasa-AI/kunkor/actions/runs/48987650150) | failure | `gpg: cannot open '/dev/tty'` in the PGDG fallback; no project gate was reached |
| 2 | `8655894` | [48989978915](https://github.com/Sarasa-AI/kunkor/actions/runs/48989978915) | **success** | armored key via `curl \| sudo tee`, referenced by `signed-by` |

The attempt-1 failure came from the step this branch added, not from any pre-existing
check. Nothing was skipped, disabled, or loosened to reach green; the second attempt
fixes the actual defect (`gpg --dearmor` needs a controlling terminal that runner steps
do not have).

## Guardrails

- No direct push to `main`; branch and PR only.
- No CI check, security scan, or test assertion loosened, disabled, or skipped.
- No live `9router` generation call; no live Telegram `sendMessage`.
- Main worktree `/Users/sarasa/kunkor` untouched at `192f2a4`.
- No secrets or `.env` committed; Gitleaks clean across 37 reachable commits.
- PR **not merged**.
