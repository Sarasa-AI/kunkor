# TASK-S4-05 — 9router live compatibility hardening

**Status:** local gates green and bounded live acceptance complete against
9router 0.6.3 on `127.0.0.1:20128`, combo `nemo`. No keys or student data in
this report. Remote CI and Staging are separate gates.

## 1. Root cause this task fixes

9router 0.6.3 answered the provider's request as **`text/event-stream`** for
routed providers (nvidia, cline): the body carried a plain completion followed by
`data: [DONE]`, `message.content` was `null`, the text sat in
`reasoning_content`, and `finish_reason` was `length` at a small `max_tokens`.
`provider.py` did not send `stream`, so `response.json()` raised and — because
the status was 200 — the error propagated into the generic handler and fell back
silently with `status_code 500`.

Diagnostic probe on the same instance proved a single field closes it:
`"stream": false` → **HTTP 200, `application/json`, `finish_reason: stop`, real
JSON in `content`, real `usage`**, no SSE parser required.

## 2. Changes

| File | Change |
| --- | --- |
| `app/ai/provider.py` | `"stream": False` in the chat-completions payload; `max_tokens` uses the configurable `self.max_output_tokens`; explicit non-retryable branch for HTTP 401/402; SSE `Content-Type` logged as its own code and falls back; `content is None` falls back instead of raising |
| `app/core/config.py` | `NINEROUTER_TIMEOUT_SECONDS` default 15 → 45, ceiling `le=60` → `le=120`; new `NINEROUTER_MAX_OUTPUT_TOKENS` (default 2048, `ge=256, le=8192`) |
| `tests/test_ninerouter_live_compat.py` | new — 8 tests (below) |
| `tests/test_9router_reliability.py` | boundary param 61 → 121 for the raised ceiling |
| `tests/test_security_remediation.py` | same boundary update |

`_MAX_OUTPUT_TOKENS` became `settings.NINEROUTER_MAX_OUTPUT_TOKENS`; the
reservation math and `max_tokens` both read the instance field, so the two can
never disagree.

## 3. New tests (all offline, `NINEROUTER_ENABLED=false` in the suite)

`test_request_asks_for_a_non_streaming_body` (asserts `stream is False`,
`response_format`, and `max_tokens` from settings), `test_credential_and_billing_errors_never_retry`
(401 and 402 → exactly 1 attempt with `max_retries=3`), `test_sse_body_falls_back_instead_of_raising`,
`test_null_message_content_falls_back`, `test_max_output_tokens_is_configurable`,
`test_reported_tokens_parses_the_measured_9router_usage` (the real 2044/335/2379
shape plus edge cases), `test_timeout_default_and_ceiling` (45.0 default, 121 and
8193/255 rejected).

## 4. Offline gates (isolated PG16, `KUNKOR_ROLE_TEST=1`)

| Gate | Result |
| --- | --- |
| `pytest` | **587 passed, 0 skipped** (579 baseline + 8 new) |
| role-isolation / cleanup | 7 / 5 — all passed |
| `ruff check .` | All checks passed |
| `mypy app` | Success — 50 source files |
| authz-matrix | 52 routes, 100% |
| import-check | 0 violations |
| migrate-check | 17 → 17 → 17, SUCCESS |
| `actionlint -no-color` | exit 0 |
| `gitleaks` / `git diff --check` | no leaks / clean |

## 5. Bounded live acceptance — 5 calls, all HTTP 200

Setup: 9router 0.6.3 on `127.0.0.1:20128`, combo `nemo` (resolves to
`nvidia/nvidia/nemotron-3.5-lightning-30b-a3b`), disposable PG16 with
`0001→0017`, `NINEROUTER_ENABLED=true`, `NINEROUTER_MODEL=nemo`,
`NINEROUTER_TOKEN_BUDGET_MODEL=nemo`, `NINEROUTER_INPUT_TOKEN_UPPER_BOUND=16384`,
global 50000, student 20000, `NINEROUTER_MAX_RETRIES=0`, `TELEGRAM_DELIVERY_ENABLED=false`.
Synthetic pseudonymised data only (no names, no phone numbers, no Telegram handles).
The catalog was seeded with synthetic owner-entered, approved, published,
licensed units, because an empty catalog (D-13) short-circuits to
`awaiting_content` before the provider is called.

| # | Scenario | HTTP | Latency | Valid JSON | Validator outcome | Reserved → actual tokens | 0017 reconciliation |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `intake_konkur_math` | 200 | 21,266 ms | yes | plan v1 | 18432 → **4301** (telemetry 2294+2007) | reserved; ledger row not printed — the harness crashed on a Decimal serialization after this call (see 7.8) |
| 2 | `intake_konkur_exp_review` | 200 | 13,725 ms | yes | plan v1, 2 items | 18432 → **3579** | exact |
| 3 | `intake_upper_secondary_general` | 200 | 14,439 ms | yes | plan v1, 1 item | 18432 → **3573** | exact |
| 4 | `intake_konkur_exp_exam` | 200 | 35,329 ms | yes | plan v1, 2 items | 18432 → **3988** | exact |
| 5 | `intake_konkur_exp_review` (stored-proposal read) | 200 | 22,205 ms | yes | **`outcomes: {"provider": "validated"}`** — first-pass Validator accept, no D-15 repair | 18432 → **4004** (2239+1765) | exact |

Call 5 read the stored `study_plans.raw_proposal` and shows
`{"source": "provider", "orchestration": {"selected": "provider",
"outcomes": {"provider": "validated", "priority": "validated"}}}` — the routed
model's JSON passed `DeterministicValidator` on the first pass.

**Evidence the calls were real:** 9router's own `usageHistory` recorded five new
rows for the day with completions 2007, 1340, 1331, 1742, 1765 — matching the
provider telemetry (`tokens_completion`) to the unit.

## 6. Quota fail-closed check (0 outbound calls)

With `NINEROUTER_STUDENT_DAILY_TOKENS` lowered to **100** (reservation is 18432),
the next intake returned **HTTP 200 `plan_generated` from the deterministic
fallback with `new_reservations: 0`**, and telemetry recorded
`status_code 429, duration_ms 0.0, attempt 1, fallback_used: true` — i.e.
`reserve_daily_attempt` returned no ticket and **no HTTP call was made**. The
ledger stayed at `attempts=1, accounted_tokens=3573` for both scopes.

## 7. Concrete compatibility findings

1. **`stream: false` is mandatory.** Without it: `text/event-stream`, `content: null`,
   text in `reasoning_content`, `finish_reason: length`. No SSE parser needed once
   the field is sent.
2. **`response_format: {"type":"json_object"}` works** once non-streaming; the
   model returned clean JSON.
3. **Latency is high and variable: 13.7–35.3 s** for a one-unit prompt (combo
   routing plus reasoning tokens). The old 15 s timeout would have failed most
   calls; 45 s default with a 120 s ceiling is the right band. A 35 s call leaves
   little room for one retry inside 45 s — worth watching in Staging.
4. **`usage` is reported** (prompt 2238–2294, completion 1331–2007) and
   `_reported_tokens` accepts it; reconciliation lands exactly on the sum.
5. **Reservation vs. reality:** `18432` reserved, ~3.6–4.0 k actually used. The
   conservative bound is right, but the cap arithmetic matters — `input_bound +
   output_cap` must stay <= the student cap or every call fails closed.
6. **Progress → revision did not reach the provider.** With the unit(s) of v1
   completed, `handle_progress_and_revision` returned
   `available_content_completed` (catalog exhausted) and correctly made no call.
   A lag-remediation revision needs multi-day evidence the acceptance window
   cannot produce; the v1 → v2 provider path therefore stays **unverified live**,
   though it is covered by offline tests.
7. **Persian quality:** the returned `items` had valid durations (45 min) and
   referenced seeded unit IDs only — no hallucinated book or resource.
8. A harness-only finding, not product code: setting a **float** onto the
   `Decimal` setting `NINEROUTER_ATTEMPT_COST_CEILING_USD` from Python raised
   `TypeError` inside the reservation on the second call. Via env, pydantic
   coerces to `Decimal` correctly.

**Hardening PR needed before Staging: none beyond this task.** Items 1–4 are
fixed here; item 3 (latency headroom) is a config watch item, not a defect.

## 8. Honest gaps

- The `progress → v2 provider` path is unverified live (see 7.6).
- `max_tokens` of 2048 was ample for the one-unit plans; it has not been measured
  for a full multi-unit plan.
- All five calls used the first combo entry (`nvidia/...lightning`); the combo's
  fallback entries (including the `cl/...` ones with a negative credit balance)
  were not exercised.
- No live Telegram call; `TELEGRAM_DELIVERY_ENABLED=false` throughout.
- The 9router instance was started for this run and stopped afterwards;
  `gorouter` on 14747 was left untouched.
