#!/usr/bin/env bash
# =============================================================================
# Kunkor — Backup n8n database (PostgreSQL 16, isolated n8n-db)
# Usage: bash scripts/n8n/backup_n8n_db.sh
# Output: backup/kunkor-n8n-db-<timestamp>.sql.gz
#
# Method: `pg_dump` piped out of the container via docker exec — no local
# pg_dump required, no file written inside the container, works from the
# macOS host. Output is gzipped SQL (portable, inspectable).
# =============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
COMPOSE="docker compose -f ${REPO_ROOT}/infra/n8n/docker-compose.n8n.yml"
BACKUP_DIR="${REPO_ROOT}/backup"
mkdir -p "$BACKUP_DIR"

TIMESTAMP=$(date +%Y%m%d-%H%M%S)
DUMP_FILE="${BACKUP_DIR}/kunkor-n8n-db-${TIMESTAMP}.sql.gz"

echo "[backup] Target: ${DUMP_FILE}"

if ! docker info >/dev/null 2>&1; then
  echo "[backup] ERROR: Docker daemon is not running. Please start Docker." >&2
  exit 1
fi

if ! $COMPOSE ps n8n-db | grep -q "Up"; then
  echo "[backup] ERROR: n8n-db is not running. Start it with:" >&2
  echo "  docker compose -f infra/n8n/docker-compose.n8n.yml up -d" >&2
  exit 1
fi

# Dump the logical schema+data, gzip it, write straight to the host backup dir.
# --clean --if-exists: include DROP statements so the dump can be restored into
# an EXISTING database (not just a fresh one) without function/table conflicts.
if ! $COMPOSE exec -T n8n-db pg_dump -U kunkor_n8n -d kunkor_n8n --clean --if-exists 2>/dev/null | gzip > "$DUMP_FILE"; then
  echo "[backup] ERROR: pg_dump pipeline failed" >&2
  rm -f "$DUMP_FILE"
  exit 1
fi

if [ -f "$DUMP_FILE" ] && [ -s "$DUMP_FILE" ]; then
  SIZE=$(stat -f%z "$DUMP_FILE" 2>/dev/null || stat -c%s "$DUMP_FILE" 2>/dev/null || echo "unknown")
  # Sanity: file must be a valid gzip
  if gzip -t "$DUMP_FILE" 2>/dev/null; then
    echo "[backup] SUCCESS: ${DUMP_FILE} (${SIZE} bytes, gzip OK)"
  else
    echo "[backup] ERROR: gzip integrity check failed" >&2
    exit 1
  fi
else
  echo "[backup] ERROR: Dump file not created or empty" >&2
  exit 1
fi
