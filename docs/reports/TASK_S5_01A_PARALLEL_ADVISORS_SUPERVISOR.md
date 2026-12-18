# TASK-S5-01a — Parallel Advisors and the Supervisor (orchestration v2)

**Status:** local verification complete (offline); push, remote CI and merge are
separate, unapproved gates. Authorized by D-18 (TASK-S5-01), on top of
`origin/main` `1056c4332384b689ed34f37ab44456a061752467`. No live 9router or
Telegram call; `NINEROUTER_ENABLED=false`.

## 1. Scope delivered

| Item | Change |
| --- | --- |
| `services/api/app/ai/orchestration.py` | `AdvisorSpec` (named advisor callable + optional model) and `PlanningOrchestrator(provider, advisors=None, timeout_seconds=None, supervisor=None)` running every advisor concurrently through `asyncio.gather`; each advisor wrapped in `asyncio.wait_for` and fully exception-isolated. New `Supervisor` + `SupervisorDecision` produce the v2 `orchestration` payload. |
| `services/api/tests/test_s5_01a_parallel_advisors_supervisor.py` | 12 new offline tests (parallel fan-out, timeout isolation, exception isolation, provider-timeout fallback, deterministic tie-break, higher-score selection, v2/v1 payload shape, dataclass serialization, empty-resource short-circuit, all-failure empty proposal, input-copy isolation, `NINEROUTER_ENABLED=false`). |
| `services/api/tests/test_web_consultation_endpoints.py` | Lifecycle assertion raised to `version == 2` and extended with `supervisor_version`, `rationale`, `advisors` and the student-facing redaction assertions (`raw_proposal`/`orchestration` absent from the response). |

No migration, no router/endpoint change: the 52-route authz matrix is untouched.
The decision travels only inside the existing encrypted
`study_plans.raw_proposal` (stripped by `trusted_plan_view` / `router` /
`service._public_result` before any response).

## 2. Design

- **Advisor list.** An advisor is `AdvisorSpec(name, async callable(intake, resources, completed, preferred), model=...)`. The default list is the two Stage 4 strategies in declaration order: `provider` (the injected `AiProvider`, model taken from the provider when available) then `priority` (the deterministic fallback over the ranked resources). Callers can pass their own list — e.g. additional consultant strategies — without changing the entry point.
- **Parallel execution.** `asyncio.gather` over `_run_advisor` coroutines; each gets its own `wait_for(..., timeout=NINEROUTER_TIMEOUT_SECONDS)` and its own deep copies of intake/resources (an advisor mutating inputs cannot corrupt peers or the caller). A timeout is recorded as `"timeout"`, any other exception as `"error"`; neither aborts or delays the other advisors.
- **Empty catalog / no schedulable resource.** The deterministic fallback is computed first; if it yields no items the orchestrator returns it unchanged and **no advisor runs** (the provider is never called) — preserving the Stage 4 contract.
- **Supervisor.** `Supervisor.decide(...)` validates every raw proposal through `DeterministicValidator.validate_and_parse_proposal` (an invalid proposal is `"rejected"` and skipped; the Supervisor never bypasses validation), scores each validated candidate with the unchanged tuple `(preferred-unit overlap, weak-subject coverage, total minutes)`, and selects by `max(...)`. Exact score ties keep the first declared advisor (`max` stability), recorded as `rationale: "tie_break_first_declared"`; a unique best is `"highest_score"`; no valid candidate is `"no_valid_candidate"` and the orchestrator returns `{"items": []}`.
- **`SupervisorDecision` / payload v2.** `to_payload()` emits `version: 2`, the unchanged v1 keys `selected`, `outcomes`, `score`, plus `supervisor_version: 1`, `rationale`, and `advisors` — one entry per declared advisor with `advisor`, `outcome` (`validated|rejected|timeout|error`), `duration_ms`, `model` (empty when none), `score` (or `null`), `engine_version`, `rule_set_version`, `validated`, `selected`.

## 3. Local evidence (offline, disposable PG16 16.16)

Environment: Homebrew PostgreSQL 16.16 on `127.0.0.1:5435`, two disposable
databases (`kunkor_test`, `kunkor_roles_test`) migrated with the project runner,
`KUNKOR_ROLE_TEST=1`, `KUNKOR_ENV_FILE=""`, `NINEROUTER_ENABLED=false`,
`TELEGRAM_DELIVERY_ENABLED=false`, Python 3.11, synthetic fixtures only.

- **VERIFIED** `python -m pytest -rs -q`: **599 passed, 0 skipped**, 1 warning
  (`587` baseline + `12` new). Includes
  `test_runtime_role_isolation.py` 7/7 PASSED and
  `test_harness_db_cleanup.py` 5/5 PASSED.
- **VERIFIED** `ruff check .`: `All checks passed!`.
- **VERIFIED** `mypy app`: `Success: no issues found in 50 source files`.
- **VERIFIED** `check_authz_matrix.py`: `Evaluated 52 routes. SUCCESS: 100%`.
- **VERIFIED** `check_imports.py`: `SUCCESS: Modular boundary check passed (0 violations)`.
- **VERIFIED** `migrate_check.py`: applied 17, rolled back 17, re-applied 17 —
  `SUCCESS: Migration integrity and reversibility checks passed`.
- **VERIFIED** the 12 new tests pass in isolation (`12 passed in 0.27s`); the
  fan-out test asserts three 120 ms advisors complete in well under the 360 ms
  sequential sum.

## 4. Notes

- The Stage 4 parametrized test `test_orchestrator_only_selects_validated_candidates`
  still passes unchanged: default advisor names, outcomes and `max` selection
  semantics are preserved.
- `PlanningOrchestrator.propose` signature is unchanged, so the two tests that
  monkeypatch it wholesale keep working.
- The v1 payload key `version` now reads `2`; the single assertion in the web
  lifecycle test was updated to match. No other code inspects the version.
