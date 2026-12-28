"""Contract tests for n8n workflow definitions.

Validates workflow JSON files under ``<repo>/automation/n8n/workflows`` using
deterministic, offline checks (no network or database access).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

# File lives at: <repo>/services/api/tests/test_n8n_workflow_contract.py
# parents[0]=tests, parents[1]=api, parents[2]=services, parents[3]=<repo>
REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS_DIR = REPO_ROOT / "automation" / "n8n" / "workflows"

# Explicitly quarantined paths with documented justification.
QUARANTINED_PATHS: dict[str, str] = {
    "/api/v1/admin/outbox/retry": (
        "Quarantined per D-18: automation workflows must not call admin routes directly."
    ),
}

# Permitted HTTP target paths across n8n workflows.
ALLOWED_PATHS: frozenset[str] = frozenset(
    {
        "/api/v1/operations/health",
        "/api/v1/operations/outbox/health",
        "/api/v1/operations/audit-events",
        "/healthz",
        "/chat/completions",
    }
)

# Forbidden credential/header literals that must never appear in workflow JSON.
FORBIDDEN_LITERALS: tuple[str, ...] = (
    "ADMIN_API_KEY",
    "X-Admin-Api-Key",
)

# Workflow 00 allowed JSON body keys for HTTP Request nodes.
WF00_ALLOWED_BODY_KEYS: frozenset[str] = frozenset(
    {
        "action",
        "resource_type",
        "resource_id",
        "metadata",
    }
)

# Required headers (case-insensitive) for workflow 00 HTTP Request nodes.
WF00_REQUIRED_HEADERS: frozenset[str] = frozenset(
    {
        "content-type",
    }
)

# Expected path substrings for workflows 01 and 02.
WF01_EXPECTED_PATHS: frozenset[str] = ALLOWED_PATHS
WF02_EXPECTED_PATHS: frozenset[str] = ALLOWED_PATHS

_N8N_EXPR_PREFIX_RE = re.compile(r"^=\s*")
_N8N_TEMPLATE_HOST_RE = re.compile(r"\{\{[^}]+\}\}")


def _workflow_files() -> list[Path]:
    assert WORKFLOWS_DIR.is_dir(), f"Workflows directory not found: {WORKFLOWS_DIR}"
    files = sorted(WORKFLOWS_DIR.glob("*.json"))
    assert files, f"No workflow JSON files found in: {WORKFLOWS_DIR}"
    return files


def _load_workflow(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    assert isinstance(data, dict), f"Workflow JSON must be an object: {path.name}"
    return data


def _workflow_by_prefix(prefix: str) -> tuple[Path, dict[str, Any]]:
    matches = [p for p in _workflow_files() if p.name.startswith(prefix)]
    assert len(matches) == 1, (
        f"Expected exactly 1 workflow starting with '{prefix}', "
        f"found {len(matches)}: {[p.name for p in matches]}"
    )
    path = matches[0]
    return path, _load_workflow(path)


def _http_nodes(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = workflow.get("nodes", [])
    if not isinstance(nodes, list):
        return []
    return [
        node
        for node in nodes
        if isinstance(node, dict) and node.get("type") == "n8n-nodes-base.httpRequest"
    ]


def _normalize_url_path(raw_url: str) -> str:
    """Extract a normalized URL path from a literal or n8n-expression URL."""
    cleaned = _N8N_EXPR_PREFIX_RE.sub("", raw_url.strip())
    # Replace n8n base-URL expressions (e.g. {{ $env.API_BASE_URL }}) with a dummy origin.
    cleaned = _N8N_TEMPLATE_HOST_RE.sub("http://placeholder.local", cleaned)
    parsed = urlparse(cleaned)
    path = parsed.path or cleaned
    if not path.startswith("/"):
        # Handle cases like "placeholder.local/api/..." after substitution.
        if "/" in path:
            path = "/" + path.split("/", 1)[1]
        else:
            path = "/" + path
    # Collapse duplicate slashes introduced by template substitution.
    path = re.sub(r"/{2,}", "/", path)
    return path.rstrip("/") or "/"


def _extract_header_names(node: dict[str, Any]) -> set[str]:
    params = node.get("parameters", {})
    if not isinstance(params, dict):
        return set()
    header_names: set[str] = set()
    header_params = params.get("headerParameters", {})
    if isinstance(header_params, dict):
        items = header_params.get("parameters", [])
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("name"), str):
                    header_names.add(item["name"].strip().lower())
    return header_names


def _extract_body_keys(node: dict[str, Any]) -> set[str]:
    params = node.get("parameters", {})
    if not isinstance(params, dict):
        return set()
    keys: set[str] = set()

    # Structured form / JSON key-value parameters.
    body_params = params.get("bodyParameters", {})
    if isinstance(body_params, dict):
        items = body_params.get("parameters", [])
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("name"), str):
                    keys.add(item["name"].strip())

    # Raw JSON body (with optional leading "=" expression marker).
    json_body = params.get("jsonBody")
    if isinstance(json_body, str) and json_body.strip():
        candidate = _N8N_EXPR_PREFIX_RE.sub("", json_body.strip())
        # Replace standalone n8n expressions with valid JSON null for key extraction.
        sanitized = _N8N_TEMPLATE_HOST_RE.sub("null", candidate)
        try:
            parsed = json.loads(sanitized)
        except json.JSONDecodeError:
            # Fallback: extract top-level quoted keys deterministically.
            keys.update(re.findall(r'"([A-Za-z_][A-Za-z0-9_-]*)"\s*:', candidate))
        else:
            if isinstance(parsed, dict):
                keys.update(str(k) for k in parsed.keys())
    elif isinstance(json_body, dict):
        keys.update(str(k) for k in json_body.keys())

    return keys


def _is_path_allowed(path: str, allowed: frozenset[str]) -> bool:
    return any(path == p or path.endswith(p) for p in allowed)


def test_repo_root_resolves_to_repository() -> None:
    expected_workflows = REPO_ROOT / "automation" / "n8n" / "workflows"
    assert WORKFLOWS_DIR == expected_workflows
    assert REPO_ROOT.name != "services", (
        f"REPO_ROOT resolved to {REPO_ROOT}; expected repository root (parents[3])."
    )
    assert WORKFLOWS_DIR.is_dir(), f"Missing workflows directory: {WORKFLOWS_DIR}"


def test_quarantine_map_contains_d18_reason() -> None:
    quarantined_route = "/api/v1/admin/outbox/retry"
    assert quarantined_route in QUARANTINED_PATHS
    reason = QUARANTINED_PATHS[quarantined_route]
    assert isinstance(reason, str) and reason.strip(), "Quarantine reason must be non-empty"
    assert "D-18" in reason, "Quarantine reason must reference D-18"


def test_no_forbidden_admin_key_literals_in_workflows() -> None:
    for path in _workflow_files():
        raw = path.read_text(encoding="utf-8")
        raw_lower = raw.lower()
        for literal in FORBIDDEN_LITERALS:
            assert literal.lower() not in raw_lower, (
                f"Forbidden literal '{literal}' found in workflow '{path.name}'"
            )


def test_all_http_request_urls_allowed_and_not_quarantined() -> None:
    pinned_wf03_route = "/api/v1/admin/outbox/retry"
    wf03_log_to_outbox_seen = False

    for wf_path in _workflow_files():
        workflow = _load_workflow(wf_path)
        is_wf03 = wf_path.name.startswith("03")
        for node in _http_nodes(workflow):
            node_name = node.get("name")
            raw_url = str(node.get("parameters", {}).get("url", "")).strip()
            assert raw_url, f"Empty URL in node '{node_name}' of '{wf_path.name}'"
            normalized_path = _normalize_url_path(raw_url)
            if is_wf03 and node_name == "LogToOutbox":
                wf03_log_to_outbox_seen = True
                assert normalized_path == pinned_wf03_route, (
                    f"Workflow '{wf_path.name}' node '{node_name}' must remain pinned "
                    f"to '{pinned_wf03_route}', got '{normalized_path}'"
                )
            if normalized_path in QUARANTINED_PATHS:
                reason = QUARANTINED_PATHS[normalized_path]
                assert isinstance(reason, str) and reason.strip() and "D-18" in reason, (
                    f"Workflow '{wf_path.name}' node '{node_name}' targets quarantined "
                    f"path '{normalized_path}' without a valid non-empty D-18 reason: "
                    f"{reason!r}"
                )
            else:
                assert _is_path_allowed(normalized_path, ALLOWED_PATHS), (
                    f"Workflow '{wf_path.name}' node '{node_name}' targets "
                    f"disallowed path '{normalized_path}' (raw: '{raw_url}')"
                )

    assert wf03_log_to_outbox_seen, (
        "Expected workflow 03 to contain an HTTP Request node named 'LogToOutbox'"
    )


def test_workflow_00_body_keys_and_headers() -> None:
    wf_path, workflow = _workflow_by_prefix("00")
    nodes = _http_nodes(workflow)
    assert nodes, f"Workflow '{wf_path.name}' has no HTTP Request nodes"

    for node in nodes:
        node_name = node.get("name", "<unnamed>")
        headers = _extract_header_names(node)

        for forbidden in FORBIDDEN_LITERALS:
            assert forbidden.lower() not in headers, (
                f"Forbidden header '{forbidden}' in '{wf_path.name}' node '{node_name}'"
            )

        body_keys = _extract_body_keys(node)
        if body_keys:
            missing_headers = WF00_REQUIRED_HEADERS - headers
            assert not missing_headers, (
                f"Workflow '{wf_path.name}' node '{node_name}' missing required "
                f"headers: {sorted(missing_headers)}"
            )
            unexpected_keys = body_keys - WF00_ALLOWED_BODY_KEYS
            assert not unexpected_keys, (
                f"Workflow '{wf_path.name}' node '{node_name}' has disallowed body keys: "
                f"{sorted(unexpected_keys)} (allowed: {sorted(WF00_ALLOWED_BODY_KEYS)})"
            )


@pytest.mark.parametrize(
    ("prefix", "expected_paths"),
    [
        ("01", WF01_EXPECTED_PATHS),
        ("02", WF02_EXPECTED_PATHS),
    ],
)
def test_workflows_01_and_02_urls(prefix: str, expected_paths: frozenset[str]) -> None:
    wf_path, workflow = _workflow_by_prefix(prefix)
    nodes = _http_nodes(workflow)
    assert nodes, f"Workflow '{wf_path.name}' has no HTTP Request nodes"

    for node in nodes:
        node_name = node.get("name", "<unnamed>")
        raw_url = str(node.get("parameters", {}).get("url", "")).strip()
        assert raw_url, f"Empty URL in '{wf_path.name}' node '{node_name}'"
        normalized_path = _normalize_url_path(raw_url)
        assert normalized_path not in QUARANTINED_PATHS, (
            f"Workflow '{wf_path.name}' node '{node_name}' calls quarantined path "
            f"'{normalized_path}' ({QUARANTINED_PATHS[normalized_path]})"
        )
        assert _is_path_allowed(normalized_path, expected_paths), (
            f"Workflow '{wf_path.name}' node '{node_name}' URL path '{normalized_path}' "
            f"is not in allowed paths: {sorted(expected_paths)}"
        )
