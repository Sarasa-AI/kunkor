# Kunkor project context

Kunkor is a Persian-language educational consultant for grades 10–12. The MVP is Telegram-first (Bot + WebApp): adaptive intake, an isolated student profile, study plans grounded in verified resources, daily progress, and evidence-based revisions. See the [MVP product contract](docs/PRODUCT_CONTRACT_MVP.md) for scope and acceptance criteria.

## Decision hierarchy

1. [Accepted product decisions](docs/decisions.md), especially D-12, D-13, and D-07.
2. [Accepted architecture](docs/adr/ADR-0009.md), [deterministic validation](docs/adr/ADR-4.md), and [provider abstraction](docs/adr/ADR-6.md).
3. [Vision](docs/vision.md) and the binding product contracts, including [D-13 empty-to-grow](docs/PHASE_2_EMPTY_TO_GROW.md).
4. [10-phase MVP roadmap](docs/ROADMAP_10_PHASES_MVP.md), then [execution evidence](docs/STAGE_EXECUTION_REPORT.md) and the [progress ledger](docs/PROGRESS.md) for status. Source, tests, and revision-specific evidence establish what actually runs; they do not override an accepted decision.

Treat the [Company Blueprint](Kunkor_Company_Master_Blueprint_FA.md) as a proposal, not a superseding decision: its Stage 5 orchestration deferral and older stage names conflict with D-12/ADR-0009 and the active roadmap. The Phase 1/2 “current” labels in older guidance and ledgers are historical snapshots, not the next task. Cite both sources and ask the decision owner if an unresolved conflict affects scope or authority; don't silently change a decision.

## Architecture and data boundaries

- Keep the modular monolith. `services/api/app/` contains FastAPI routes, domain modules, pure engines, AI adapters, and workers. `services/api/migrations/` and `services/api/scripts/` hold PostgreSQL SQL migrations and their runner. `services/api/tests/` holds API suites; `apps/web/` is the Next.js/TypeScript RTL UI. `.github/workflows/ci.yml` defines the CI gates.
- The backend owns state, authorization, and writes. AI and the Supervisor may produce or rank typed proposals; domain services alone persist changes, and deterministic validation is mandatory before plan activation or revision. Use bounded provider calls and safe degradation; never let AI fabricate availability or counts.
- Centralize authorization, deny by default, and derive student scope from authenticated server-side identity, not request data. Keep signed Telegram identity and webhook verification on the backend. Enforce isolation in queries and relationships. Use least privilege; keep secrets and raw student data out of logs, fixtures, traces, and reports. Minimize and mask or pseudonymize PII before any approved external AI call.
- Preserve plan versions and required append-only audit/progress history; apply only authorized retention and erasure procedures. Keep domain writes and outbox events transactional and retries idempotent. Do not run destructive or live operations without authorization.
- Use structured PostgreSQL retrieval. D-13 allows an empty owner-managed catalog; trusted use requires item-level owner approval, publication, active usage rights, and provenance. Unknown counts stay unknown. Missing trusted material blocks only the dependent operation; synthetic content belongs only in automated tests.
- Retain the bounded Stage 4 planner. Do not add microservices, n8n, pgvector, RAG, or new multi-agent orchestration ahead of explicit roadmap authorization. Propose and record architectural deviations before implementing them.

## Current priority and verification

- Latest recorded local gate: Stage 4 at `dc6d4d7`, bounded planning candidates only. Do not infer acceptance of the full agent workflow, live provider/Telegram, deployment, or release. Next roadmap gate: Phase 5 adaptive intake and student modeling; start by comparing current flows against the required-field gate. [Human release actions](HUMAN_ACTION_REQUIRED.md) (R01 CI, scans, Node parity, live integrations and pilot) are separate from local progression.
- Check Git status and inspect entry points, callers, migrations and nearby tests before editing. Preserve unrelated changes; use small, typed changes and focused regressions for behavior and failure paths.
- Run relevant `make test`, `make lint`, `make typecheck`, `make authz-matrix`, and `make import-check` checks; use `make check` for the full Makefile gate. Run database tests and `make migrate-check` only on explicitly isolated disposable PostgreSQL with synthetic data and mock external services. For web changes follow the Node version and scripts in CI; do not claim parity from a different runtime.
- Record scope, revision, environment, commands, results, and untested or blocked gates in the existing stage report; reconcile the progress ledger when authorized. Update decision records only for approved changes and keep historical evidence intact.
