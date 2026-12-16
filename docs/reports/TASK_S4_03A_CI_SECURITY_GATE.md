# TASK-S4-03a — CI Secret, Dependency and Workflow-Lint Gate

**Status:** local evidence collected; remote CI and merge are separate, unapproved gates.

## 1. What this task changes

`.github/workflows/ci.yml`, job `Secret & Dependency Scan`, replaces a two-pattern
`git grep` with four pinned scanners, and fixes two pre-existing `actionlint`
warnings without loosening any existing gate.

| Step | Tool | Pinned by | Fails the job when |
| --- | --- | --- | --- |
| `Lint workflow definitions (actionlint)` | `actionlint` 1.7.12 | GitHub release tarball + SHA-256 | any lint finding or shellcheck diagnostic |
| `Scan full git history for secrets (gitleaks)` | `gitleaks` 8.30.1 | GitHub release tarball + SHA-256 | any unallowlisted finding (`--exit-code 1`, the default) |
| `Audit Python dependencies (pip-audit)` | `pip-audit` 2.9.0 | exact version pin in `pip install` | any reported advisory, or any unresolvable requirement (`--strict`) |
| `Audit Node dependencies (npm audit)` | npm bundled with Node 20 | lockfile `apps/web/package-lock.json` | a HIGH or CRITICAL advisory (`--audit-level=high`) |

Two decisions worth stating explicitly, because the tooling behaves differently
from what a reader may expect:

- **`pip-audit` has no severity filter.** It fails on every advisory it can map.
  The gate therefore cannot express "HIGH/CRITICAL only" for Python; the
  allowlist is the only mechanism, and each allowlist entry is a reviewed,
  expiring decision.
- **`npm audit --audit-level` filters the exit status, not the report.** Lower
  severities still print. The gate fails on HIGH/CRITICAL only.
- **The gitleaks action is deliberately not used.** `gitleaks/gitleaks-action`
  requires a commercial `GITLEAKS_LICENSE` for organization-owned repositories.
  `Sarasa-AI/kunkor` is organization-owned, so the workflow downloads the pinned
  CLI release and verifies its SHA-256 instead. No license, no `@latest`.
- **`fetch-depth: 0` is mandatory.** With the default shallow checkout, gitleaks
  would scan only the synthetic merge commit and silently miss older commits.

## 2. `actionlint` warnings fixed

Before:

```
.github/workflows/ci.yml:54:9: shellcheck reported issue ... SC2337 ... (x2)
.github/workflows/ci.yml:141:9: shellcheck reported issue ... SC2015 ... A && B || C is not if-then-else
```

- **SC2337 (step "Verify PostgreSQL 16 client tools"):** `pg_dump --version |
  grep -Eq` is a `grep -q` pipeline under `pipefail`, whose exit status is subject
  to a SIGPIPE race. Replaced with captured output and Bash's `=~` test. The
  version assertion itself is unchanged: still `16.`-specific, and still able to
  fail (verified against `17.2` and `1.6` inputs).
- **SC2015 (step "Install Web dependencies"):** `npm ci || npm install` runs the
  fallback even when `npm ci` succeeds but a later command in the same pipeline
  fails, and it hides why the fallback happened. Replaced with an explicit `if
  ! npm ci; then` block that emits a warning annotation. The fallback still
  exists, so the web job keeps its previous tolerance for a stale lockfile.

The project-specific `kunkor_prod_secret` coverage is preserved: the old grep
blocked that literal outside `*.md` and `.github`. `.gitleaks.toml` adds one rule
for the same literal with the same path exclusions, expressed as an allowlist.

## 3. Fail and allowlist policy

Documented in `docs/PHASE_6_SECURITY_REGISTER.md`. Summary:

- Fail on HIGH/CRITICAL for the dependency scanners; `pip-audit` fails on
  everything it can map.
- An allowlist entry requires: a pull-request review, a written justification, an
  expiry date, and the narrowest possible scope (a path, a rule, or a single
  advisory ID).
- A real credential finding is never allowlisted; it is removed and rotated.
  Allowlisting covers documented non-secrets and unfixed advisories accepted with
  an expiry date.
- No silent ignores: if a scanner surfaces an active vulnerability, either take a
  clean upgrade that keeps the full suite green, or stop and report the advisory
  ID.

## 4. Local verification

Environment: macOS (arm64) operator workstation, `gitleaks` 8.30.1 (Homebrew, same
version as CI), `actionlint` 1.7.12 (Homebrew, same version as CI), `pip-audit`
2.9.0 in a throwaway venv, Node 24.15.0 / npm 11.12.1.

| Check | Command | Result |
| --- | --- | --- |
| Workflow lint | `actionlint -no-color` | exit 0, no findings (was 3 findings) |
| Secret scan, full history | `gitleaks git --config .gitleaks.toml --redact --no-banner` | `no leaks found`, 53 commits, exit 0 |
| Python dependencies | `pip-audit -r services/api/requirements.txt --strict` | `No known vulnerabilities found`, exit 0 |
| Node dependencies | `npm audit --omit=dev --audit-level=high` (in `apps/web`, and in a clean copy of `package.json` + `package-lock.json`) | 2 **moderate** advisories, no HIGH/CRITICAL; exit 0 |

The two moderate findings are `next` (`GHSA-7qx7-33qx-rqx2`,
`GHSA-f3mh-rxg3-f5g2`, `GHSA-pc58-hwjq-p385`) and `semver`
(`GHSA-rfgr-cjwv-66j6`). Both are **below** the configured `--audit-level=high`
threshold, so they do not fail the gate. They are recorded, not ignored: the
gate's contract is HIGH/CRITICAL, and this run proves it does not red on
moderates. Raising the threshold to `moderate` would require a Next.js upgrade
that is out of scope for this task.

### Negative and boundary tests

The gate must fail when it should fail, so each control was exercised in both
directions in throwaway repositories:

| Case | Expected | Observed |
| --- | --- | --- |
| `kunkor_prod_secret` in `src/p.py` | fail | exit 1, rule `kunkor-prod-secret-placeholder` |
| `kunkor_prod_secret` nested in `services/api/app/x.py` | fail | exit 1 |
| `kunkor_prod_secret` in `.github/w.yml` | pass (former scope excluded `.github`) | exit 0 |
| `kunkor_prod_secret` in `docs/n.md` | pass (former scope excluded `*.md`) | exit 0 |
| GitHub PAT shape in `src/a.py` | fail | exit 1, rule `github-pat` |
| Release tarball with a deliberately wrong SHA-256 | fail | `sha256sum -c` failed, install aborted |
| `pg_dump` version string `16.16` | match | `=~` matched |
| `pg_dump` version string `17.2`, `1.6` | no match | `=~` did not match |
| `npm ci` succeeds | no fallback | completed without fallback |
| `npm ci` fails | fallback runs | warning emitted, `npm install` ran |

A real finding in the test repository was also observed end to end: an early
version of the negative test left a GitHub PAT in history, and gitleaks reported
it because the scan covers all commits, not just the working tree. That is the
behavior the full-history checkout exists to obtain.

### Offline or operator-only limits (honest gaps)

- **The CI steps themselves are UNTESTED on a GitHub runner.** They were executed
  locally against the same pinned tool versions and verified structurally; the
  first real runner execution is PR #14's CI run.
- `sha256sum -c` (used in CI) was exercised as `shasum -a 256 -c` locally; the
  expected-hash file format is identical.
- The CI install steps download **linux** releases; the local negative test
  downloaded the Linux tarball purely to check the checksum gate, and the local
  scans used the Homebrew (macOS) binaries of the same pinned versions.

## 5. Scope boundaries

- No Dockerfile, `docker-compose.yml`, Trivy, or deployment change. Those belong
  to `TASK-S4-03b`.
- No application code, dependency, or test change. The full `537`-test suite is
  untouched by this task and must stay green in PR #14's remote CI.
- `9router` live calls and Telegram `sendMessage` remain off; nothing in this task
  contacts either.
