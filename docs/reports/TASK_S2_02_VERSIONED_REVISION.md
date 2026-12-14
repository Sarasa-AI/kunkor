# TASK-S2-02 — Versioned plan revision: structural diff, D-16 gating, append-only proof

**Status: LOCALLY VERIFIED, not pushed.** Branch `feat/task-s2-02-versioned-plan-revision`, stacked on `feat/task-s2-01-lag-deviation-analysis` (`e92610a`).

## Audit first: what already existed

| Component | State | Action |
| --- | --- | --- |
| `revision_no` + `uq_study_plans_student_revision` | Present (0002) | Reused |
| `supersede_plan` / `save_study_plan` | Active → superseded + activate new in one txn | Reused |
| Audit events for supersede/activate | Present | Reused |
| `daily_progress_logs` append-only trigger | Present (0003) | Reused |
| **`study_plans` write protection** | **Absent** | **Added (0012)** |
| **`study_plan_items` write protection** | **Absent** | **Added (0012)** |
| **Structural diff between versions** | **Absent** | **Added** |
| **Revision gating** | Fired on *every* submission | **Gated (D-16)** |

**The significant finding:** superseded plan versions were protected only by convention. Nothing in PostgreSQL stopped an `UPDATE` of a historical revision or its items. That is the gap `ADR-5` claims to close, and it was open.

## 1. Deterministic structural diff

`services/api/app/engines/plan_diff.py` — pure, no DB/clock/randomness.

| Field | Meaning |
| --- | --- |
| `change_kind` | `empty` / `initial` / `unchanged` / `reordered` / `modified` / `structural` |
| `added` / `removed` | Resource IDs entering or leaving the plan |
| `modified` | Per-block `duration` (before/after/delta), `subject`, `prerequisites` |
| `reordered` + `previous_order` / `next_order` | Explicit order change |
| `duration_totals` | Previous/next/delta minutes |
| `trigger_reason` | The revision trigger (`lag_remediation` / `curriculum_progression`) |
| `previous_revision_no` / `next_revision_no` | Version traceability |

Duplicate `resource_version_id`s raise rather than silently collapsing.

## 2. D-16 gating (approved product decision)

Automatic revision no longer fires on every submission. `handle_progress_and_revision` now
decides a `revision_trigger`:

| Trigger | Condition |
| --- | --- |
| `curriculum_progression` | Every unit of the active plan is completed **cumulatively** → student needs the next material |
| `lag_remediation` | `evidence_state == sufficient` **and** `revision_recommended == true` (i.e. `significant_lag` / `critical_lag`) |
| *(none)* | Everything else → `status: progress_recorded`, with `revision_reason` = `insufficient_evidence` / `on_track` / `mild_lag` |

**Product judgement worth flagging:** a literal "only revise on lag" reading would have stranded
a high-performing student — 100% completion is `on_track`, so they would never receive the next
units. Splitting *progression* from *remediation* preserves both D-16's intent (no revision
without evidence of a problem) and basic pedagogy (finish your work → get more). Approve or
reject that split explicitly; it is a product decision, not a technical one.

**The progress log is always written.** Only the new *version* is conditional. History is never
lost (ADR-5).

D-15 repair is unchanged: `validate_or_repair` still performs one bounded deterministic fallback,
with no second provider call.

## 3. Append-only immutability (migration 0012)

`study_plans` needs one legitimate mutation that no other append-only table has:
`active → superseded`. The trigger permits **exactly** that transition and nothing else — it
verifies `id`, `student_id`, `revision_no`, `stage_code`, `engine_version`, `rule_set_version`,
`raw_proposal` and `created_at` are all unchanged.

`study_plan_items` gets a stricter guard: no updates at all, since a revision writes new rows.

**A regression I caused and fixed:** `prevent_append_only_mutation()` hard-codes its
retention-erasure exemption to `daily_progress_logs`. Reusing it for `study_plan_items` broke
`execute_student_retention_erasure()` — 3 erasure tests failed with
`InsufficientPrivilege`. Items now have their own guard with the same erasure contract, and
erasure works again (11/11 retention tests pass).

## 4. Tests

**New — `services/api/tests/test_s2_02_versioned_revision.py` (12 tests):**
9 pure diff tests (empty/initial/added/removed/duration delta/subject/reorder/unchanged/
duplicates/determinism), plus 2 immutability tests (v1→v2 leaves v1 rows verbatim; PostgreSQL
rejects `UPDATE`/`DELETE` on plan and items with SQLSTATE 42501; cross-tenant supersession).

**Updated existing tests (5 files, all transparently aligned to D-16):**

| Test | Change |
| --- | --- |
| `test_multi_day_progress_reporting_and_revision_flow` | Day 1 now asserts `progress_recorded`; a second lagging day triggers `lag_remediation`; asserts the returned structural diff |
| `test_persian_progress_report_parsing_and_revision` | Persian parsing asserted on day 1; second day supplies evidence; history expectation 1 → 2 rows |
| `test_direct_service_method_and_prerequisite_unlocking` | 1-of-4 units = insufficient evidence (no revision, plan stays v1); completing the remainder = `curriculum_progression` (v2) with diff assertions |
| `test_cross_student_isolation_progress_submit` | A's single-day report asserts `progress_recorded`; isolation assertion (B stays v1) unchanged |
| `test_web_daily_progress_revision_loop` | Two-day flow; history 1 → 2 logs |
| `test_outbox` assertions in the flow test | Assert durable queued state; delivery stays disabled in tests by design |

**Two engine bugs found by these tests, fixed rather than papered over:**
1. `observation_days` counted distinct *calendar dates*, so two reports on one day looked like
   one observation and sufficiency never passed. Sufficiency now counts usable **reports**.
2. `curriculum_exhausted` only checked *today's* units, so a plan could never be recognised as
   finished. Now uses cumulative completion.

## Gates

| Check | Result | Status |
| --- | --- | --- |
| `test_s2_02_versioned_revision.py` | `12 passed` | **VERIFIED** |
| Full suite (excl. PG16 drill) | `432 passed, 2 warnings` | **VERIFIED** |
| Arithmetic | 420 baseline + 12 new = **432** | **VERIFIED** |
| `ruff check .` | `All checks passed!` | **VERIFIED** |
| `mypy app` | `no issues found in 47 source files` | **VERIFIED** |
| `make authz-matrix` | `Evaluated 47 routes`, 100% | **VERIFIED** |
| `make import-check` | 0 violations | **VERIFIED** |
| `make migrate-check` | **12** applied / rolled back / re-applied | **VERIFIED** |
| Retention suite | 11/11 pass | **VERIFIED** |

## Follow-up — exact D-16 day and version gates

PR #6 merged as `6f06e30` (CI run `49012933677`, 433 passes). The earlier report-count rule in §4 is superseded: the owner kept **two distinct calendar days**, represented in UTC. The classifier refuses to count missing or invalid timestamps. Lag/deviation reads only the locked active plan's student, plan ID, revision, and timestamps at or after creation. Progress insertion uses `clock_timestamp()` like plan creation so a request that waited on the student lock does not inherit a pre-activation timestamp. The separate cumulative curriculum-progression path is unchanged.

Local validation on PostgreSQL 16.16 with live integrations disabled: 439 tests passed (433 baseline + 4 UTC/day cases + 2 database/API cases, none removed); Ruff and Mypy passed, all 47 routes passed the authorization matrix, no import violations were found, and all 12 migrations passed the round-trip. `test_web_revision_window_and_v1_v2_v3_history` checks same-day insufficiency, independent evidence for each version, unchanged prior plan/item rows except for the allowed status transition, and both structural diffs persisted in outbox events. The local fix still requires its own CI and owner approval; no manual revision endpoint was added.
