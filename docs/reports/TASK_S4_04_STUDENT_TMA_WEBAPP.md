# TASK-S4-04 — Minimal Student Telegram Mini App (`/student`)

**Status:** local verification complete; remote CI, merge and any Telegram
deployment are separate, unapproved gates.

## 1. Decision recorded: Option A only

The Student WebApp is a **Telegram Mini App page** served by `apps/web` at
`/student`. It authenticates with `Authorization: TMA <initData>`, the same
mechanism the API already enforces on every student route.

**Deferred / out of scope (Option B):**

- A standalone browser session or login (cookie/password) — would add a new auth
  surface and require reviewing the 52-route authz matrix. Not implemented.
- **Self-service erasure** — remains the operator CLI
  `services/api/scripts/student_retention.py`. No HTTP endpoint exists and none
  was added.

Opening `/student` in a normal browser shows a Persian notice and no login form:
a browser cannot produce a valid TMA signature, and there is no dev bypass or
hardcoded credential in the UI.

## 2. What was added (apps/web only)

| File | Purpose |
| --- | --- |
| `src/app/api/student/[...path]/route.ts` | thin student proxy — allowlist, TMA check, no-store |
| `src/app/student/page.tsx` | Persian RTL Mini App: profile, active plan, daily check-in, history, intake |
| `src/app/student/student.module.css` | RTL styles |
| `src/app/student/telegram.ts` | `readInitData()` / `studentApi()` helpers, client-side only |
| `tests/student-proxy.test.cjs` | 11 node:test cases for the proxy |
| `package.json` | one new script: `test:student` (no dependency change) |
| `.github/workflows/ci.yml` | one new step running `npm run test:student` |

**No new runtime npm dependency.** `package.json` dependency blocks are
unchanged, so `npm audit` and the Trivy web image scan stay at their previous
result (0 fixable HIGH/CRITICAL, 0 findings).

## 3. Student proxy — the security surface

Allowed routes are an explicit regex allowlist, matched on the path AFTER the
`/api/student/` prefix:

| Method | Path | Backend call |
| --- | --- | --- |
| GET | `identity/me` | `GET /api/v1/identity/me` |
| PATCH | `identity/me` | `PATCH /api/v1/identity/me` |
| GET | `identity/context` | `GET /api/v1/identity/context` |
| GET | `consultation/me` | `GET /api/v1/consultation/me` |
| GET | `consultation/active-plan` | `GET /api/v1/consultation/active-plan` |
| GET | `consultation/history` | `GET /api/v1/consultation/history` |
| POST | `consultation/intake` | `POST /api/v1/consultation/intake` |
| POST | `consultation/progress` | `POST /api/v1/consultation/progress` |

Everything else is a 404 **before** any fetch: `/admin`, `/content`,
`/operations`, `/telegram/webhook`, path traversal, and any extra path segment.

Other enforced behaviours, each covered by a test:

- `Authorization: TMA …` is required; missing, non-`TMA` scheme, empty, or a
  header lacking `hash=`/`auth_date=` returns **401 before contacting the API**.
  Signature verification deliberately stays in the API — one source of truth.
- `X-Admin-Api-Key` is never forwarded; `cookie` is never forwarded.
- Same-origin check on POST/PATCH; a missing or foreign `origin` returns 403.
- 64 KB body cap (413), JSON body required (400).
- `Idempotency-Key` forwarded on POST only, max 128 chars.
- 10 s `AbortSignal.timeout` on the upstream call; `cache: "no-store"` and
  `redirect: "error"`.
- Upstream 5xx and transport errors become a fixed Persian 502 — no diagnostics.
- Upstream 4xx reflects a `detail` **only** when it is a plain string that does
  not contain `hash=`/`auth_date=`/`TMA`; otherwise a fixed message. Validation
  arrays are never echoed.
- `Cache-Control: no-store` on every response.

## 4. Local verification

Node 24.15.0 / npm 11.12.1, `npm ci` from the committed lockfile.

| Gate | Result |
| --- | --- |
| `npm run test:student` | **11 tests, 11 pass, 0 fail, 0 skipped** |
| `npm run test:healthz` | 12 pass |
| `npm run test:content` | 8 pass |
| `npm run test:contexts` | 2 pass |
| `npm run lint` | `✔ No ESLint warnings or errors` |
| `npm run typecheck` | clean (exit 0) |
| `npm run build` | success; routes listed below |
| `actionlint -no-color` | exit 0 |
| `gitleaks` | `no leaks found` |
| `git diff --check` | clean |
| runtime npm dependencies added | **0** |
| `services/api` files changed | **0** |

Build route table:

```
┌ ○ /                                   1.12 kB   107 kB
├ ○ /_not-found                         993 B     104 kB
├ ○ /admin/content                      5.54 kB   112 kB
├ ƒ /api/admin/content/[...path]        131 B     103 kB
├ ƒ /api/healthz                        131 B     103 kB
├ ƒ /api/student/[...path]              131 B     103 kB
└ ○ /student                            4.66 kB   111 kB
```

`/` and `/admin/content` are unchanged. No phone-number or contact field appears
anywhere in the new UI (grepped for `phone`, `موبایل`, `شماره تماس`, `تلفن` —
no matches). No 9router or Telegram API call is made by the page; the only mutating
calls are the two proxied POSTs, and `NINEROUTER_ENABLED` stays `false`.

## 5. Honest gaps

- **Offline-only verification.** No live Telegram Mini App session was exercised:
  there is no bot token in this environment and live calls stay off. The proxy was
  tested with synthetic TMA headers against a stubbed `fetch`.
- **The `/student` page has no automated UI test.** It is a client component; the
  existing web test setup is `node:test` over route handlers, not a DOM harness.
  `lint`, `typecheck` and `build` cover it statically; interactive behaviour is
  unverified.
- **`@next/swc` platform binary.** `npm ci` here resolved the Darwin binary; CI
  resolves the Linux one for its build.
- The Mini App must be registered with the bot (`MenuButton`/`WebApp` URL) before
  students can open it — that is a Telegram-side configuration step outside this
  slice.
- Erasure remains operator-only (see §1); there is no student-facing delete.

## 6. Scope boundaries

`apps/web` only, plus one CI step that runs the new test script. No
`services/api` change, no migration, no dependency, no `docker-compose` change.
No live 9router or Telegram call.
