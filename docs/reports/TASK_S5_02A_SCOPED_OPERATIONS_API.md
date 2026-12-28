# TASK-S5-02a — Scoped Operations API + `kunkor-operations-mcp` (local only)

**Status:** local verification complete (offline, no push); branch
`feat/task-s5-02a-scoped-operations-api` on top of `origin/main`
`d36a0a3c443ba5164f6b47ca1cc57485dcbf8d62` (the PR #23 merge commit).
Zero DB migrations (`17 -> 17 -> 17`), zero edits to `apps/web`,
`docker-compose*`, `automation/n8n/*` or the existing 52 routes.
`NINEROUTER_ENABLED=false`, `TELEGRAM_DELIVERY_ENABLED=false`.

## 1. What was added

| File | Change |
| --- | --- |
| `services/api/app/core/config.py` | `KUNKOR_OPERATIONS_ENABLED` (default `False`), `KUNKOR_OPERATIONS_API_KEY` (default `""`), `KUNKOR_OPERATIONS_SCOPES` (default `""` = zero scopes). Fixed vocabulary `OPERATIONS_SCOPE_VOCABULARY` (`ops:health:read`, `ops:outbox:read`, `ops:audit:write`), `parse_operations_scopes`, `is_usable_operations_key`, and a `mode="after"` validator: when enabled, the key must be non-empty, non-placeholder, `>= 32` chars and strictly distinct from `ADMIN_API_KEY`; unknown scope tokens are rejected even when disabled. Key values are never logged or echoed. |
| `services/api/app/modules/operations/scoped_auth.py` | Dedicated `X-Kunkor-Operations-Key` header only (never `X-Admin-Api-Key`, never `Authorization: Bearer`), `secrets.compare_digest`, `ROUTE_SCOPE_MAP` (route name → scope), `validate_scope`, `authorize_operations_key`, and `require_operations_scope(scope)` dependency factory with `__authz_enforcing__ = True`. Fail-closed: disabled or unset/short/placeholder key or malformed scopes → `503`; wrong/missing key (including `ADMIN_API_KEY` presented on this surface) → `401`; valid key lacking the route scope → `403`. `require_admin_auth` and every `/api/v1/admin/*` route are untouched. |
| `services/api/app/modules/operations/schemas.py` | `OperationsAuditEventRequest` (`extra="forbid"`, `action`/`resource_type` 1..100 charset-bounded, optional `resource_id <= 100`, bounded `metadata`: JSON-serializable, finite floats only, nesting depth ≤ 4, `<= 1024` serialized UTF-8 bytes), `OperationsAuditEventResponse`, `OUTBOX_HEALTH_KEYS`. Supplying `student_id` or `actor_user_id` fails `422`. |
| `services/api/app/modules/operations/scoped_router.py` | `GET /api/v1/operations/health` (`ops:health:read`, no DB), `GET /api/v1/operations/outbox/health` (`ops:outbox:read`, proxies `OperationsRepository.outbox_health` and returns strictly the 3 aggregate keys), `POST /api/v1/operations/audit-events` (`ops:audit:write`, 201, calls `OperationsRepository.record_audit_event` with `actor_user_id=None`, `student_id=None`, single transaction). `include_in_schema=True`. |
| `services/api/app/modules/operations/mcp_adapter.py` | In-monolith adapter registry (no new service/socket, no raw SQL, no DB imports): `list_tools()` and `call_tool(name, arguments, credential)` plus `OperationsCallables` protocol and injected-callable delegation. Allowlist only `ops.health.read`, `ops.outbox.health.read`, `ops.audit.write`; each call enforces credential → scope → Pydantic input. Typed errors: `UnknownOperationsToolError`, `OperationsAuthError`, `ValidationError`/`ValueError`. No stdio/JSON-RPC entrypoint (deferred to PR-F). |
| `services/api/app/main.py` | Includes the scoped router (3 routes) and adds `X-Kunkor-Operations-Key` to the CORS allowed headers. |
| `services/api/tests/test_s5_02a_scoped_operations.py` | 42 offline tests (see §3). |
| `docs/PHASE_6_SECURITY_REGISTER.md` | D-18 item moved to `PARTIAL — scoped ops API + MCP adapter landed; n8n workflows not yet migrated`; route count updated `52 -> 55`. |

## 2. Security properties proven

- **Credential isolation.** The shared admin key is rejected on `/api/v1/operations/*`
  (`401`) and the operations key is rejected on `/api/v1/admin/*` (`403`). The
  operations key in `X-Admin-Api-Key` or `Authorization: Bearer` is rejected (`401`).
- **Per-scope authorization.** An empty allowlist grants nothing. A key limited to
  `ops:health:read` gets `403` on outbox health and audit write.
- **Fail-closed configuration.** `KUNKOR_OPERATIONS_ENABLED` defaults `False` (`503`).
  Unset, short, whitespace-padded or placeholder keys return `503`; in production
  the validator refuses to boot with an unusable key or one equal to `ADMIN_API_KEY`.
- **Aggregate-only outbox.** The scoped route returns exactly
  `{pending, dead_letter, oldest_pending_seconds}`; no rows, no PII. A monkeypatched
  repository returning an extra key is sliced away.
- **Audit integrity.** Automation-originated audit rows always have
  `actor_user_id IS NULL` and `student_id IS NULL`; the append-only trigger on
  `audit_events` is unchanged.
- **No privileged surface leaks.** The scoped prefix does not expose outbox retry,
  flags, entitlements, student listings, audit reads or content admin
  (`404`/`405`); the ten `/api/v1/admin/*` routes and the other 42 routes are
  byte-identical.
- **MCP adapter boundary.** No `psycopg`, `app.core.db`, `get_db_connection` or raw
  `SELECT` in the adapter; every tool delegates to injected callables and re-checks
  the credential, scope and typed payload. Unknown tools are rejected.
- **Route coverage.** 55 routes, 100% deny-by-default authorization.

## 3. Local evidence (offline, disposable PG 16.16 on 127.0.0.1:5435)

- **VERIFIED** `python -m pytest -rs -q`: **647 passed, 0 skipped** (605 baseline +
  42 new); includes role isolation 7/7 and cleanup 5/5. Commands ran with
  `KUNKOR_ROLE_TEST=1`, `KUNKOR_ROLE_TEST_DSN=postgresql://kunkor@127.0.0.1:5435/kunkor_roles_test`,
  `NINEROUTER_ENABLED=false`, `TELEGRAM_DELIVERY_ENABLED=false`.
- **VERIFIED** `python -m scripts.evaluate_plans --with-api --benchmark --output …`:
  exit 0, `passed=true`, `summary {total: 44, passed: 44, failed: 0}`
  (`scope: planning_and_api_and_benchmark`).
- **VERIFIED** `ruff check .` — All checks passed!; `mypy app` — no issues in 54
  source files; `scripts/check_authz_matrix.py` — Evaluated **55** routes, 100%;
  `scripts/check_imports.py` — 0 violations; `scripts/migrate_check.py` — 17 → 17 → 17;
  `actionlint -no-color` — exit 0; `gitleaks git --config .gitleaks.toml --redact` —
  no findings; `git diff --check` — 0 whitespace errors, 0 `***` redaction artifacts,
  0 `/Users/` paths.
- **VERIFIED** disposable PG16 cluster stopped and removed after the run; 0 leftover
  processes or data directories.

## 4. Deferred / not in this slice

- n8n workflow migration off `/api/v1/admin/*` and the shared `ADMIN_API_KEY`
  (`automation/n8n/workflows/*` untouched) — the remaining part of D-18.
- Stdio/JSON-RPC MCP CLI entrypoint (PR-F).
- Any live 9router, Telegram or n8n activation (separate owner gates; all off).
- Remote push / PR #24 and merge remain separate approval gates.
