# Kunkor — project context and operating guide

Kunkor is a Persian-language educational consultant for grades 10–12. The MVP aims for 24/7 support via Telegram (Bot + WebApp): adaptive intake, an isolated student profile, personalized study plans grounded in verified resources and real availability, daily check-ins, and evidence-based revisions that preserve history. See the [MVP product contract](docs/PRODUCT_CONTRACT_MVP.md) for scope and acceptance criteria. EVOLVE portfolio research and media-production workflows are outside this project’s MVP.

This is the project context for Hermes and other coding agents. It adapts the [owner-supplied `hermes_kunkor.md`](docs/history/hermes_kunkor.md). Use the decision matrix and autonomy boundaries below for day-to-day work. The archived original records the source wording, not current approval or status; opening it does not authorize its bootstrap checklist.

## Decision hierarchy

1. [Accepted product decisions](docs/decisions.md), especially D-12, D-13, and D-07.
2. [Accepted architecture](docs/adr/ADR-0009.md), [deterministic validation](docs/adr/ADR-4.md), and [provider abstraction](docs/adr/ADR-6.md).
3. [Vision](docs/vision.md) and the binding product contracts, including [D-13 empty-to-grow](docs/PHASE_2_EMPTY_TO_GROW.md).
4. [10-phase MVP roadmap](docs/ROADMAP_10_PHASES_MVP.md), then [execution evidence](docs/STAGE_EXECUTION_REPORT.md) for status. The local `docs/PROGRESS.md` ledger, when present, provides supporting history. Source, tests, and revision-specific evidence establish what actually runs; they do not override an accepted decision.

The archived brief and `Kunkor_Company_Master_Blueprint_FA.md` (when present) do not supersede these decisions. Use the active roadmap, not older “current” labels or Stage 0/0.5 task ordering. D-12/ADR-0009 govern multi-agent scope: keep the bounded Phase 4 infrastructure rather than deferring it to the archived Stage 5, and follow the active roadmap for subsequent orchestration and Supervisor work. D-13 supersedes the old 20–30-source minimum. The [MVP contract](docs/PRODUCT_CONTRACT_MVP.md) (`TASK-P1-REMOVE-01`) supersedes the old blanket age/guardian/provider-processing approval gate; this is not evidence of legal approval. Cite both sources and ask the decision owner if an unresolved conflict affects scope or authority; don't silently change a decision.

## Architecture and data boundaries

- Keep the modular monolith. `services/api/app/` contains FastAPI routes, domain modules, pure engines, AI adapters, and workers. `services/api/migrations/` and `services/api/scripts/` hold PostgreSQL SQL migrations and their runner. `services/api/tests/` holds API suites; `apps/web/` is the Next.js/TypeScript RTL UI. `.github/workflows/ci.yml` defines the CI gates.
- The backend and PostgreSQL own operational state, authorization, and writes. AI and the Supervisor may produce or rank typed proposals; domain services alone persist changes, and deterministic validation is mandatory before plan activation or revision. Runtime agents and external workflows must not access student data directly in PostgreSQL or bypass domain services. Never let AI fabricate availability or counts.
- Centralize authorization, deny by default, and derive student scope from authenticated server-side identity, not request data. Keep signed Telegram identity and webhook verification on the backend. Enforce isolation in queries and relationships. Use least privilege; keep secrets and raw student data out of logs, fixtures, traces, and reports.
- Preserve plan versions and required append-only audit/progress history; apply only authorized retention and erasure procedures. Record consequential proposals, validator outcomes, and domain actions in the audit trail. Keep domain writes and outbox events transactional and retries idempotent.
- Keep provider abstraction and bounded, safe degradation under ADR-6. `9router` is an adapter route, not a mandate to hard-code one provider or permission to use live credentials. Verify provider/model availability, price, quota, and endpoint only within the approved environment; account counts and model assignments in the archive are not configuration or evidence.
- Do not add microservices, n8n, pgvector, RAG, payment flows, or new multi-agent orchestration outside the MVP contract and explicit roadmap authorization. Propose and record architectural deviations before implementing them.

## Decision matrix

| Situation | Default action |
| --- | --- |
| The catalog is empty or a source is unverified | Use structured PostgreSQL retrieval. Trusted use requires item-level owner approval, publication, active usage rights, and provenance. Keep counts unknown and block only the dependent operation. Synthetic content belongs only in automated tests. |
| Intake is incomplete, or a candidate plan violates constraints | Ask for missing inputs or use the documented degraded path. Reject invalid candidates and revalidate any fallback. If model-assisted repair is authorized for that path, allow at most two repair attempts within the applicable budget. Do not add provider calls inside the catalog transaction or deliver an invalid plan. |
| A provider returns 429, times out, or is unavailable | Use explicit deadlines, bounded retries with backoff, and approved fallback or degraded mode. Log only redacted diagnostics. Do not fail over to a provider that is not enabled or exceeds the approved budget. |
| Student data would cross the AI boundary | Minimize and mask or pseudonymize inputs before any approved external call. Send only necessary non-identifying educational fields, with a pseudonymous ID only if needed. Never send names, phone numbers, real Telegram IDs, or other direct identifiers. Test the masking path with synthetic data. |
| A Telegram update or worker job may be replayed | Deduplicate incoming updates and use the transactional outbox for delivery. Test retry and restart paths; do not claim exactly-once external delivery from an outbox alone. |
| A technical choice is unclear or a check fails | Prefer the smallest testable design inside the modular monolith that preserves student isolation and history. Investigate failures before claiming a gate passed; add a focused regression for a defect. Report unrelated release blockers separately. |
| A service, account, or environment is unverified | Report `UNTESTED` until a scoped check runs. Start with read-only local evidence or isolated mocks; a live model or Telegram smoke test needs explicit authorization and must not use real student data. |
| A business, legal, or scope decision is missing | Record `NEEDS DECISION` in the existing decision/release record with the owner, options, and the affected gate. Do not invent a policy; continue the work that is not blocked. |

## Autonomy and owner approvals

- **Green — proceed within the task:** Read-only inspection, reversible edits within approved scope, documentation, offline checks, and tests in isolated environments. Use the project's existing toolchain; do not install unrelated services or start live work from a checklist in a reference document.
- **Yellow — record and report:** For material implementation choices within approved scope (e.g. retry policy, prompt behavior, or a development schema change), record rationale, tradeoffs, and acceptance evidence in the relevant existing record. Test the affected paths. Do not turn an implementation choice into an accepted product decision or ADR.
- **Red — get explicit owner approval:** Formal phase closure or advancement; commit/push if not requested; new spending or paid API activation; publishing, deployment, or live integration with real users/data; legal or pricing policy; deletion of real data; weaker authorization or an architecture/scope override. Ask succinctly with the issue, options, risk, recommendation, and exact decision needed. Separate formal advancement from local work already authorized in the active phase.

## Current priority and verification

- The latest recorded local gate at `dc6d4d7` covers bounded Stage 4 planning candidates only. Use the [stage report](docs/STAGE_EXECUTION_REPORT.md) to determine what is already verified for Phase 5 adaptive intake and student modeling; a local slice is not acceptance of the full phase. [Human release actions](HUMAN_ACTION_REQUIRED.md) (R01 CI, scans, Node parity, live integrations and pilot) are separate from local progression.
- Check Git status and inspect entry points, callers, migrations and nearby tests before editing. Preserve unrelated changes; use small, typed changes and focused regressions for behavior and failure paths.
- Run relevant `make test`, `make lint`, `make typecheck`, `make authz-matrix`, and `make import-check` checks; use `make check` for the full Makefile gate. Run database tests and `make migrate-check` only on explicitly isolated disposable PostgreSQL with synthetic data and mock external services. For web changes follow the Node version and scripts in CI; do not claim parity from a different runtime.
- Record `VERIFIED`, `REFUTED`, or `UNTESTED` per check. Include the component, actual Git revision (and any uncommitted scope), environment, command, observed outcome, and evidence path or CI run URL. Use the existing stage report and decision/release records; preserve historical evidence, and reconcile the ledger only when authorized. Do not claim `DONE`, a release, or a closed gate from intent or untested evidence.
