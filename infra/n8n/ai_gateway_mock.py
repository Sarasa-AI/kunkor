"""Kunkor AI Gateway Mock — OpenAI-compatible /v1/models & /v1/chat/completions.

Usage
-----
  python ai_gateway_mock.py
  # or via docker build + run in docker-compose.n8n.yml

Environment
-----------
  MOCK_GATEWAY_PORT  Port to listen on  (default 8080)
  MOCK_429_AFTER     Return 429 for calls N+1, N+2, ... (0 = never)
  MOCK_429_UNTIL     Stop returning 429 after call number M (0/absent = permanent)
                     Together with MOCK_429_AFTER this creates a *transient*
                     throttle window so Retry-with-backoff can be tested:
                     e.g. AFTER=2 UNTIL=4 → calls 1,2 ok; 3,4 → 429; 5+ ok.
  MOCK_TIMEOUT_MS    Simulate a slow request (0 = never)

Security
--------
  This mock must NEVER be exposed outside 127.0.0.1.
  It does not authenticate requests.
"""

import json
import os
import time
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs


# ── Configuration from environment ───────────────────────────────────────────

PORT = int(os.environ.get("MOCK_GATEWAY_PORT", "8080"))
THROTTLE_AFTER = int(os.environ.get("MOCK_429_AFTER", "10"))
THROTTLE_UNTIL = int(os.environ.get("MOCK_429_UNTIL", "0"))  # 0 = permanent throttle
SLOW_MS = int(os.environ.get("MOCK_TIMEOUT_MS", "0"))

# Per-model call counters (module-level for simplicity)
_call_counters: dict[str, int] = {}


# ── Sample models (matches n8n OpenAI node expectations) ─────────────────────

_AVAILABLE_MODELS = [
    {"id": "mock-fast", "object": "model", "owned_by": "kunkor"},
    {"id": "mock-reasoning", "object": "model", "owned_by": "kunkor"},
    {"id": "mock-structured", "object": "model", "owned_by": "kunkor"},
]


# ── Response templates ───────────────────────────────────────────────────────

_SUCCESS_TEMPLATE = {
    "id": "mock-cmp-0001",
    "object": "chat.completion",
    "created": 1701000000,
    "model": "mock-fast",
    "choices": [
        {
            "index": 0,
            "message": {
                "role": "assistant",
                "content": "{\"summary_fa\": \"متن نمونه ساختگی\", \"next_question_fa\": \"سوال نمونه ساختگی\"}",
            },
            "finish_reason": "stop",
        }
    ],
}

_ERROR_429 = {"error": {"type": "rate_limit", "message": "Rate limit exceeded"}}
_ERROR_TIMEOUT = {"error": {"type": "timeout", "message": "Upstream timeout"}}


# ── Request handler ──────────────────────────────────────────────────────────

class _Handler(BaseHTTPRequestHandler):
    """Stateless mock of an OpenAI-compatible gateway endpoint."""

    # Silence per-request logs (not needed for audit)
    def log_message(self, format, *args):
        pass

    # ── Routing ────────────────────────────────────────────────────────────

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/v1/models":
            return self._respond(200, {"data": _AVAILABLE_MODELS})
        if path == "/healthz":
            return self._respond(200, {"status": "ok", "service": "kunkor-ai-gateway-mock"})
        self._respond(404, {"error": {"type": "not_found", "message": "Unknown route"}})

    def do_POST(self):
        if urlparse(self.path).path == "/v1/chat/completions":
            return self._handle_completion()
        self._respond(404, {"error": {"type": "not_found", "message": "Unknown route"}})

    # ── Helpers ────────────────────────────────────────────────────────────

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        return json.loads(self.rfile.read(length))

    def _respond(self, status: int, body: dict):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _handle_completion(self):
        body = self._read_body()
        model = body.get("model", "mock-fast")
        count_before = _call_counters.get(model, 0)
        self._record(model)
        count_after = count_before + 1

        if SLOW_MS > 0:
            time.sleep(SLOW_MS / 1000)
            return self._respond(504, _ERROR_TIMEOUT)

        # Transient throttle window: 429 while (count > AFTER) AND (UNTIL == 0 OR count <= UNTIL)
        in_throttle = count_after > THROTTLE_AFTER and THROTTLE_AFTER > 0
        if in_throttle and (THROTTLE_UNTIL == 0 or count_after <= THROTTLE_UNTIL):
            return self._respond(429, _ERROR_429)

        response = _SUCCESS_TEMPLATE.copy()
        response["model"] = model
        # Inject structured JSON content into a nested dict (safe copy)
        response["choices"] = [
            {
                "index": 0,
                "message": {"role": "assistant", "content": _SUCCESS_TEMPLATE["choices"][0]["message"]["content"]},
                "finish_reason": "stop",
            }
        ]
        self._respond(200, response)

    def _record(self, model: str):
        _call_counters[model] = _call_counters.get(model, 0) + 1


# ── Entry point ──────────────────────────────────────────────────────────────

def main():
    server = HTTPServer(("0.0.0.0", PORT), _Handler)
    print(f"[mock-gateway] Listening on 0.0.0.0:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()


if __name__ == "__main__":
    main()
