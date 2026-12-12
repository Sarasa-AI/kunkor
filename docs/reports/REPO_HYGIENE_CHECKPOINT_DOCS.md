# Repo hygiene + checkpoint documentation

**Status: LOCALLY VERIFIED, not pushed.** Branch `chore/repo-hygiene-checkpoint-docs`, based on `origin/main` `09720fb`.

## Scope

Landing the checkpoint-20261212 governance records on `main` and clearing two small
repository-hygiene defects found while auditing the working tree.

| File | Change |
| --- | --- |
| `AGENTS.md` | Updated operating guide (+32/−11) |
| `docs/STAGE_0_AUDIT_REPORT.md` | +44: directive reconciliation table, plus the TASK-R01 row corrected from REFUTED to VERIFIED |
| `docs/STAGE_0_REPOSITORY_INVENTORY.md` | +25/−2: current checkpoint inventory separating runtime code from documentation |
| `HUMAN_ACTION_REQUIRED.md` | R01 marked RESOLVED with the verified run IDs |
| `apps/web/tsconfig.tsbuildinfo` | **removed from tracking** (file kept on disk) |

```
 AGENTS.md                            | 43 ++++++++++++++++++++++++---------
 HUMAN_ACTION_REQUIRED.md             |  8 +++----
 apps/web/tsconfig.tsbuildinfo        |  1 -
 docs/STAGE_0_AUDIT_REPORT.md         | 44 ++++++++++++++++++++++++++++++++
 docs/STAGE_0_REPOSITORY_INVENTORY.md | 25 +++++++++++++++++++-
 5 files changed, 104 insertions(+), 17 deletions(-)
```

## Corrections to my earlier hygiene advice

Two items I previously recommended were wrong, and checking them changed the action:

1. **`services/api/debug_test.py` does not need deleting — it was never committed.**
   `git log --all -- services/api/debug_test.py` returns nothing, and it is absent from
   `HEAD`'s tree. It exists only as an untracked file in the main worktree, outside
   `testpaths`. Nothing to do in this PR; it should simply not be added.

2. **`.gitignore` already ignored `*.tsbuildinfo` (line 44) — the file was simply still
   tracked.** No `.gitignore` edit was needed. The correct minimal fix is `git rm --cached`,
   which stops the churn while keeping the file on disk so incremental builds are unaffected
   (`apps/web/tsconfig.json` sets `"incremental": true`).

## Documentation accuracy

The copied docs were not committed verbatim where they had become stale:

- `HUMAN_ACTION_REQUIRED.md` still said R01 was **FAILED** on `0ecbeeb`. R01 is now resolved and
  green on `main` (`48991054888` at `2f88dee`, `48994075587` at `09720fb`), so the line was
  rewritten as **RESOLVED** with those run IDs.
- `docs/STAGE_0_AUDIT_REPORT.md` still carried TASK-R01 as **REFUTED green**. The row now
  records the original failure, the fix in PR #1, and the two verified green `main` runs.

Committing a document that contradicts the merged state would have been worse than not
committing it at all.

## Sanitisation

Two absolute local paths in `docs/STAGE_0_REPOSITORY_INVENTORY.md` were replaced with
`<repo-root>`. No personal paths remain, and no secrets were present — every
password/secret/token match was prose describing a control, not a credential.

## Gates

| Check | Result | Status |
| --- | --- | --- |
| `pytest` (excl. PG16 drill) | `393 passed, 2 warnings in 15.26s` | **VERIFIED** |
| `ruff check .` | `All checks passed!` | **VERIFIED** |
| `mypy app` | `no issues found in 45 source files` | **VERIFIED** |
| `make authz-matrix` | `Evaluated 47 routes`, 100% authorized | **VERIFIED** |
| `make import-check` | 0 violations | **VERIFIED** |
| `make migrate-check` | 11 applied / 11 rolled back / 11 re-applied | **VERIFIED** |
| Gitleaks `dir` | no leaks found | **VERIFIED** |
| Byte exactness | 0 `***` artifacts, no conflict markers, `git diff --check` clean | **VERIFIED** |
| Personal paths | none remaining | **VERIFIED** |
| `tsbuildinfo` untracked, kept on disk | `git check-ignore` → `.gitignore:44` | **VERIFIED** |

Test count note: `393` = 386 baseline + 7 D-15 tests. The PR #3 intake slice adds 4 more to
reach `397` once merged; this branch deliberately excludes it to keep the diffs independent.

## Not done

- **No push.** Awaiting `PUSH APPROVED` for PR #4.
- No production code changed; documentation and repository hygiene only.
