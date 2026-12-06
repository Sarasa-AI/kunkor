#!/usr/bin/env bash
# =============================================================================
# Kunkor — Restore n8n database from a .sql.gz backup
# Usage: bash scripts/n8n/restore_n8n_db.sh <backup-file.sql.gz>
#
# Safety:
#   - Stops the n8n container first (no active connections during restore).
#   - Refuses to run unless the file is a valid gzip and non-empty.
#   - Restores into the SAME kunkor_n8n database (dev-staging only; for a
#     production system use a fresh database + cutover window).
#   - Prints a row-count summary of key tables after restore.
# =============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
COMPOSE="docker compose -f ${REPO_ROOT}/infra/n8n/docker-compose.n8n.yml"

if [ -z "${1:-}" ]; then
  echo "[restore] Usage: bash scripts/n8n/restore_n8n_db.sh <backup-file.sql.gz>" >&2
  exit 1
fi

BACKUP_FILE="$1"

if [ ! -f "$BACKUP_FILE" ]; then
  echo "[restore] ERROR: Backup file not found: $BACKUP_FILE" >&2
  exit 1
fi
if ! gzip -t "$BACKUP_FILE" 2>/dev/null; then
  echo "[restore] ERROR: $BACKUP_FILE is not a valid gzip file" >&2
  exit 1
fi

if ! docker info >/dev/null 2>&1; then
  echo "[restore] ERROR: Docker daemon is not running." >&2
  exit 1
fi
if ! $COMPOSE ps n8n-db | grep -q "Up"; then
  echo "[restore] ERROR: n8n-db is not running." >&2
  exit 1
fi

echo "[restore] Stopping n8n container (restore window)..."
$COMPOSE stop n8n

echo "[restore] Restoring ${BACKUP_FILE} → kunkor_n8n ..."
gunzip -c "$BACKUP_FILE" | $COMPOSE exec -T n8n-db \
  psql -U kunkor_n8n -d kunkor_n8n -X -v ON_ERROR_STOP=1 -q

echo "[restore] Postgres row counts after restore:"
$COMPOSE exec -T n8n-db psql -U kunkor_n8n -d kunkor_n8n -X -t -c \
  "SELECT 'workflow_entity', count(*) FROM workflow_entity
   UNION ALL SELECT 'execution_entity', count(*) FROM execution_entity
   UNION ALL SELECT 'user', count(*) FROM \"user\";" 2>/dev/null || true

echo "[restore] Starting n8n container..."
$COMPOSE start n8n

echo "[restore] DONE. Verify with: curl -s http://127.0.0.1:${N8N_HOST_PORT:-5679}/healthz"
