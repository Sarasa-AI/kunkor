# TASK-S1 — Deterministic repair-retry decision (D-15)

**Status: DECIDED and locked by tests.** Branch `docs/task-s1-deterministic-repair-decision`, based on `origin/main` `2f88dee`. Not pushed.

## Decision

TASK-S1 specifies "up to 2 bounded repair retries". The owner accepted keeping repair **deterministic and fully offline**, and the deviation is now recorded as **D-15** in `docs/decisions.md`.

| Aspect | Policy |
| --- | --- |
| Where repair happens | `ConsultationService.validate_or_repair` in `services/api/app/modules/consultation/service.py` |
| Trigger | `DeterministicValidator` rejects the proposal |
| Repair | `DeterministicRuleFallbackPlanner.generate_fallback_plan` builds a replacement, re-validated by the same validator |
| Attempts | **1** local deterministic repair after the initial attempt |
| Network | **0** outbound calls; the catalog is already locked at this point |
| Failure mode | `TrustedContentUnavailable` when no trusted resource fits — fail closed, never fabricate |
| Authority | The validator remains the final authority (D-07), not the planner |

**Why the deviation is acceptable now.** A second, model-assisted retry would require a live `9router` call, a token/cost ceiling, and explicit owner authorization. None of those are active, so the deterministic path is the only one that satisfies the same safety property (no invalid plan ever reaches storage) without opening an unapproved spend and PII boundary.

**Reopening condition.** Model-assisted 2-attempt repair stays gated behind explicit `9router` live authorization plus a cost cap and a synthetic non-PII payload. Until then the deviation stands and this remains a recorded, scoped exception — not silent drift from the spec.

## Code witness (why "1 attempt" is structural, not a policy of good intentions)

`validate_or_repair` contains no loop and no provider call on the failure path:

1. If `conn` is set, the catalog is re-read under `lock_agent_resources` — this is a DB lock, not an outbound call.
2. `return DeterministicValidator.validate_and_parse_proposal(proposal, ...)` — the initial attempt.
3. On `(ValueError, DeterministicValidationError)`: `pass`, then one fallback generation.
4. Empty fallback ⇒ `TrustedContentUnavailable("No trusted resources fit ...")`.
5. Invalid fallback ⇒ `TrustedContentUnavailable("No valid plan fits the current catalog")`.

## Regression lock

`services/api/tests/test_s1_repair_policy.py` — 7 tests:

| Test | Guards against |
| --- | --- |
| `test_repair_is_single_attempt_and_fully_offline` | A second provider call; `NineRouterProvider` construction raises during the test |
| `test_repair_is_deterministic_across_repeated_runs` | Non-deterministic output across 3 identical runs |
| `test_repair_never_exceeds_daily_capacity` | A repaired plan exceeding the daily budget |
| `test_repair_fails_closed_when_capacity_fits_no_unit` | Fabricating or shortening a unit to fit |
| `test_repair_is_bounded_and_reports_missing_trusted_content` | Looping on unusable (Draft) catalog rows |
| `test_fallback_planner_preserves_catalog_order_and_durations` | Reordering or re-timing trusted units |
| `test_fallback_planner_rejects_non_integer_durations` | Coercing a malformed `"45"` duration into a unit |

Note: the first attempt at this file failed for two honest reasons I fixed rather than worked around — the `synthetic_planner_catalog` fixture patches *module attributes*, so importing `get_resources_for_stage` by name bound the unpatched original; and the synthetic catalog's units are all 60 minutes, so a 30-minute capacity correctly fits nothing.

## Gates

| Check | Result | Status |
| --- | --- | --- |
| `pytest tests/test_s1_repair_policy.py` | `7 passed` | **VERIFIED** |
| `pytest` full suite (excl. PG16 drill) | `393 passed, 2 warnings` (386 baseline + 7 new) | **VERIFIED** |
| `ruff check .` | `All checks passed!` | **VERIFIED** |
| `mypy app` | `no issues found in 45 source files` | **VERIFIED** |
| `make authz-matrix` | `47 routes`, 100% authorized | **VERIFIED** |
| `make import-check` | 0 violations | **VERIFIED** |
| `make migrate-check` | 11 applied / 11 rolled back / 11 re-applied | **VERIFIED** |
| Byte exactness | 0 `***` artifacts, no conflict markers, `git diff --check` clean | **VERIFIED** |

## Files changed

- `docs/decisions.md` — new **D-15** section plus history-table row
- `services/api/tests/test_s1_repair_policy.py` — new regression lock (7 tests)

## Not done

- **No push.** Awaiting review of this diff.
- No production code changed; the deterministic behavior already shipped. This task records the decision and locks it.
