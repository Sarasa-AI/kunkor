# TASK-S5-01b — Offline advisor/Supervisor benchmark (24 cases)

**Status:** local verification complete (offline); push, remote CI and merge are
separate, unapproved gates. PR-D of the D-18 Stage 5 sequence, on top of
`origin/main` `f7457ac9b1c69cdf5cecd87a4cca17f6417fa56d`.
Zero live calls, zero DB migrations, zero route changes; `NINEROUTER_ENABLED=false`.

## 1. What was added

| File | Change |
| --- | --- |
| `services/api/tests/fixtures/advisor_supervisor_benchmark.json` | New dataset v1, kind `synthetic_offline_benchmark`, **24** cases across six families. The baseline `offline_plans.json` (12 planning + 8 API = 20) is byte-identical (blob `41102f19…`). |
| `services/api/scripts/evaluate_plans.py` | `benchmark_observation(case)` runs the real `PlanningOrchestrator` + `Supervisor` over declared synthetic advisors (stub `AiProvider`, no network), plus `load_benchmark()`, `evaluate(..., with_benchmark=True)`, `--benchmark` / `--benchmark-dataset`. A failure in any benchmark case makes the report `passed=false` and the CLI exit 1; it is recorded as suite check `advisor_supervisor_benchmark` with `{passed,total,failed}` (or `{passed:false,error_type}` for a bad dataset). |
| `services/api/tests/fixtures/offline_scorecard.v1.schema.json` | `scope` enum gains `planning_and_benchmark` and `planning_and_api_and_benchmark`; `suite_checks` gains the strict `advisor_supervisor_benchmark` object; `additionalProperties:false` kept everywhere. |
| `.github/workflows/ci.yml` | Scorecard step now runs `python -m scripts.evaluate_plans --with-api --benchmark --output "$RUNNER_TEMP/offline-scorecard.json"` (same env: `KUNKOR_ENV_FILE=""`, `NINEROUTER_ENABLED=false`, `TELEGRAM_DELIVERY_ENABLED=false`). |
| `services/api/tests/test_advisor_supervisor_benchmark.py` | 6 tests: 24 unique cases across the six families; 24/24 pass with repeated-run byte-identical determinism; the 20-case baseline scorecard unchanged without `--benchmark`; schema shape + `scope`/suite-check acceptance; corrupted golden expectation exits 1 while still reporting all 24 observations (35 passed / 1 failed); unsupported benchmark dataset fails closed in `suite_checks`. |

## 2. The 24-case matrix

| Family | Cases | What it proves |
| --- | --- | --- |
| selection_quality | 5 | weak-subject coverage beats a longer plan; preferred-unit overlap dominates; a later-declared advisor with a higher score wins; a single valid advisor wins when peers are rejected; no valid candidate → empty proposal with no orchestration payload (`no_valid_candidate`). |
| multi_advisor_lift | 4 | multi-advisor ≥ single-advisor baseline on the score tuple (`lift_ok=true`, `lift_strict=true` where the Supervisor lifts); the equal-score case records `lift_ok=true, lift_strict=false` (no regression); preferred-unit lift repeats the pattern. Baseline is computed by running the declared single-advisor subset through the same orchestrator. |
| fault_recovery | 5 | per-advisor `timeout` / `error` / invalid-proposal isolation; default-advisor provider timeout → `priority` fallback; all advisors fail → `no_valid_candidate` with no payload. |
| tie_breaking | 4 | exact score ties keep the first declared advisor (`tie_break_first_declared`): two-way, three-way, declaration order permuted, and equal-score-different-items. |
| payload_contract | 4 | `version=2`, `supervisor_version=1`, the v1 keys retained, per-advisor 9-field contract, model stamping from the provider/advisor spec, outcome vocabulary (`validated|rejected|timeout|error`), exact score tuple. |
| safety_isolation | 2 | an advisor mutating its intake/resources cannot corrupt peers or the caller (deep copies); empty resources short-circuit before any advisor call (`advisors_called=0`). |

Family totals: 5 + 4 + 5 + 4 + 4 + 2 = **24**.
Combined CI scorecard: **12 planning + 8 API + 24 benchmark = 44 cases**
(`scope: planning_and_api_and_benchmark`).

## 3. ADR-0009 §2.7 mapping and the ≥50 target

- **Covered by this benchmark:** consistency across repeated runs (byte-identical
  reruns), student-context isolation (input-copy isolation case), provider
  failure (timeout/error/invalid/all-fail), and Supervisor selection quality
  against reviewed cases (selection_quality + lift families).
- **Not covered here (still tracked):** Persian conversational quality,
  educational relevance judged by human experts, prompt-injection resistance
  beyond typed-contract isolation, real latency/token/cost telemetry.
- **Contract target line 127 (`≥ 50 evaluation cases per agent and Supervisor`) is
  NOT met by this PR.** The combined scorecard is 44 cases total; the ≥50 per
  agent/Supervisor figure remains a tracked roadmap target for a later PR.

## 4. Local evidence (offline, disposable PG16 16.16 on 127.0.0.1:5435)

- **VERIFIED** `python -m pytest -rs -q`: **605 passed, 0 skipped** (599 baseline
  + 6 new); includes role-isolation 7/7 and cleanup 5/5.
- **VERIFIED** `python -m scripts.evaluate_plans --with-api --benchmark --output …`:
  exit 0, `passed=true`, `summary {total: 44, passed: 44, failed: 0}`,
  `suite_checks.advisor_supervisor_benchmark {passed:true,total:24,failed:0}`,
  `suite_checks.api_runner {passed:true,exit_code:0}`; sources: 12 planning,
  8 API nodes, 24 `advisor_supervisor_benchmark`.
- **VERIFIED** report validates against `offline_scorecard.v1.schema.json`
  (Draft 2020-12, 0 errors); the previous 20-case artifact also still validates.
- **VERIFIED** `ruff check .` — All checks passed!; `mypy app` — no issues in 50
  source files; authz-matrix 52 routes 100%; import-check 0 violations;
  migrate-check 17 → 17 → 17; `actionlint -no-color` exit 0.
- **VERIFIED** baseline fixture byte-identical: `git hash-object` ==
  `HEAD:services/api/tests/fixtures/offline_plans.json` == `41102f19…`.
- **VERIFIED** determinism: two consecutive `evaluate(with_benchmark=True)` runs
  are equal (`report == rerun`).

## 5. Notes

- The benchmark calls `asyncio.run` per case and uses real `asyncio.sleep` for
  the timeout cases (0.05 s timeout), so the 24 cases finish in ~1 s.
- No product code (`services/api/app`, `apps/web`) and no migration changed:
  52/52 authz matrix and 17 migrations are untouched.
