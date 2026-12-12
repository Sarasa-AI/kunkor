#!/usr/bin/env python3
"""Kunkor n8n Environment — Full Acceptance Verification (live tests).

Run after:  docker compose -f infra/n8n/docker-compose.n8n.yml up -d --build
Working dir must be the repo root (/Users/sarasa/kunkor).

Outputs structured lines:
  RESULT <test_name> <VERIFIED|REFUTED|UNTESTED> <details>

Exit code: 0 if no REFUTED results (UNTESTED does not fail the run).
"""

import gzip
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime

REPO = "/Users/sarasa/kunkor"
COMPOSE = f"{REPO}/infra/n8n/docker-compose.n8n.yml"
MOCK_URL = "http://127.0.0.1:8080"
N8N_URL = os.environ.get("N8N_URL", "http://127.0.0.1:5679")
RETRY_MOCK_PORT = 8081  # separate ephemeral instance for the 429 window test

passed = 0
refuted = 0
untested = 0
results: list = []


def record(test, status, detail):
    global passed, refuted, untested
    results.append(f"RESULT {test} {status} {detail}")
    if status == "VERIFIED":
        passed += 1
    elif status == "REFUTED":
        refuted += 1
    else:
        untested += 1


def http_get(url: str, timeout: int = 5, headers: dict | None = None) -> tuple[int, bytes]:
    try:
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return 0, str(e).encode()


def http_post(url: str, body: dict, timeout: int = 8) -> tuple[int, dict]:
    try:
        payload = json.dumps(body).encode()
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data: dict = json.loads(resp.read())
            return resp.status, data
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            parsed: dict = json.loads(raw)
            return e.code, parsed
        except Exception:
            return e.code, {"error": raw.decode(errors="replace")[:200]}
    except Exception as e:
        return 0, {"error": str(e)}


def sh(cmd, cwd=REPO, timeout=60):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
    return r.returncode, (r.stdout + r.stderr).strip()


# ══════════════════════════════════════════════════════════════════════════
# Test 1 — Container health
# ══════════════════════════════════════════════════════════════════════════

print("=== 1. Container Health ===")

code, raw = http_get(f"{MOCK_URL}/healthz")
data = json.loads(raw) if raw.startswith(b"{") else {}
if code == 200 and data.get("status") == "ok":
    record("1a_mock_healthz", "VERIFIED", f"mock /healthz → {json.dumps(data)}")
else:
    record("1a_mock_healthz", "REFUTED", f"expected 200/ok, got {code} {raw[:100]!r}")

code, _ = http_get(f"{N8N_URL}/healthz")
if code == 200:
    record("1b_n8n_healthz", "VERIFIED", "n8n /healthz → 200")
else:
    record("1b_n8n_healthz", "REFUTED", f"n8n /healthz returned {code}")

rc, out = sh(["docker", "compose", "-f", COMPOSE, "exec", "-T", "n8n-db",
              "psql", "-U", "kunkor_n8n", "-d", "kunkor_n8n", "-X", "-t", "-c", "SELECT 1"])
if rc == 0 and "1" in out:
    record("1c_pg16_healthy", "VERIFIED", "n8n-db PG16 → SELECT 1 OK")
else:
    record("1c_pg16_healthy", "REFUTED", f"pg check failed: rc={rc} {out[:100]}")

code, _ = http_get(f"{N8N_URL}/api/v1/workflows")
if code == 401:
    record("1d_n8n_api_auth_required", "VERIFIED", "n8n public API without key → 401 (deny-by-default)")
else:
    record("1d_n8n_api_auth_required", "REFUTED", f"expected 401 without key, got {code}")

# 9router reachability from INSIDE the n8n container (DNS only — no live request
# to 9router, per owner instruction: 9router integration is deferred).
rc, out = sh(["docker", "exec", "kunkor-n8n-1", "sh", "-c", "cat /etc/hosts | grep host.docker.internal"])
if rc == 0 and "host.docker.internal" in out:
    record("1e_host_docker_internal_dns", "VERIFIED",
           f"host.docker.internal resolves inside n8n container (line: {out.strip().splitlines()[0].strip()}) — 9router switch ready; no live request sent")
else:
    record("1e_host_docker_internal_dns", "REFUTED", f"/etc/hosts check rc={rc} {out[:100]}")


# ══════════════════════════════════════════════════════════════════════════
# Test 2 — AI mock behavior (structured output)
# ══════════════════════════════════════════════════════════════════════════

print("\n=== 2. Mock Gateway Behavior ===")

code, data = http_post(f"{MOCK_URL}/v1/chat/completions", {
    "model": "mock-structured",
    "messages": [{"role": "user", "content": "سلام"}],
})
if code == 200 and "choices" in data:
    try:
        inner = json.loads(data["choices"][0]["message"]["content"])
        if isinstance(inner, dict) and "summary_fa" in inner:
            record("2a_structured_json_output", "VERIFIED",
                   f"content parses to dict with keys {sorted(inner.keys())}")
        else:
            record("2a_structured_json_output", "REFUTED", f"unexpected structure: {inner}")
    except Exception as e:
        record("2a_structured_json_output", "REFUTED", f"content not valid JSON: {e}")
else:
    record("2a_structured_json_output", "REFUTED", f"expected 200+choices, got {code}")

code, raw = http_get(f"{MOCK_URL}/v1/models")
if code != 200:
    record("2b_models_list", "REFUTED", f"expected 200, got {code}")
else:
    try:
        mdata: dict = json.loads(raw)
        models = mdata.get("data", [])
        if len(models) == 3:
            record("2b_models_list", "VERIFIED", f"3 models: {[m['id'] for m in models]}")
        else:
            record("2b_models_list", "REFUTED", f"expected 3 models, got {len(models)}")
    except Exception as e:
        record("2b_models_list", "REFUTED", f"models response not valid JSON: {e}")


# ══════════════════════════════════════════════════════════════════════════
# Test 3 — 429 + Retry (live, against an ephemeral mock instance)
# ══════════════════════════════════════════════════════════════════════════

print("\n=== 3. 429 + Retry (live) ===")

mock_proc = None
try:
    env = dict(os.environ,
               MOCK_GATEWAY_PORT=str(RETRY_MOCK_PORT),
               MOCK_429_AFTER="2",
               MOCK_429_UNTIL="4")
    mock_proc = subprocess.Popen(
        [sys.executable, f"{REPO}/infra/n8n/ai_gateway_mock.py"],
        env=env, cwd=REPO,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    base = f"http://127.0.0.1:{RETRY_MOCK_PORT}"
    ready = False
    for _ in range(30):
        c, _ = http_get(f"{base}/healthz", timeout=1)
        if c == 200:
            ready = True
            break
        time.sleep(0.25)
    if not ready:
        record("3a_429_retry_window", "UNTESTED", "ephemeral mock did not become ready")
    else:
        # Expected sequence with AFTER=2, UNTIL=4:
        #   call1→200, call2→200, call3→429, call4→429, call5→200 (retry succeeded)
        expected = [200, 200, 429, 429, 200]
        got = []
        log = []
        for i in range(5):
            c, _ = http_post(f"{base}/v1/chat/completions", {
                "model": "retry-model",
                "messages": [{"role": "user", "content": f"call {i+1}"}],
            })
            got.append(c)
            log.append(f"call{i+1}:HTTP{c}")
            if c == 429:
                time.sleep(0.3)  # simulated retry backoff
        detail = " | ".join(log)
        if got == expected:
            record("3a_429_retry_window", "VERIFIED",
                   f"transient throttle window fired exactly: {detail} → retry (call5) succeeded with 200")
        else:
            record("3a_429_retry_window", "REFUTED", f"expected {expected}, got {got} → {detail}")
finally:
    if mock_proc:
        mock_proc.terminate()
        try:
            mock_proc.wait(timeout=5)
        except Exception:
            mock_proc.kill()


# ══════════════════════════════════════════════════════════════════════════
# Test 4 — n8n CLI: import/export workflows (live, v1.80.1)
# ══════════════════════════════════════════════════════════════════════════

print("\n=== 4. n8n CLI Import/Export (live) ===")

# Preflight: ensure n8n container is running (self-heal a stopped container)
rc0, out0 = sh(["docker", "inspect", "-f", "{{.State.Running}}", "kunkor-n8n-1"], timeout=30)
if rc0 != 0 or out0.strip() != "true":
    sh(["docker", "compose", "-f", COMPOSE, "start", "n8n"], timeout=120)
    time.sleep(12)

rc, out = sh(["docker", "exec", "kunkor-n8n-1", "n8n", "list:workflow"], timeout=60)
if rc == 0:
    record("4a_cli_list_workflow", "VERIFIED", "n8n list:workflow rc=0")
else:
    record("4a_cli_list_workflow", "REFUTED", f"rc={rc} {out[:100]}")

wf_files = sorted(f for f in os.listdir(f"{REPO}/automation/n8n/workflows") if f.endswith(".json"))
for wf in wf_files:
    sh(["docker", "cp", f"automation/n8n/workflows/{wf}", f"kunkor-n8n-1:/tmp/{wf}"], timeout=30)
    rc2, out2 = sh(["docker", "exec", "kunkor-n8n-1", "n8n", "import:workflow",
                    f"--input=/tmp/{wf}"], timeout=60)
    ok = rc2 == 0 and "Successfully imported" in out2
    last_line = out2.splitlines()[-1] if out2 else "no output"
    record(f"4b_import_{wf[:-5]}", "VERIFIED" if ok else "REFUTED", last_line)

rc, out = sh(["docker", "exec", "kunkor-n8n-1", "n8n", "list:workflow"], timeout=60)
names_after = [l.split("|", 1)[1].strip() for l in out.splitlines() if "|" in l]
missing = [wf[:-5] for wf in wf_files if wf[:-5] not in names_after]
if rc == 0 and not missing:
    record("4c_all_workflows_present", "VERIFIED", f"{len(names_after)} workflows in n8n: {names_after}")
else:
    record("4c_all_workflows_present", "REFUTED", f"missing: {missing}; listed: {names_after}")

rc, out = sh(["docker", "exec", "kunkor-n8n-1", "n8n", "export:workflow",
              "--all", "--output=/tmp/verify-export.json"], timeout=60)
export_ok, export_detail = False, f"export rc={rc} {out[:80]}"
if rc == 0:
    rc2, _ = sh(["docker", "cp", "kunkor-n8n-1:/tmp/verify-export.json", "/tmp/verify-export.json"], timeout=30)
    if rc2 == 0:
        try:
            data = json.load(open("/tmp/verify-export.json"))
            wfs = data if isinstance(data, list) else data.get("workflows", [])
            if len(wfs) >= 4:
                export_ok = True
                export_detail = f"exported {len(wfs)} workflows: {[w['name'] for w in wfs]}"
            else:
                export_detail = f"only {len(wfs)} workflows in export file"
        except Exception as e:
            export_detail = f"export file invalid: {e}"
record("4d_export_all_workflows", "VERIFIED" if export_ok else "REFUTED", export_detail)


# ══════════════════════════════════════════════════════════════════════════
# Test 5 — Backup / Restore (live: pg_dump → restore into scratch db)
# ══════════════════════════════════════════════════════════════════════════

print("\n=== 5. Backup / Restore (live) ===")

backup_dir = f"{REPO}/backup"
os.makedirs(backup_dir, exist_ok=True)
ts = datetime.now().strftime("%Y%m%d-%H%M%S")
backup_file = f"{backup_dir}/kunkor-n8n-{ts}.sql.gz"

r = subprocess.run(
    ["docker", "compose", "-f", COMPOSE, "exec", "-T", "n8n-db",
     "pg_dump", "-U", "kunkor_n8n", "-d", "kunkor_n8n"],
    capture_output=True, text=True, timeout=120, cwd=REPO)
dump_out = r.stdout
if r.returncode == 0 and dump_out.count("(") > 0:
    plain = backup_file[:-3]  # .sql
    with open(plain, "w") as f:
        f.write(dump_out)
    with open(plain, "rb") as fin, gzip.open(backup_file, "wb") as fout:
        shutil.copyfileobj(fin, fout)
    os.remove(plain)
    size = os.path.getsize(backup_file)
    record("5a_backup_pg_dump", "VERIFIED", f"pg_dump → {backup_file} ({size} bytes gzipped)")
else:
    backup_file = None
    record("5a_backup_pg_dump", "REFUTED", f"pg_dump failed rc={r.returncode}: {r.stderr[:150] or dump_out[:150]}")

if backup_file and os.path.exists(backup_file):
    sh(["docker", "compose", "-f", COMPOSE, "exec", "-T", "n8n-db",
        "psql", "-U", "kunkor_n8n", "-d", "postgres", "-X", "-c",
        "DROP DATABASE IF EXISTS kunkor_n8n_restore_check"], timeout=60)
    rc, out = sh(["docker", "compose", "-f", COMPOSE, "exec", "-T", "n8n-db",
                  "psql", "-U", "kunkor_n8n", "-d", "postgres", "-X", "-c",
                  "CREATE DATABASE kunkor_n8n_restore_check"], timeout=60)
    if rc != 0:
        record("5b_restore_integrity", "REFUTED", f"scratch db creation failed: {out[:100]}")
    else:
        with gzip.open(backup_file, "rt") as f:
            dump_text = f.read()
        p = subprocess.Popen(
            ["docker", "compose", "-f", COMPOSE, "exec", "-T", "n8n-db",
             "psql", "-U", "kunkor_n8n", "-d", "kunkor_n8n_restore_check", "-X", "-q"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, cwd=REPO)
        pout, _ = p.communicate(input=dump_text, timeout=120)
        rc_check, out_check = sh(["docker", "compose", "-f", COMPOSE, "exec", "-T", "n8n-db",
                                  "psql", "-U", "kunkor_n8n", "-d", "kunkor_n8n_restore_check",
                                  "-X", "-t", "-c", "SELECT count(*) FROM workflow_entity"],
                                 timeout=60)
        try:
            rows = int(out_check.strip().splitlines()[-1])
        except Exception:
            rows = -1
        if rc_check == 0 and rows >= 4:
            record("5b_restore_integrity", "VERIFIED",
                   f"restored into scratch db; workflow_entity rows = {rows} (≥4 imported workflows; table name per n8n 1.80 schema)")
        else:
            record("5b_restore_integrity", "REFUTED",
                   f"row check failed: rc={rc_check} out={out_check[:100]} psql_out={pout[:200]}")
        sh(["docker", "compose", "-f", COMPOSE, "exec", "-T", "n8n-db",
            "psql", "-U", "kunkor_n8n", "-d", "postgres", "-X", "-c",
            "DROP DATABASE IF EXISTS kunkor_n8n_restore_check"], timeout=60)
else:
    record("5b_restore_integrity", "UNTESTED", "no backup file available")


# ══════════════════════════════════════════════════════════════════════════
# Test 6 — Restart persistence (live)
# ══════════════════════════════════════════════════════════════════════════

print("\n=== 6. Restart Persistence (live) ===")

rc, out = sh(["docker", "exec", "kunkor-n8n-1", "n8n", "list:workflow"], timeout=60)
wf_before = [l.split("|", 1)[0].strip() for l in out.splitlines() if "|" in l]

rc, out = sh(["docker", "compose", "-f", COMPOSE, "restart", "n8n"], timeout=180)
time.sleep(12)

rc2, out2 = sh(["docker", "exec", "kunkor-n8n-1", "n8n", "list:workflow"], timeout=60)
wf_after = [l.split("|", 1)[0].strip() for l in out2.splitlines() if "|" in l]
code, _ = http_get(f"{N8N_URL}/healthz", timeout=15)

if rc == 0 and code == 200 and len(wf_before) >= 4 and set(wf_before) <= set(wf_after):
    record("6a_restart_persistence", "VERIFIED",
           f"n8n restarted; all {len(wf_before)} workflows persisted: {sorted(set(wf_before))}")
elif len(wf_before) < 4:
    record("6a_restart_persistence", "REFUTED",
           f"pre-restart workflow list had only {len(wf_before)} entries (expected ≥4) — test not meaningful; restart rc={rc} healthz={code}")
else:
    record("6a_restart_persistence", "REFUTED",
           f"restart rc={rc} healthz={code} before={wf_before} after={wf_after}")


# ══════════════════════════════════════════════════════════════════════════
# Test 7 — Git security (static)
# ══════════════════════════════════════════════════════════════════════════

print("\n=== 7. Git Security (static) ===")

gitignore = open(f"{REPO}/.gitignore").read()
record("7a_env_n8n_gitignored", "VERIFIED" if ".env.n8n" in gitignore else "REFUTED",
       ".env.n8n is in .gitignore" if ".env.n8n" in gitignore else "MISSING from .gitignore")

secret_patterns = ["sk-", "sk_live", "bearer ", '"api_key": "', "password=prod", "akia"]
secrets_found = []
wf_dir = f"{REPO}/automation/n8n/workflows"
for wf in os.listdir(wf_dir):
    if wf.endswith(".json"):
        content = open(os.path.join(wf_dir, wf)).read().lower()
        for pat in secret_patterns:
            if pat in content:
                secrets_found.append(f"{wf}:{pat}")
record("7b_no_secrets_in_workflows", "VERIFIED" if not secrets_found else "REFUTED",
       "clean" if not secrets_found else f"FOUND: {secrets_found}")

rc, out = sh(["gitleaks", "detect", "--no-banner", "--no-color", "--redact=100",
              "--log-level=error", "-v", "--", "infra/n8n/", "automation/n8n/", "scripts/n8n/"],
             timeout=120)
clean = (rc == 0) and ("no leaks found" in out or "leak" not in out.lower())
record("7c_gitleaks_scan", "VERIFIED" if clean else "REFUTED",
       (out.splitlines()[-1] if out else f"rc={rc}")[:200])


# ══════════════════════════════════════════════════════════════════════════
# Summary
# ══════════════════════════════════════════════════════════════════════════

print("\n" + "=" * 64)
print(f"RESULTS: {passed} VERIFIED | {refuted} REFUTED | {untested} UNTESTED "
      f"(total {passed + refuted + untested})")
print("=" * 64)
for r in results:
    print(r)

sys.exit(1 if refuted > 0 else 0)
