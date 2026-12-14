# TASK-S3-02 — Offline consultation evaluation

Local candidate on `feat/task-s3-02-offline-eval-suite`, based on `99e471453547dc3bd427d1f5b2d30f5104e96798`. The post-merge [main run](https://github.com/Sarasa-AI/kunkor/actions/runs/49350239918) passed all three jobs with 460 API tests and no skips. Stage 3 closure requires separate approval and post-merge evidence for this candidate.

## Matrix and acceptance

- **12 planning cases:** retain all 9 legacy cases; add G10 capacity 44/45 minutes against a 45-minute resource and G11 exam target with tight capacity. The latter tests input and feasible planning only, not scheduling toward an exam date.
- **8 PostgreSQL-backed observations from 4 existing API regressions:** G12 missing capacity/clarification, D-13 empty catalog, D-16 same-day insufficiency, second-day v1→v2, a fresh v2 window, second-day v2→v3; G10 D-02 inactive and revoked licenses. Existing assertions, including immutability and outbox diff checks, still gate the observations.
- **Contract:** dataset v3 in `services/api/tests/fixtures/offline_plans.json`; JSON Schema v1 in `offline_scorecard.v1.schema.json` beside it. Each row records the expected and actual results, observed reason, and Boolean checks. The fallback only emits an empty proposal, so `empty_proposal` is reported from that signal; no specific planner refusal code is inferred from the fixture. API reasons come from selected response fields, without raw payloads or identifiers. Missing observations, incomplete pytest phases, validator rejection, or verdict/reason/diff mismatch fail closed without dropping later rows.
- **CI:** the existing full API suite and other gates are unchanged. A separate offline step writes the scorecard and exits nonzero if any case or selected API regression fails; the following `if: always()` upload preserves JSON even after a failing gate. GitHub execution of the new step/upload is pending publication.

## Local evidence

Run `python -m scripts.evaluate_plans --with-api --output <absolute-path>` from `services/api` with an explicitly disposable loopback `TEST_DATABASE_URL`, `KUNKOR_ENV_FILE` empty, and both live integrations disabled. Without `--with-api`, the command remains a database-free planner check and reports `planning_only`.

- PG16.16: **20/20** full scorecard cases, byte-identical across repeated runs. With two deliberately incorrect fixture expectations (a refusal reason and a revision diff), exit **1** wrote all **20** rows, **18 pass / 2 fail**, preserving observed `empty_proposal` and actual revision `2`. Both outputs validated against JSON Schema v1. A separate regression injects an over-capacity proposal and verifies Validator failure does not stop collection.
- Full `pytest`: **464 passed, 0 skipped** (460 baseline + 4 new evaluator regressions; no test IDs removed). Ruff, Mypy (47 files), Authz (52 routes, 100%), import boundary, and 13 migrations up/down/up passed. Backup/restore and all five cleanup cases passed, with 0 drill databases before and after. `actionlint` and a structural comparison confirmed the CI addition without weakening existing steps.

## Stage ordering

The owner approved TASK-S3-02 as the closing Stage 3 deliverable. The minimal student Telegram WebApp (`apps/web`) is a separate **Stage 4 / pre-pilot** deliverable, not a blocking TASK-S3-03. No WebApp implementation, live-provider verification, notification delivery, pedagogical quality claim, or exam-deadline behavior is part of this change.
