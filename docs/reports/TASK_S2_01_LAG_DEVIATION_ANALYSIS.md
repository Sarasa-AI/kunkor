# TASK-S2-01 — Deterministic lag/deviation analysis layer

**Status: LOCALLY VERIFIED, not pushed.** Branch `feat/task-s2-01-lag-deviation-analysis`, based on `origin/main` `483c76d`.

## Audit first: what already existed

Read-only inspection before writing any code, to avoid rebuilding verified persistence.

| Component | State on `main` | Verdict |
| --- | --- | --- |
| `daily_progress_logs` (migration 0003) | `student_id`, `plan_id`, `revision_no`, `completed_units`, `missed_units`, `duration_spent_minutes`, `completion_rate`, `student_notes`, `created_at` + append-only trigger | **Reused unchanged** |
| `record_daily_progress` | Single-row completion rate: `len(completed) / (len(completed)+len(missed)) * 100` | **Reused; not duplicated** |
| `get_student_historical_progress` | Ordered read of a student's logs | **Reused as the input source** |
| `identity/repository.py` progress summary | `count/max/min/avg` of `completion_rate`, `last_progress_at` | **Left alone** — a coarse summary, not a classifier |
| Revision flow in `service.py` | Rebuilds a revised plan on **every** progress submission | **Unchanged** — see the scoping note below |
| `test_daily_progress_and_revision.py` | 14 tests (not 18; the 18 figure counts parametrization) | **Unchanged** |

**Gap identified:** the repository had per-day arithmetic and a coarse aggregate, but
**no multi-day classification** of adherence, no deterministic lag banding, no time-deviation
direction, and no explicit insufficient-evidence state. That gap is what this task fills.

## What was added

### `services/api/app/engines/adherence.py` (new, pure)

A pure function of its inputs: no database, no network, no clock, no randomness. Given the
same rows it returns the same result — which is what makes it safe to feed a revision decision.

**Deterministic rules**

| Dimension | Rule |
| --- | --- |
| Completion ratio | `completed_units / (completed_units + missed_units)` summed across the window |
| Lag bands | `≥0.85 on_track`, `≥0.60 mild_lag`, `≥0.30 significant_lag`, else `critical_lag` |
| Time ratio | `actual_minutes / planned_minutes`; if `planned_minutes` is absent, `daily_capacity_minutes × observation_days`; if neither exists the dimension is `unknown` |
| Deviation direction | `time_deficit` below −10%, `time_surplus` above +10%, else `aligned` |
| Revision recommendation | Only `significant_lag`/`critical_lag` **and** sufficient evidence |

**`DEC-MIN-EVIDENCE` (insufficient-evidence state)** — classification is withheld, `lag_class`
is `null`, and `revision_recommended` is `false` when any of these hold:

- no logs at all (`no_progress_logs`)
- fewer usable observations than `MIN_OBSERVATION_DAYS = 2` (`insufficient_observation_days`)
- any row lacks `completed_units`, `missed_units`, or `duration_spent_minutes`
  (`incomplete_required_fields`, coverage must be 1.0)

Because classification is withheld in all three cases, **a revision can never be recommended
from one day of evidence.** That is asserted directly.

**`ADR-5` (append-only evidence)** — the engine only reads. It never rewrites, merges, or
back-fills a row, and a test asserts the input list is not mutated.

**Tenant isolation** — every row must match the requested `student_id`; a mismatched row
raises rather than being silently analysed alongside the correct student's evidence. A missing
`student_id` also raises.

**Zero outbound calls.** No imports of `app.ai.*`, no `httpx`, no Telegram transport. The
import-boundary gate confirms 0 violations.

### `services/api/tests/test_s2_01_adherence_analysis.py` (new, 23 tests)

Covers band classification, exact rate arithmetic, multi-day accumulation, time-denominator
derivation, all three deviation directions, the ±10% tolerance, every insufficient-evidence
path, malformed input rejection, cross-tenant rejection, the revision gate, and purity.

## Governance discrepancies found (not silently resolved)

1. **`D-08` in this repository is "Gamification & Rewards → Basic streaks (proposed)"**, not
   "measurement readiness". The directive's label does not match the decision register
   (`decision-register.md:42`). I did **not** renumber or rewrite D-08; the code cites the
   actual measurement behaviour instead of a mislabelled decision ID.
2. **`DEC-MIN-EVIDENCE` does not exist anywhere in the repository.** Rather than cite a
   decision ID that no record authorises, the rule is implemented as named constants
   (`MIN_OBSERVATION_DAYS`, `MIN_REQUIRED_FIELD_COVERAGE`) and documented as the intended
   policy. If the owner wants it as a formal decision, it needs a new `D-` entry — I did not
   invent one.

## Scoping note (deliberate non-change)

The existing revision flow still rebuilds a plan on **every** progress submission
(`service.py`, after step 1). Wiring the new classifier in as a *gate* would change that
product behaviour, which is `TASK-S2-02` territory (versioned revision with structural diff).
This branch therefore ships the analysis layer and its guarantees without altering the
revision trigger — changing it here would have silently redefined existing behaviour and
broken the 14 existing progress tests' expectations.

## Gates

| Check | Result | Status |
| --- | --- | --- |
| `test_s2_01_adherence_analysis.py` | `23 passed in 0.08s` | **VERIFIED** |
| Full suite (excl. PG16 drill) | `420 passed, 2 warnings` | **VERIFIED** |
| Arithmetic | 397 baseline + 23 new = **420** | **VERIFIED** |
| `ruff check .` | `All checks passed!` | **VERIFIED** |
| `mypy app` | `no issues found in 46 source files` (was 45) | **VERIFIED** |
| `make authz-matrix` | `Evaluated 47 routes`, 100% | **VERIFIED** |
| `make import-check` | 0 violations | **VERIFIED** |
| `make migrate-check` | 11 up / 11 down / 11 up | **VERIFIED** |

## Not done

- **No push.** Awaiting `PUSH APPROVED` for PR #5.
- No migration added; no schema change; no existing test modified.
- The engine is not yet called by the service layer (that is S2-02's gating decision).
