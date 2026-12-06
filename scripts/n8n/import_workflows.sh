#!/usr/bin/env bash
# =============================================================================
# Kunkor — Import workflows from Git into the n8n staging container
# Usage: bash scripts/n8n/import_workflows.sh
# Source: automation/n8n/workflows/*.json
#
# Method: `n8n import:workflow` CLI inside the container (verified on v1.80.1).
# The public HTTP API requires an owner-created API key (n8n UI → Settings →
# Public API → API Keys); the CLI path works immediately and is idempotent
# (re-importing updates the workflow, never duplicates it).
# =============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
COMPOSE="docker compose -f ${REPO_ROOT}/infra/n8n/docker-compose.n8n.yml"
WORKFLOW_DIR="${REPO_ROOT}/automation/n8n/workflows"

if [ ! -d "$WORKFLOW_DIR" ]; then
  echo "[import] ERROR: Workflow directory not found: ${WORKFLOW_DIR}" >&2
  exit 1
fi

if ! docker info >/dev/null 2>&1; then
  echo "[import] ERROR: Docker daemon is not running." >&2
  exit 1
fi

if ! $COMPOSE ps n8n | grep -q "Up"; then
  echo "[import] ERROR: kunkor-n8n-1 is not running. Start it with:" >&2
  echo "  docker compose -f infra/n8n/docker-compose.n8n.yml up -d" >&2
  exit 1
fi

count=0
ok=0
fail=0
for wf in "$WORKFLOW_DIR"/*.json; do
  [ -f "$wf" ] || continue
  name="$(basename "$wf" .json)"
  echo "[import] ${name}"

  # JSON validity pre-check (fail fast, before touching the container)
  if ! python3 -c "import json,sys; json.load(open('$wf'))" 2>/dev/null; then
    echo "[import]   ❌ invalid JSON — skipping"
    fail=$((fail + 1))
    count=$((count + 1))
    continue
  fi

  # Copy into container, then import via CLI
  if docker cp "$wf" kunkor-n8n-1:/tmp/"$name".json \
      && docker exec kunkor-n8n-1 n8n import:workflow --input=/tmp/"$name".json 2>&1 \
      | grep -q "Successfully imported"; then
    echo "[import]   ✅ imported"
    ok=$((ok + 1))
  else
    echo "[import]   ❌ import failed"
    fail=$((fail + 1))
  fi
  count=$((count + 1))
done

echo "[import] Current workflows in n8n:"
docker exec kunkor-n8n-1 n8n list:workflow 2>/dev/null || true

echo "[import] Done. ${count} file(s) processed: ${ok} ok, ${fail} failed."
[ "$fail" -eq 0 ] || exit 1
