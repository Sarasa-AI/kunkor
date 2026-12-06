#!/usr/bin/env bash
# =============================================================================
# Kunkor — Verify n8n environment acceptance checklist
# Usage: bash scripts/n8n/verify_n8n_env.sh
# =============================================================================
set -euo pipefail

PASS=0
FAIL=0
SKIP=0
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE="docker compose -f ${REPO_ROOT}/infra/n8n/docker-compose.n8n.yml"
# Host-side n8n port (default 5679 — avoids collision with other n8n containers on 5678)
N8N_HOST_PORT="${N8N_HOST_PORT:-5679}"
N8N_BASE="http://127.0.0.1:${N8N_HOST_PORT}"

pass() { echo "  ✅ $1"; PASS=$((PASS + 1)); }
fail() { echo "  ❌ $1"; FAIL=$((FAIL + 1)); }
skip() { echo "  ⏭ $1"; SKIP=$((SKIP + 1)); }

echo "============================================================================="
echo "Kunkor n8n Environment Verification Checklist"
echo "Date: $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "============================================================================="

# ── 1. Docker daemon ───────────────────────────────────────────────────────
echo "[1] Docker daemon"
if docker info >/dev/null 2>&1; then
  pass "Docker daemon running"
else
  fail "Docker daemon not running"
fi

# ── 2. Compose validation ──────────────────────────────────────────────────
echo "[2] Compose configuration"
if docker compose -f infra/n8n/docker-compose.n8n.yml config >/dev/null 2>&1; then
  pass "docker-compose.n8n.yml validates"
else
  fail "docker-compose.n8n.yml has errors"
fi

# ── 3. Services up ─────────────────────────────────────────────────────────
echo "[3] Services health"
for svc in n8n-db n8n ai-gateway-mock; do
  if docker compose -f infra/n8n/docker-compose.n8n.yml ps "$svc" 2>/dev/null | grep -q "Up"; then
    pass "${svc} is running"
  else
    fail "${svc} not running"
  fi
done

# ── 4. n8n health ──────────────────────────────────────────────────────────
echo "[4] n8n /healthz"
HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" "${N8N_BASE}/healthz" 2>/dev/null || echo "000")
if [ "$HTTP_CODE" = "200" ]; then
  pass "n8n /healthz returns 200 on ${N8N_BASE}"
else
  fail "n8n /healthz returned ${HTTP_CODE} (expected on ${N8N_BASE})"
fi

# ── 5. AI gateway mock ─────────────────────────────────────────────────────
echo "[5] AI gateway mock"
MODELS=$(curl -s http://127.0.0.1:8080/v1/models 2>/dev/null || echo "{}")
if echo "$MODELS" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert "data" in d and len(d["data"])>0' 2>/dev/null; then
  pass "ai-gateway-mock /v1/models returns models"
else
  fail "ai-gateway-mock /v1/models failed"
fi

# ── 6. Network isolation ───────────────────────────────────────────────────
echo "[6] Network isolation"
N8N_NET=$(docker compose -f infra/n8n/docker-compose.n8n.yml config --services 2>/dev/null | head -1)
if docker network ls --filter name=kunkor-n8n-net --format "{{.Name}}" 2>/dev/null | grep -q kunkor-n8n-net; then
  pass "kunkor-n8n-net exists"
else
  fail "kunkor-n8n-net not found (services not started)"
fi

# ── 7. Webhook reachability (n8n server responds on port) ──────────────────
echo "[7] n8n webhook port reachable"
WEBHOOK_STATUS=$(curl -s -o /dev/null -w "%{http_code}" \
  -X POST "${N8N_BASE}/webhook/test-kunkor-bridge" \
  -H "Content-Type: application/json" \
  -d '{"invalid_field": true}' 2>/dev/null || echo "000")
# 404 = server up, route not registered (expected before owner setup / activation)
if [ "$WEBHOOK_STATUS" != "000" ]; then
  pass "n8n webhook port reachable (HTTP ${WEBHOOK_STATUS}; 404 expected for unregistered test path)"
else
  fail "n8n webhook port not reachable"
fi

# ── 8. Live test suite (Python): 429 retry, CLI import/export, backup/restore,
#      restart persistence, gitleaks ─────────────────────────────────────────
echo "[8] Live test suite (scripts/n8n/verify_n8n_env.py)"
if [ -f "${REPO_ROOT}/scripts/n8n/verify_n8n_env.py" ]; then
  if (cd "$REPO_ROOT" && python3 -B scripts/n8n/verify_n8n_env.py); then
    pass "Live test suite passed (no REFUTED results)"
  else
    fail "Live test suite reported REFUTED results (see output above)"
  fi
else
  fail "scripts/n8n/verify_n8n_env.py not found"
fi

# ── 11. Backup/Restore scripts ─────────────────────────────────────────────
echo "[11] Backup/Restore scripts"
for script in backup_n8n_db.sh restore_n8n_db.sh export_workflows.sh import_workflows.sh; do
  path="${REPO_ROOT}/scripts/n8n/${script}"
  if [ -f "$path" ] && [ -x "$path" ]; then
    pass "${script} exists and executable"
  elif [ -f "$path" ]; then
    chmod +x "$path"
    pass "${script} exists (made executable)"
  else
    fail "${script} not found"
  fi
done

# ── 12. Workflow JSON validity ─────────────────────────────────────────────
echo "[12] Workflow JSON validity"
wf_ok=0
wf_fail=0
for wf in "${REPO_ROOT}"/automation/n8n/workflows/*.json; do
  if [ -f "$wf" ]; then
    if python3 -c "import json; json.load(open('$wf'))" 2>/dev/null; then
      wf_ok=$((wf_ok + 1))
    else
      wf_fail=$((wf_fail + 1))
      echo "  ❌ Invalid JSON: $wf"
    fi
  fi
done
if [ $wf_fail -eq 0 ] && [ $wf_ok -gt 0 ]; then
  pass "${wf_ok} workflow JSON files valid"
elif [ $wf_ok -eq 0 ]; then
  fail "No workflow JSON files found"
else
  fail "${wf_ok} OK, ${wf_fail} invalid"
fi

# ── Summary ────────────────────────────────────────────────────────────────
echo ""
echo "============================================================================="
echo "Summary: ${PASS} passed, ${FAIL} failed, ${SKIP} skipped"
echo "============================================================================="

if [ $FAIL -gt 0 ]; then
  echo "❌ Some checks failed. Review output above." >&2
  exit 1
else
  echo "✅ All active checks passed."
fi
