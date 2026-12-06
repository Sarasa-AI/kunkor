#!/usr/bin/env bash
# =============================================================================
# Kunkor — Export workflows from the n8n staging container to Git
# Usage: bash scripts/n8n/export_workflows.sh [--out DIR]
# Output: <out>/workflows-export-<timestamp>.json  (default: backup/)
#
# Method: `n8n export:workflow --all` CLI inside the container (verified on
# v1.80.1). Exported JSON contains workflow definitions only — credentials
# are stored separately in n8n-db and are NOT exported here.
# =============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUT_DIR="${REPO_ROOT}/backup"
if [ "${1:-}" = "--out" ] && [ -n "${2:-}" ]; then
  OUT_DIR="$2"
fi
mkdir -p "$OUT_DIR"

TIMESTAMP=$(date +%Y%m%d-%H%M%S)
EXPORT_FILE="${OUT_DIR}/workflows-export-${TIMESTAMP}.json"

if ! docker info >/dev/null 2>&1; then
  echo "[export] ERROR: Docker daemon is not running." >&2
  exit 1
fi

if ! docker compose -f "${REPO_ROOT}/infra/n8n/docker-compose.n8n.yml" ps n8n | grep -q "Up"; then
  echo "[export] ERROR: kunkor-n8n-1 is not running." >&2
  exit 1
fi

echo "[export] Exporting all workflows → ${EXPORT_FILE}"
docker exec kunkor-n8n-1 n8n export:workflow --all --output=/tmp/n8n-export.json 2>&1 | tail -1
docker cp kunkor-n8n-1:/tmp/n8n-export.json "$EXPORT_FILE"

# Validate the exported JSON on the host
python3 - "$EXPORT_FILE" <<'EOF'
import json, sys
path = sys.argv[1]
with open(path) as f:
    data = json.load(f)
wfs = data if isinstance(data, list) else data.get("workflows", [])
print(f"[export] Valid JSON — {len(wfs)} workflows exported")
for w in wfs:
    print(f"[export]   - {w.get('name')} (nodes={len(w.get('nodes', []))})")
EOF

echo "[export] SUCCESS: ${EXPORT_FILE}"
