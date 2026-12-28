# Local Staging — full local runtime stack

**Scope:** single-host `LOCAL_DEV_STAGING` on the developer Mac, against
`origin/main`. No deployment, no VPS, no live 9router or Telegram calls by
default. The five governance boundaries stay in FastAPI + PostgreSQL: this file
adds no domain code, only a compose definition, two provisioning scripts and
this runbook.

| Component | Image / build | Host bind (loopback only) |
| --- | --- | --- |
| PostgreSQL 16 | `mirror.gcr.io/library/postgres:16-alpine` | `127.0.0.1:5435` |
| FastAPI (`api`) | `services/api/Dockerfile` (runtime UID 1001) | `127.0.0.1:8010` |
| Next.js (`web`) | `apps/web/Dockerfile` (runtime UID 1001) | `127.0.0.1:3002` |
| `outbox-worker` | `services/api/Dockerfile`, `python -m app.workers.outbox_worker --interval 2.0` | none |

`api` and `outbox-worker` reach the host 9router through
`host.docker.internal` (`extra_hosts: host.docker.internal:host-gateway`);
`127.0.0.1` inside a container is the container itself.

`docker-compose.yml` and `docker-compose.prod.yml` are untouched. This file is
standalone (`docker-compose.local.yml`), so the dev and CI smoke definitions
keep their existing behaviour.

## 1. Bring-up (5 steps)

```bash
repo=<repo-root>; cd "$repo"

# 1) Generate the untracked .env.local (mode 600, random secrets, refuses overwrite)
bash scripts/local/generate_local_env.sh

# 2) Start only the database first (roles do not exist yet)
docker compose -f docker-compose.local.yml --env-file .env.local up -d db

# 3) Migrations 0001..0017 + the two non-superuser roles + runtime_roles.sql grants
#    (builds the API image for the migration runner; uses the owner DSN only here)
bash scripts/local/provision_roles.sh --env-file .env.local

# 4) Build and start the rest (api, web, outbox-worker all connect as kunkor_runtime)
docker compose -f docker-compose.local.yml --env-file .env.local up -d --build

# 5) Health checks (all loopback)
curl -sS http://127.0.0.1:8010/healthz              # {"status":"ok"}
curl -sS http://127.0.0.1:3002/api/healthz          # {"status":"ok"}
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3002/student  # 200

# 6) Tear down and delete the generated secrets
docker compose -f docker-compose.local.yml --env-file .env.local down -v
rm -f .env.local
```

Order matters: `outbox-worker` polls `outbox_events` every 2 s, so starting it
before the migrations exist logs `OperationalError` (caught and retried) until
the schema appears. Step 2/3/4 above keeps the steady state at zero errors;
`docker compose ... logs outbox-worker` should show only `Outbox worker started`.

`scripts/local/generate_local_env.sh` writes `POSTGRES_PASSWORD`,
`KUNKOR_RUNTIME_PASSWORD`, `KUNKOR_OPERATOR_PASSWORD`, `ADMIN_API_KEY`,
`TELEGRAM_WEBHOOK_SECRET`, two separate 32-byte keyrings
(`KUNKOR_FIELD_KEYS`/`KUNKOR_FIELD_KEY_CURRENT` in the `kunkor-field-v1:`
namespace and `KUNKOR_BACKUP_KEYS`/`KUNKOR_BACKUP_KEY_CURRENT` in
`kunkor-backup-v1:`) and prints only the output path. It never prints a value;
re-run with `--force` to rotate.

`scripts/local/provision_roles.sh` is the only place that uses the schema owner
(`POSTGRES_USER`): it applies `scripts/migrate.py`, creates `kunkor_runtime` and
`kunkor_operator` as fresh unprivileged logins (`NOSUPERUSER NOCREATEDB
NOCREATEROLE NOREPLICATION NOBYPASSRLS`) and applies
`services/api/scripts/runtime_roles.sql`. The `api` and `outbox-worker`
containers connect only as `kunkor_runtime`; the owner DSN never reaches them.

### Roles and schema head (expected output)

`provision_roles.sh` ends with a verified read-back:

```
roles|kunkor_operator|t|f|f|f|f|f
roles|kunkor_runtime|t|f|f|f|f|f
migrations|17|0017_ai_token_reservations
roles_ok
```

`rolsuper=false` for both roles; `count(*) = 17` rows in
`public.schema_migrations` with the head at `0017`.

### Environment values worth knowing

- `ENVIRONMENT=staging` (not `production`) so the production-only validators
  (non-default admin key, non-default DB password, CORS default) do not apply;
  `kunkor_runtime` still has no superuser/DDL rights.
- `KUNKOR_ENV_FILE=""` is set on both containers so a stray `.env` inside the
  build context can never override the compose environment.
- `CORS_ALLOWED_ORIGINS` is left unset on purpose: the built-in default
  (`http://localhost:3002`, `http://127.0.0.1:3002`, `http://localhost:3000`)
  already matches this stack. Do NOT pass it as a comma-separated env value —
  pydantic-settings parses list fields from env as JSON and raises
  `SettingsError` before the comma-splitting validator runs (use a JSON array if
  an override is ever required).
- `NINEROUTER_ENABLED=false` and `TELEGRAM_DELIVERY_ENABLED=false` are the
  defaults in both the generator and `.env.local.example`. Turning either on is
  an owner gate, not a local default.

## 2. 9router on `:20128` — configuration traps

9router runs on the macOS host (not inside the compose network).
`NINEROUTER_API_BASE` is therefore `http://host.docker.internal:20128`; the
`api` and `outbox-worker` services carry the `extra_hosts` mapping. From the
host itself the same endpoint is `http://127.0.0.1:20128`.

The generated defaults are balanced for combo `nemo` (TASK-S4-05 measured
latency 13.7–35.3 s per one-unit call):

| Setting | Value |
| --- | --- |
| `NINEROUTER_MODEL` / `NINEROUTER_TOKEN_BUDGET_MODEL` | `nemo` / `nemo` (must match, or the reservation is denied) |
| `NINEROUTER_INPUT_TOKEN_UPPER_BOUND` | `16384` |
| `NINEROUTER_MAX_OUTPUT_TOKENS` | `2048` (256..8192) |
| `NINEROUTER_STUDENT_DAILY_TOKENS` | `20000` |
| `NINEROUTER_GLOBAL_DAILY_TOKENS` | `50000` |
| `NINEROUTER_ATTEMPT_COST_CEILING_USD` | `0.005` |
| `NINEROUTER_TIMEOUT_SECONDS` | `45` (ceiling 120) |

**Trap 1 — the reservation is the sum.** `reserve_daily_attempt` charges
`input_upper_bound + max_output_tokens` to both the global and the per-student
token counters *before* the HTTP call. `16384 + 2048 = 18432`. If
`NINEROUTER_STUDENT_DAILY_TOKENS` is below that sum (or below any previously
accounted amount plus it), every call fails closed with `status_code 429` and
zero outbound HTTP requests. Raising `MAX_OUTPUT_TOKENS` or
`INPUT_TOKEN_UPPER_BOUND` without raising `STUDENT_DAILY_TOKENS` (or
`GLOBAL_DAILY_TOKENS`) silently disables the provider.

**Trap 2 — the model name must match the token budget.** A token reservation is
only attempted when `NINEROUTER_MODEL == NINEROUTER_TOKEN_BUDGET_MODEL`; if the
two differ the provider refuses before any network call.

**Trap 3 — the cost ceiling is a Decimal.** Set
`NINEROUTER_ATTEMPT_COST_CEILING_USD` through the environment (like the
generator does). Assigning a Python `float` onto the setting in a script raises
`TypeError` inside the reservation; `0` means "unpriced → fail closed".

**Trap 4 — `stream: false`.** The adapter sends `"stream": false`; a routed
provider that answers `text/event-stream` anyway is treated as a contract breach
and falls back (it does not retry).

Switch-on is an owner decision: set `NINEROUTER_ENABLED=true` and
`NINEROUTER_API_KEY=<host key>` in `.env.local`, then `up -d` the `api` and
`outbox-worker` services. Keep the 9router process on the host stopped until
that decision.

## 3. Optional ephemeral HTTPS tunnel (Telegram webhook + `/student` Mini App)

Only needed to exercise Telegram against this local stack. It is a temporary,
owner-approved exposure of the local API; never leave it running.

Prerequisites: `cloudflared` on the Mac (`brew install cloudflared`; verified
locally at `/opt/homebrew/bin/cloudflared`), a test bot, and an owner-controlled
allowlist (private chat id) — never a real student.

```bash
# Terminal A — ephemeral quick tunnel to the local API (no account required).
# Prints a https://<random>.trycloudflare.com URL. That URL is public.
cloudflared tunnel --url http://127.0.0.1:8010 --no-autoupdate

# Terminal B — register the Telegram webhook for the test bot (test bot only)
curl -sS -X POST "https://api.telegram.org/bot<BOT_TOKEN>/setWebhook" \
  -d "url=https://<random>.trycloudflare.com/api/v1/telegram/webhook" \
  -d "secret_token=<TELEGRAM_WEBHOOK_SECRET>"
```

- `TELEGRAM_DELIVERY_ENABLED` stays `false` unless the owner gates it; the
  webhook route itself is authenticated by `X-Telegram-Bot-Api-Secret-Token`
  (`TELEGRAM_WEBHOOK_SECRET`), so an unauthenticated public hit is rejected 403.
- To open the `/student` Mini App, the page must be served over HTTPS inside
  Telegram: point a second ephemeral tunnel at the web port
  (`cloudflared tunnel --url http://127.0.0.1:3002`) and use *that* URL as the
  Mini App URL. `/student` refuses to fake a login outside Telegram — a browser
  visitor sees the Persian notice, by design (TASK-S4-04).
- Shutdown after testing: `Ctrl-C` the tunnel process, then
  `curl -sS -X POST "https://api.telegram.org/bot<BOT_TOKEN>/deleteWebhook"` so
  Telegram stops delivering to a URL that no longer exists. Verify the listener
  is gone with `lsof -nP -iTCP -sTCP:ESTABLISHED | grep cloudflared`.
- The tunnel exposes the loopback API to the internet for its lifetime. Use it
  only for a short dedicated window, with the test bot and synthetic data, and
  stop it before leaving the machine.

## 4. What this pack deliberately does not do

- No change to `docker-compose.yml`, `docker-compose.prod.yml`, `services/api/app`
  or `apps/web/src`.
- No live 9router call, no Telegram call, no VPS/deployment.
- No seeding of the educational catalog: `scripts/seed_dev.py` keeps it empty
  (D-13); synthetic content lives in tests only.
- No secrets in Git: `.env.local` is gitignored (`.gitignore` line for
  `.env.local`); only `.env.local.example` with unusable placeholders is tracked.

## 5. CI config gate

`.github/workflows/ci.yml` validates the definition without starting anything:

```bash
docker compose -f docker-compose.local.yml --env-file .env.local.example config --quiet
```

## Scoped Operations API (local opt-in)

- **Fail-closed defaults:** `KUNKOR_OPERATIONS_ENABLED=false`,
  `KUNKOR_OPERATIONS_API_KEY` empty, and `KUNKOR_OPERATIONS_SCOPES` empty; the
  API returns `503` until enabled.
- **Opt-in steps:** run `scripts/local/generate_local_env.sh --force` (it now
  writes a distinct `KUNKOR_OPERATIONS_API_KEY`, `>=32` chars, never printed),
  set `KUNKOR_OPERATIONS_ENABLED=true` and
  `KUNKOR_OPERATIONS_SCOPES=ops:health:read,ops:outbox:read,ops:audit:write`,
  then restart the `api` service:
  ```bash
  docker compose -f docker-compose.local.yml --env-file .env.local up -d api
  ```
- **Caller authentication:** automation callers must send the header
  `X-Kunkor-Operations-Key`. The shared `ADMIN_API_KEY` is rejected (`401`) on
  `/api/v1/operations/*`, and the operations key is rejected on
  `/api/v1/admin/*` (`403`).
- **Status code behavior:** `401` for a missing or wrong key, `403` for a valid
  key without the required scope, and `503` when disabled or misconfigured.
- **n8n workflow status:** workflow `00_global_error_handler` targets
  `POST /api/v1/operations/audit-events` with the `X-Kunkor-Operations-Key`
  header; workflows `01` and `02` are unchanged; workflow
  `03_human_approval_notification_template` is `DEFERRED/QUARANTINED` and still
  points at the legacy admin outbox route (no new outbox-retry endpoint is added
  in this change).
- **MCP adapter scope:** `mcp_adapter.py` exposes an in-process registry only;
  a stdio/JSON-RPC entrypoint, `org/` and `tools/org-dashboard/` ports are
  deferred post-pilot.
- **Current runtime state:** no deployment, no live 9router, and no Telegram
  delivery (`NINEROUTER_ENABLED=false`, `TELEGRAM_DELIVERY_ENABLED=false`).
````
