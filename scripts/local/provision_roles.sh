#!/usr/bin/env bash
# Provision the Local Staging database with a running docker-compose.local.yml stack.
#
# Usage:
#   bash scripts/local/provision_roles.sh [--env-file PATH] [--project NAME]
#
# Defaults: --env-file .env.local --project kunkor-local-staging
#
# Steps (all idempotent, no secret is ever printed):
#   1. wait for the PostgreSQL 16 container to accept connections
#   2. apply migrations 0001..0017 as the schema owner (POSTGRES_USER) using the
#      production API image's own runner (docker compose run ... app/scripts/migrate.py)
#   3. create the two fresh, unprivileged login roles kunkor_runtime and
#      kunkor_operator (NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS)
#   4. apply services/api/scripts/runtime_roles.sql (least-privilege grants)
#   5. verify: roles are non-superuser, 17 migrations applied, schema head is 0017
set -euo pipefail

ENV_FILE=".env.local"
PROJECT="kunkor-local-staging"
while [ $# -gt 0 ]; do
  case "$1" in
    --env-file)
      [ $# -ge 2 ] || { echo "provision_roles: --env-file needs a path" >&2; exit 2; }
      ENV_FILE="$2"; shift 2 ;;
    --project)
      [ $# -ge 2 ] || { echo "provision_roles: --project needs a name" >&2; exit 2; }
      PROJECT="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,15p' "$0"; exit 0 ;;
    *)
      echo "provision_roles: unknown argument: $1" >&2; exit 2 ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"
if [ ! -f "$ENV_FILE" ]; then
  echo "provision_roles: $ENV_FILE not found; run scripts/local/generate_local_env.sh first." >&2
  exit 1
fi
COMPOSE=(docker compose -p "$PROJECT" -f docker-compose.local.yml --env-file "$ENV_FILE")

# Read the env file without `source` (values can contain quotes/JSON).
read_env() {
  python3 - "$ENV_FILE" "$1" <<'PY'
import sys
path, wanted = sys.argv[1], sys.argv[2]
for raw in open(path, encoding="utf-8"):
    line = raw.rstrip("\n")
    if not line or line.lstrip().startswith("#") or "=" not in line:
        continue
    key, _, value = line.partition("=")
    if key.strip() == wanted:
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        print(value)
        break
PY
}

POSTGRES_USER="$(read_env POSTGRES_USER)"; POSTGRES_USER="${POSTGRES_USER:-kunkor}"
POSTGRES_DB="$(read_env POSTGRES_DB)"; POSTGRES_DB="${POSTGRES_DB:-kunkor_local}"
POSTGRES_PASSWORD="$(read_env POSTGRES_PASSWORD)"
RUNTIME_PASSWORD="$(read_env KUNKOR_RUNTIME_PASSWORD)"
OPERATOR_PASSWORD="$(read_env KUNKOR_OPERATOR_PASSWORD)"
for name in POSTGRES_PASSWORD RUNTIME_PASSWORD OPERATOR_PASSWORD; do
  if [ -z "${!name}" ]; then
    echo "provision_roles: $name is empty in $ENV_FILE" >&2
    exit 1
  fi
done

echo "==> waiting for PostgreSQL 16 (project $PROJECT)"
for attempt in $(seq 1 30); do
  if "${COMPOSE[@]}" exec -T db pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB" >/dev/null 2>&1; then
    break
  fi
  if [ "$attempt" = "30" ]; then
    echo "provision_roles: database did not accept connections" >&2
    exit 1
  fi
  sleep 2
done

echo "==> applying migrations 0001..0017 as owner ($POSTGRES_USER)"
OWNER_DSN="postgresql://${POSTGRES_USER}:${POSTGRES_PASSWORD}@db:5432/${POSTGRES_DB}"
# `--build` so this works when only `db` is up (the documented first step).
DATABASE_URL="$OWNER_DSN" "${COMPOSE[@]}" run --rm --build --no-deps -T -e DATABASE_URL api \
  python scripts/migrate.py >/tmp/kunkor-local-migrate.log 2>&1 || {
    echo "provision_roles: migrations failed; last lines:" >&2
    tail -20 /tmp/kunkor-local-migrate.log >&2
    exit 1
  }
grep -E 'Applied migration|up to date' /tmp/kunkor-local-migrate.log | sed -n '1,20p' || true

echo "==> creating fresh unprivileged roles kunkor_runtime / kunkor_operator"
python3 - "$RUNTIME_PASSWORD" "$OPERATOR_PASSWORD" <<'PY' | "${COMPOSE[@]}" exec -T db psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -q
import sys

runtime_pw, operator_pw = sys.argv[1], sys.argv[2]
for role, password in (("kunkor_runtime", runtime_pw), ("kunkor_operator", operator_pw)):
    print(
        "DO $$ BEGIN "
        f"IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{role}') THEN "
        f"CREATE ROLE {role} LOGIN PASSWORD '{password}' "
        "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; "
        "ELSE "
        f"ALTER ROLE {role} WITH LOGIN PASSWORD '{password}' "
        "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; "
        "END IF; END $$;"
    )
PY

echo "==> applying services/api/scripts/runtime_roles.sql"
"${COMPOSE[@]}" exec -T db psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -q \
  < services/api/scripts/runtime_roles.sql

echo "==> verifying role flags and schema head"
"${COMPOSE[@]}" exec -T db psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -At -F '|' -c "
SELECT 'roles', rolname,
       rolcanlogin::text, rolsuper::text, rolcreatedb::text, rolcreaterole::text,
       rolreplication::text, rolbypassrls::text
FROM pg_catalog.pg_roles WHERE rolname IN ('kunkor_runtime','kunkor_operator') ORDER BY rolname;
SELECT 'migrations', count(*)::text, max(version) FROM public.schema_migrations;
"
"${COMPOSE[@]}" exec -T db psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -At -c "
SELECT CASE WHEN count(*) = 2 THEN 'roles_ok' ELSE 'roles_missing' END
  FROM pg_catalog.pg_roles
 WHERE rolname IN ('kunkor_runtime','kunkor_operator')
   AND rolcanlogin AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole
   AND NOT rolreplication AND NOT rolbypassrls;
"
echo "provision_roles: done"
