# TASK-S1-PHASE5-INTAKE — Intake slice extracted onto a clean branch

**Status: LOCALLY VERIFIED, not pushed.** Branch `feat/task-s1-phase5-intake`, based on `origin/main` `2f88dee`.

## Why this task

`main` collected **386** tests while the working tree held a verified intake slice that raised
local counts to **390**. That slice existed only as uncommitted work in `/Users/sarasa/kunkor`
— the single largest data-loss risk in the repo. This task extracts only that slice onto a
clean branch, proving it is self-contained, without touching the source worktree.

## Files (exactly 3)

| File | Change |
| --- | --- |
| `services/api/app/modules/consultation/router.py` | 6 lines: `WebIntakeRequest` loses the hardcoded defaults `stage_code="konkur"`, `grade="G12"`, `daily_study_capacity_minutes=180`, so FastAPI rejects an incomplete body instead of silently guessing |
| `services/api/tests/test_empty_catalog_startup.py` | +94 lines: resumable multi-turn intake across clients, awaiting-content state under an empty catalog |
| `services/api/tests/test_web_consultation_endpoints.py` | +79/−12: `complete_intake_payload` fixture, missing-slot 422 test, strengthened lifecycle assertions |

```
 services/api/app/modules/consultation/router.py    |  6 +-
 services/api/tests/test_empty_catalog_startup.py   | 94 ++++++++++++++++++++++
 .../api/tests/test_web_consultation_endpoints.py   | 79 +++++++++++++++---
 3 files changed, 164 insertions(+), 15 deletions(-)
```

## Self-containment proof

The source worktree is based on `192f2a4`; the target on `2f88dee`. Copying wholesale could
have silently reverted merged work, so this was checked rather than assumed:

1. **No merge drift.** `git log --oneline 0ecbeeb..origin/main -- <each of the 3 files>` returns
   nothing: neither PR #1 nor the n8n commit touched these files between the two bases.
2. **The 15 deletions are intentional.** `router.py`'s three removals are precisely the default
   arguments being dropped. In the web test, the removed lines are replaced by a shared
   `complete_intake_payload` fixture and *stronger* assertions (`res_intake.status_code == 200`,
   `status == "plan_generated"`), not weaker ones.
3. **All imports resolve on the target.** Every `app.*` / `scripts.*` / `tests.*` module the three
   files import exists at `2f88dee` (13 checked, 0 missing).
4. **All fixtures exist.** `complete_intake_payload`, `test_student`, `signed_headers`,
   `create_intake_session`, `update_intake_session`, `get_latest_intake_session`,
   `get_active_study_plan` — all present.
5. **Byte-identical copy.** SHA-256 of the three files in the target matches the source exactly
   (`636bca5a…`, `6c9ba3ce…`, `434e3034…`).
6. **No other uncommitted dependency.** Nothing else in `/Users/sarasa/kunkor` is required; the
   suite passes from a clean branch.

## Test-count arithmetic (measured, not asserted)

```
baseline origin/main 2f88dee : 386 collected
slice branch                 : 390 collected
difference                   : 4
```

The 4 additions are exactly the intended tests:

- `test_empty_catalog_startup.py::test_intake_can_resume_and_wait_for_trusted_content`
- `test_web_consultation_endpoints.py::test_web_intake_missing_required_slot_preserves_draft[stage_code]`
- `…[grade]`
- `…[daily_study_capacity_minutes]`

## Gates

| Check | Result | Status |
| --- | --- | --- |
| `pytest` (excl. PG16 drill) | `390 passed, 2 warnings in 15.84s` | **VERIFIED** |
| Collection arithmetic | 386 → 390, +4 exactly as predicted | **VERIFIED** |
| `ruff check .` | `All checks passed!` | **VERIFIED** |
| `mypy app` | `no issues found in 45 source files` | **VERIFIED** |
| `make authz-matrix` | `Evaluated 47 routes`, 100% authorized | **VERIFIED** |
| `make import-check` | 0 violations | **VERIFIED** |
| `make migrate-check` | 11 applied / 11 rolled back / 11 re-applied | **VERIFIED** |
| Gitleaks `dir` | no leaks found | **VERIFIED** |
| Gitleaks `git --all` | no leaks found | **VERIFIED** |
| Byte exactness | 0 `***` artifacts, no conflict markers, `git diff --check` clean | **VERIFIED** |

## Source worktree integrity

`/Users/sarasa/kunkor` remained at `192f2a4` with its **441** uncommitted entries throughout.
Files were read and copied only; nothing was staged, committed, checked out, or pulled there.
The only exception is one deliberate `git stash`/`stash pop` pair **inside the new worktree**
(not the source) used to measure the 386 baseline; it restored cleanly.

## Remaining uncommitted work in `/Users/sarasa/kunkor` — Stage 1 assessment

| Item | Stage 1? | Note |
| --- | --- | --- |
| `docs/STAGE_0_AUDIT_REPORT.md`, `docs/STAGE_0_REPOSITORY_INVENTORY.md`, `HUMAN_ACTION_REQUIRED.md` | **No — governance/evidence** | These are the checkpoint-20261212 updates I authored; confirmed absent from `main`. Worth their own docs PR; not Stage 1 code. |
| `AGENTS.md` | **No — governance** | Operating-guide rewrite (32/−11). Should be reviewed separately. |
| `services/api/debug_test.py` | **No — should be deleted** | Stale Nov-5 ad-hoc script; lives outside `testpaths` so pytest never collects it. Not a test. |
| `apps/web/tsconfig.tsbuildinfo` | **No — build artifact** | Tracked in Git but *not* gitignored. Modifies on every build. Recommend adding to `.gitignore` and removing from tracking. |
| `docs/evidence/**` (405 untracked) | **No — evidence archive** | Historical; intentionally large. |

**Verdict: no remaining uncommitted file belongs to Stage 1.** The intake slice was the last
Stage 1 code item, and it is now captured on this branch.

## Not done

- **No push.** Awaiting `PUSH APPROVED` for PR #3.
- The PG16 backup drill was excluded locally (needs a PG16 client); it runs in CI via the
  provisioning added in PR #1.
