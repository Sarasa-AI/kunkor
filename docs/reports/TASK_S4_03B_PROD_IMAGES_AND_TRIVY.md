# TASK-S4-03b — Production Non-Root Images, Offline Smoke and Trivy Gate

**Status:** locally verified on a running Docker daemon; remote CI and deployment
are separate, unapproved gates.

## 1. Pre-check facts (verified before writing any code)

| Fact | Value |
| --- | --- |
| API health route | `GET /healthz` → `{"status":"ok"}` (`services/api/app/main.py:55`), no database or provider dependency |
| Web health route | `GET /api/healthz` (`apps/web/src/app/api/healthz/route.ts`), proxies to `${INTERNAL_API_URL}/healthz` with a 3 s timeout, returns 502 `Backend unavailable` on failure |
| `apps/web/public` | **absent** — not in git, not on disk. A `COPY public/` would fail the build. |
| CI Python | `3.11` |
| CI Node | `20` |
| Docker daemon (local) | **running** during this verification (server 29.4.1, `desktop-linux`) |

## 2. What changed

| File | Change |
| --- | --- |
| `services/api/Dockerfile` | multi-stage; `requirements.txt` only; non-root UID 1001; stdlib `HEALTHCHECK` on `/healthz`; pip/setuptools/wheel removed from runtime |
| `apps/web/Dockerfile` | multi-stage standalone build; `node server.js`; `NODE_ENV=production`; non-root UID 1001; `HEALTHCHECK` on `/api/healthz`; npm removed from runtime; `apk upgrade` |
| `docker-compose.prod.yml` | new production definition; dev compose untouched |
| `.github/workflows/ci.yml` | new `container-smoke` job: build, non-root assert, dev-dep assert, offline smoke, pinned Trivy gate |
| `docs/PHASE_6_SECURITY_REGISTER.md` | item added |

### Base images — pinned by digest

| Image | Digest |
| --- | --- |
| `python:3.11-slim` | `sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34` |
| `node:20-alpine` | `sha256:fb4cd12c85ee03686f6af5362a0b0d56d50c58a04632e6c0fb8363f609372293` |

A digest pin means a rebuilt tag cannot silently change the runtime; the tag is
kept only for readability.

### Why `node server.js` and not `npm run start`

`apps/web/next.config.mjs` sets `output: "standalone"`. The standalone output is a
self-contained `server.js` plus a traced `node_modules` subset. `npm run dev` (the
previous `CMD`) serves a development build; `npm run start` expects a normal
`.next` build and the full `node_modules`. Neither serves the standalone artifact.

`apps/web/public` does not exist, so the builder creates an empty `public/`
directory (`RUN mkdir -p public`). Without it, `COPY /app/public` fails the build
with a missing-source error.

## 3. Image builds and runtime assertions (executed)

Both images were built and run for real on a running daemon.

| Check | API image | Web image |
| --- | --- | --- |
| `docker build` | success | success |
| runtime UID | `1001` (`kunkor`) | `1001` (`nextjs`) |
| dev dependencies (`pytest`/`ruff`/`mypy`) | absent | n/a |
| production deps import | `fastapi, uvicorn, psycopg, httpx, pydantic` all import | n/a |
| `curl` present in runtime | absent (stdlib probe) | n/a |
| `server.js` + `.next/static` + `public/` | n/a | all present |
| `npm` present in runtime | n/a | absent |
| `HEALTHCHECK` → healthy | yes | yes |
| published-port route | `{"status":"ok"}` | `{"status":"ok"}` |

### Offline smoke, both containers together

`smoke-api` and `smoke-web` were started on a dedicated `smoke-net` with
`--network-alias api`, no 9router, no Telegram, no database:

```
smoke-api healthy
smoke-web healthy
API: {"status":"ok"}
WEB: {"status":"ok"}
```

`api` resolves to `192.168.32.2` inside `smoke-web`, confirming the proxy reaches
the API over the network rather than loopback.

### Defect found and fixed while verifying (not by review)

1. **The web container could not have reached the API.** The smoke step set
   `INTERNAL_API_URL=http://127.0.0.1:18000` on the *web* container, where
   `127.0.0.1` is the web container itself. Fixed to `http://api:8000`.
2. **Container ordering was wrong.** The network was created and joined only
   *after* both containers had started, so `api` was not resolvable for the first
   health probes. Both containers now join `smoke-net` at startup with
   `--network-alias api`, and the network is created first.

Both were real, would have failed CI, and neither was visible without executing
the smoke test.

## 4. Trivy gate

| Item | Value |
| --- | --- |
| Version | `0.77.0` |
| Asset | `trivy_0.77.0_Linux-64bit.tar.gz` |
| SHA-256 | `c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6` |

The digest was re-verified locally against the real download. CI downloads the
same asset and runs `sha256sum -c` before executing the binary. No `@latest`, and
no `aquasecurity/trivy-action` — the CLI is pinned directly, consistent with the
gitleaks/actionlint approach already merged.

**Severity policy:** `--severity HIGH,CRITICAL --ignore-unfixed --exit-code 1`.
**There is no `.trivyignore` file.**

### Why `--ignore-unfixed` is part of an honest gate

Measured, not assumed. The API image carried **49 HIGH findings with no fixed
version published upstream** (Debian base packages: `util-linux`, `curl`, `sqlite`,
`ncurses`, `systemd`, `acl`, `dpkg`). Failing on those makes the job permanently
red for something no image author can patch, which trains everyone to ignore the
gate. The gate therefore fails on **fixable** HIGH/CRITICAL only, while every
unfixable finding is still printed, archived as JSON, and summarised in the log
with an explicit `(accepted, recorded)` count so the exposure stays measurable.

### Findings driven to zero at the cause, not allowlisted

| Finding | Cause | Fix |
| --- | --- | --- |
| Python tooling advisories (5) | fresh venv ships `setuptools`/`wheel`/`jaraco.context` | upgraded, then pip/setuptools/wheel removed from runtime |
| `setuptools 70.3.0` `CVE-2025-47273` | **false positive**: `pip/_vendor/bom.cdx.json` is a static manifest of what pip was *built against*; installed setuptools was 84.2.1 | removing pip deleted the manifest and the finding |
| 37 node-package findings incl. `tar` CRITICAL, `cross-spawn` CRITICAL | npm's own vendored `node_modules` (16 MB), not the app | npm removed from runtime: **37 → 0** |
| 14 Alpine findings (`busybox`, `libcrypto3`, `musl`, `zlib`) | point-in-time packages in the pinned digest | `apk upgrade --no-cache` |

Final measured state:

| Image | Fixable HIGH/CRITICAL | Gate result |
| --- | --- | --- |
| `kunkor-api` | **0** (49 unfixable recorded, 0 CRITICAL) | exit 0 |
| `kunkor-web` | **0** | exit 0 |

### Artifact upload (fixed after the first CI run)

The first CI run on this branch uploaded only `trivy-image-reports` containing
`trivy-kunkor-api.txt` and `trivy-kunkor-web.txt`. The upload glob was
`trivy-*.txt`, so the `trivy-*-all.json` reports written by the scan step were
**not** archived — and because `--ignore-unfixed` filters the `.txt` tables, the
49 unfixable findings existed only in the step log.

The upload step now lists both formats explicitly:

```
path: |
  ${{ runner.temp }}/trivy-*.txt
  ${{ runner.temp }}/trivy-*-all.json
```

Verified by the follow-up CI run on this branch: the downloaded artifact contains
four files — `trivy-kunkor-api.txt`, `trivy-kunkor-web.txt`,
`trivy-kunkor-api-all.json` and `trivy-kunkor-web-all.json` — and the API JSON
records all 49 unfixable HIGH findings.

### Lint, secret scan, byte-exactness

| Check | Result |
| --- | --- |
| `actionlint -no-color` | exit 0, zero findings |
| `gitleaks git --config .gitleaks.toml --redact` | `no leaks found` |
| `git diff --check` | clean, no redaction artifacts |

`actionlint` caught a real defect while authoring: the `wait_healthy` helper
accepted a `url` argument it never used (`SC2034`). Rather than silencing it, the
URL is now curled so the check proves both the container-internal HEALTHCHECK and
the published port.

## 5. Explicit UNTESTED items

These are gaps, not passes:

- **The committed `npm ci` line never completed locally.** The Docker Desktop VM
  dropped registry connections repeatedly (`ECONNRESET` at ~370 s on three
  attempts; `UND_ERR_SOCKET` during `next build`). The web image was therefore
  built with dependencies staged from the host — a `COPY node_modules`
  substitution in a *test* Dockerfile only. The committed Dockerfile retains
  `npm ci`; every other instruction (stage order, `USER`, npm removal, health
  probe) was executed. The `npm ci` line gets its first real run in CI.
- **Trivy version skew.** Local scans used the installed `trivy` 0.76.2; CI uses
  the pinned 0.77.0. A different database snapshot can change findings, so the CI
  numbers are authoritative.
- **`docker-compose.prod.yml` was not started end to end.** It is verified as a
  definition (required-variable guards, no published DB port, `read_only`,
  `NINEROUTER_ENABLED=false`) and the smoke test drives `docker run` directly.
- **Nothing ran on a Linux runner.** Local builds are arm64/glibc; CI is
  amd64. The arm64 `@next/swc` binary was needed locally; CI resolves its own.
- Deployment, registry push, pod security context and runtime secrets injection
  are out of scope and unverified.

## 6. Scope boundaries

No application code, dependency, test, or migration change. The `537`-test suite is
untouched and must stay green. No live 9router or Telegram call; both remain
disabled in every new definition. The development `docker-compose.yml` is
unmodified.
