# TASK-R01-FIX — PostgreSQL 16 client provisioning in CI (locally validated, not pushed)

**Branch** `fix/test-env-isolation` · **base** `192f2a4` · **push** no · **remote run** none yet.

## Root cause (VERIFIED, not inferred)

`services/api/scripts/execute_backup_restore_drill.py::is_pg16_binary` accepts a binary only
when `--version` contains `" 16."`. It then tries `docker` **only** when the environment
variable `DOCKER_PG_CONTAINER` is set. `ubuntu-latest` ships an older `postgresql-client`,
and `ci.yml` sets no `DOCKER_PG_CONTAINER`, so both paths were exhausted and the drill
raised `RuntimeError: Neither compatible host pg_dump nor docker pg_dump succeeded`.

The drill itself is sound: it passes unchanged against PostgreSQL 16 with a 16.x client on
PATH — `1 passed in 0.94s`.

## Change (surgical)

One pure insertion of **25 lines** into `api-checks` only, immediately after
`actions/checkout@v4`. Nothing removed, nothing modified, `web-checks` and `secret-scan`
byte-identical.

1. **Provision PostgreSQL 16 client tools** — tries `postgresql-client-16` from default
   sources first; on failure installs `ca-certificates curl gnupg`, adds the PGDG repo keyed
   by `VERSION_CODENAME` from `/etc/os-release`, then installs the package. Finally appends
   `/usr/lib/postgresql/16/bin` to `$GITHUB_PATH` so later steps resolve PG16 ahead of
   older binaries.
2. **Verify PostgreSQL 16 client tools** — prints both versions and fails the job unless
   each matches `' 16\.'`, so a silent downgrade cannot reach pytest.

Both steps run before `Set up Python` and thus before `make test` / `make migrate-check`.

## Validation

| Check | Result | Status |
| --- | --- | --- |
| YAML parse | `yaml.safe_load` OK; 3 jobs unchanged | **VERIFIED** |
| Structural lint | PyYAML 6.0.3 assertions + `bash -n` on both blocks. `actionlint`/`yamllint` **not installed** on this host | **PARTIAL** |
| Gates preserved | all 6 existing gate steps present; provisioning precedes tests | **VERIFIED** |
| Provision on real ubuntu:24.04 | `postgresql-client-16 16.16-0ubuntu0.24.04.1` from default sources, `PROVISION_EXIT=0`, `GITHUB_PATH=/usr/lib/postgresql/16/bin` | **VERIFIED** |
| Verify step (positive) | `pg_dump`/`pg_restore` 16.16 resolved via `GITHUB_PATH`, `VERIFY_EXIT=0` | **VERIFIED** |
| Verify step (negative) | PG 15.8 stub on PATH ⇒ `VERIFY_EXIT=1` | **VERIFIED** |
| PGDG fallback branch | forced-failure run: `FALLBACK_EXIT=0`, installed `16.16-1.pgdg24.04+1`, key + `noble-pgdg` list correct | **VERIFIED** |
| `pytest` full suite | `386 passed, 2 warnings` | **VERIFIED** |
| `test_backup_restore.py` on PG16 | `1 passed in 0.94s` | **VERIFIED** |
| `ruff` | `All checks passed!` | **VERIFIED** |
| `mypy` | `no issues found in 45 source files` | **VERIFIED** |
| `make migrate-check` | 11 up / 11 down / 11 up | **VERIFIED** |
| `make authz-matrix` / `import-check` | 47 routes 100% / 0 violations | **VERIFIED** |
| `gitleaks dir .` | no leaks found | **VERIFIED** |
| Byte exactness | 0 `***` artifacts, CI password literal intact, no conflict markers, `git diff --check` clean; difflib shows a single `insert` of 25 lines | **VERIFIED** |

**Note on the local `***` observation.** The workflow's `TEST_DATABASE_URL` renders as
`postgresql://kunkor:***@…` in diffs and in my terminal output, but the real bytes contain
the CI password. I verified this by hashing and by counting the literal, so the rendering is
display redaction — not file corruption. This is also why every edit was applied
programmatically rather than through the diff-rendering patch tool.

## Not done

- **No push.** `TASK-R01` therefore stays **BLOCKED**: its acceptance is a green remote run,
  which cannot exist until an authorized push happens.
- `actionlint` was unavailable; GitHub will be the definitive workflow validator.
- The web and secret-scan jobs were not re-run locally (unchanged by this diff).

Raw gates: [gates.json](evidence/task-r01-fix/gates.json).

## Push proposal (needs one-line owner approval)

- **Repository:** `Sarasa-AI/kunkor`
- **Source:** `fix/test-env-isolation` @ the commit created alongside this report
- **Target:** `main` (fast-forward candidate: 4 commits ahead of `origin/main` `0ecbeeb`)
- **Recommended action:** push the branch first and open a pull request, so `pull_request`
  triggers the workflow and the backup-drill fix is proven green **before** anything lands
  on `main`. Approving a direct `main` push is the faster but riskier alternative.
