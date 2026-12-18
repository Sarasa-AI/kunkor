# Human Action Required

The owner approved local Stage 0 verification on 2026-11-19 and explicitly deferred the following release checks. Statuses below reflect the latest evidence; items marked FAILED, PARTIAL, or UNTESTED remain open. Astra evaluates local stages on verified code, security, schema, and test failures. These deferrals alone do not block a local stage.

- **R01 remote GitHub Actions** — **RESOLVED**. The former failure was `tests/test_backup_restore.py` raising `RuntimeError: Neither compatible host pg_dump nor docker pg_dump succeeded`, because the workflow provisioned no PostgreSQL 16 client. `ci.yml` now installs `postgresql-client-16`, asserts major version 16 before pytest, and exports `/usr/lib/postgresql/16/bin`. Verified green on `main`: run `48991054888` at `2f88dee` and run `48994075587` at `09720fb`, all jobs passing. Remaining owner action: none for R01.
- **Gitleaks Git history scan** — PARTIAL. Local `gitleaks git --all` scanned 33 commits with no detections; this is not the owner-selected release-candidate scan. Run it again with redacted output on the release candidate and reachable history.
- **Trivy dependency and image scan** — UNTESTED. Run against the release candidate and built images, then triage findings.
- **Node 20 CI parity** — VERIFIED for the web job at `0ecbeeb` (run `46706112730`); local web checks used Node 24.15.0.

## Live integrations and decisions

These affect activation of the corresponding live capability. Local verification uses signed synthetic identities, mock provider/transport responses, and disposable databases.

- Configure Telegram bot token and webhook secret through the deployment secret store before live verification. Validate the intended bot and webhook without real student data in staging.
- Configure the application model provider credential, approved model and price ceiling, daily budgets, and permitted runtime endpoint before enabling model calls. The supervisor credential is separate. Store no credential values here.
- Confirm curriculum and track metadata where required by the content record. The owner must approve source provenance and active usage rights per item before trusted use. An empty catalog is valid under D-13.
- Record production hosting and deployment decisions, and authorize any pilot separately.
- **Hosting (D-05) deferred (D-18, 2026-12-18):** VPS provisioning is deferred until budget is ready; the local staging stack (`docker-compose.local.yml`, `docs/LOCAL_STAGING.md`) comes first and D-05 stays `open`. Live 9router and Telegram remain OFF (`NINEROUTER_ENABLED=false`, `TELEGRAM_DELIVERY_ENABLED=false`) until a specific owner gate; live activation of the D-18 automation surface (n8n + `kunkor-operations-mcp`) also requires a separate owner gate and a scoped operations credential.
