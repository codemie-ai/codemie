# Quality Gates

## Gate Order

Use Makefile targets when available; they are the command source of truth for this repo. List the current targets rather than trusting a copy here: `grep -nE '^[a-zA-Z_-]+:' Makefile`.

This guide keeps the commands. The gates an MR passes, in the order it meets them (hooks, local checks, the KRCI review pipeline, the compliance bot's items, autoreview, merge), are listed in [CONTRIBUTING.md](../../CONTRIBUTING.md); where the two differ, CONTRIBUTING.md is right.

### Lint And Format

**Policy**: Every language present in a change should be covered by a lint gate before delivery. Python is covered below; gaps for other languages (shell, container manifests, config formats) are tracked under EPMCDME-13739 and its sub-tasks.

**Run**: `make ruff`

**Import contracts**: `make lint-imports` checks the import boundaries declared in `.importlinter` (the pure `codemie_integrations` core and the CodeMinion / assistant boundary); `make ruff` runs it first.

**Pass**: Ruff format completes, `ruff check --fix` applies safe fixes, and final `ruff check` exits successfully. See the `ruff` target.

**Fail**: Ruff reports remaining violations after auto-fix; fix the reported files before delivery.

**Auto-fix**: `make ruff` already runs format and fix steps.

### Build

**Run**: `make build`

**Pass**: Poetry builds the package successfully. See the `build` target.

**Fail**: Packaging metadata, dependencies, or build configuration are invalid.

### License Headers

**Run**: `make license-check`

**Pass**: The Apache 2.0 header checker exits successfully. See the `license-check` target.

**Fail**: One or more Python or shell files are missing required headers.

**Auto-fix**: `make license-fix`

### Secret Scan

Two gates run gitleaks against the same image with the same `.gitleaks.toml` allowlist. The
image and tag are in the `Makefile`.

**CI / verify gate — `make gitleaks`**

Runs `gitleaks dir` against the full working tree. Docker-only; CI runners always have Docker. See the `gitleaks` target.

- **Pass**: Docker runs gitleaks with `--config=/workspace/.gitleaks.toml` and no hardcoded secrets are found.
- **Fail**: A secret-like value is detected or Docker is unavailable.
- **Skip if**: Docker is unavailable; report the environment block explicitly.

**Local pre-commit gate — `codemie-gitleaks`**

Runs `gitleaks protect --staged` via `scripts/git-hooks/validate_secrets.sh`, wired as the `codemie-gitleaks` local hook in `.pre-commit-config.yaml`. Detects Docker → Podman → Apple Containers and uses the first live engine. Hard-blocks the commit (exit 1) with an actionable hint if no engine is running.

- **Pass**: gitleaks reports no leaks in the staged diff.
- **Fail**: A secret is detected in staged changes, or no container engine is available.
- **Bypass**: `CODEMIE_PRECOMMIT_ENABLED=false` skips `codemie-gitleaks` (`codemie-pre-commit` has no switch). Use only when Docker/Podman is unavailable and the change is verified to contain no secrets — do NOT weaken to warn-and-continue.
- **Policy**: HIGH priority. Secrets must not enter a local commit.

### Tests

**Run**: `make test`

**Pass**: Pytest exits successfully over `tests/`. See the `test` target.

**Fail**: A test failure, import error, fixture error, or environment prerequisite is missing.

**Skip if**: The user did not request tests and the active task policy says tests are explicit-only.

### PostgreSQL Tests

Tests of an Alembic migration or of PostgreSQL-only SQL skip themselves unless `HOSTED_TEST_DATABASE_URL` is set, so `make test` passes without running them.

**Run**: `HOSTED_TEST_DATABASE_URL=<isolated database> make test-pg PG_TESTS="<files>"` — for a migration, its `tests/codemie/migrations/test_<name>.py`; for a repository, its `*_pg.py` file.

**Pass**: The named files run against PostgreSQL and pass, with no PostgreSQL test reported as skipped. See the `test-pg` target.

**Fail**: A test fails, or `HOSTED_TEST_DATABASE_URL` is unset (the target refuses to run).

**Required when**: A change adds or edits an Alembic migration, or SQL whose behaviour differs between sqlite and PostgreSQL. A skipped PostgreSQL test is unverified, not passed.

**CLI analytics live tests**: the `test_live_*.py` files under `tests/codemie/repository/cli_analytics/` (and the live tests in `test_user_rollup_parity.py`) skip themselves unless `TEST_LOCAL_PG_URL` names a PostgreSQL database migrated to the CLI analytics head, not `HOSTED_TEST_DATABASE_URL`. Run them with `TEST_LOCAL_PG_URL=<isolated database> poetry run pytest <files> -n 0`. They are required when a change touches the CLI analytics SQL (`src/codemie/repository/cli_analytics/postgres/`): a skipped one is unverified, not passed.

### ACS Tests

**Run**: `make test-acs`

**Pass**: `alembic upgrade head` runs once on a template database of a PostgreSQL 17 server, each test in `tests/codemie_acs` that opens a connection runs on its own clone of it (made at its first connection), and pytest exits successfully. A test that starts with `seed_shipped_registry()` gets a clone that already holds the shipped registry. Coverage goes to `coverage-acs.xml`; no `acs_t_*` database is left.

**Server order**: 1. `ACS_TEST_PG_URL`, when set (a PostgreSQL 17 server and a role that can create databases). 2. The developer's PostgreSQL, found by `tests/codemie_acs/dev_server.py`, when it answers within 2 s, is 17 or later and the role can create databases. 3. A `postgres-test` container (`docker-compose.yml`, profile `test`). The target prints one line saying which server it uses and why.

**Workers**: `pytest-acs.ini` runs the tests in 4 pytest-xdist processes. A query on `pg_locks` or another server-wide view must filter on the current database. To debug one test, add `-n 0`.

**Options**: `make test-acs ACS_PG=container` skips step 2 and always uses `postgres-test`; `ACS_TEST_PG_URL` overrides both. `make test-acs-db-stop` stops the container. `up -d --wait` needs Compose 2.1 or later; the `COMPOSE` variable falls back to the standalone `docker-compose` when the `docker compose` plugin is missing.

**Fail**: A test fails, the server is older than 17, or any ACS test is skipped (a skipped test makes the run exit non-zero; xfail does not). With `CI=true` an unreachable server stops the run with an error; locally the tests skip and the run still exits non-zero.

**Skip if**: The change touches nothing under `src/codemie_acs`, `tests/codemie_acs` or the migrations, and the task policy says tests are explicit-only.

`make test` does not collect `tests/codemie_acs`, and `ACS_TEST_PG_URL` does not change it.

### Coverage

**Run**: `make coverage`

**Pass**: Coverage runs pytest and writes HTML coverage output. See the `coverage` target.

**Fail**: Test or coverage command fails.

**Skip if**: The user did not request coverage.

### Static Analysis

**Run**: `make sonar-local`

**Pass**: The Node-based Sonar runner completes successfully. See the `sonar-local` target.

**Fail**: Sonar prerequisites, token/config, Node runtime, coverage generation, or server-side quality gate fails.

**Skip if**: Sonar configuration, network access, or required credentials are unavailable.

### Full Verification

**Run**: `make verify`

**Pass**: Ruff, license, gitleaks, the Alembic heads check (`make check-alembic`) and tests complete successfully. See the `verify` target.

**Fail**: The first failing prerequisite determines the next debugging target.

**Skip if**: The task scope does not call for full verification or environment prerequisites are missing.

### Test Harness (MR compliance gate)

**Run**: `make test-harness`

**Pass**: The end-to-end test harness completes successfully. See the `test-harness` target.

**Fail**: One or more scenarios fail; paste the terminal summary into the MR anyway so reviewers see the failure.

**Skip if**: You are not opening a merge request (local iteration only).

To run live checks against the changed behavior, follow `.ai-run/guides/testing/local-verification.md`.

> **Required for the MR compliance bot**: paste the copy-pasted terminal summary of `make test-harness` into a `## Test harness` section of the MR description as a code block, following the [MR template](../../.gitlab/merge_request_templates/Default.md) (see [git-workflow.md](standards/git-workflow.md#mr-description)). Screenshots are not accepted. Without this section the `auto_epm-cdme_vcs` compliance bot fails items 4.1 and 4.2. Prereqs: docker stack up (`docker compose up -d`), superadmin fixtures, `~/.codemie/test-harness.json`; see the setup guide for the ENV=local Bearer-hijack patch.

## Exit codes that mislead

A gate here can fail for reasons unrelated to the change. The table is in
[`security/README.md`](security/README.md#exit-codes-that-mislead) — `make gitleaks` needing Docker,
the opt-in pre-push hook running `make sonar-local`, and collection errors caused by a stale environment.

A gate that could not run is unverified, not passed.

## After push

Every push to an MR that targets main runs the KRCI review pipeline (`ci-pipeline`), and the compliance bot reports on the MR; the
checks they run and the statuses that block a merge are in [CONTRIBUTING.md](../../CONTRIBUTING.md). Neither runs the
regression suite:

- The `auto_epm-cdme_vcs` compliance bot reads the MR description for the sections it requires, including the
  `## Test harness` block above. It checks text only.
- The regression (sanity) suite runs only when a human posts `/sanity` on the MR.

Whatever was not run locally was not run. The `/sanity` request wording is in
[`security/README.md`](security/README.md) § Regression run.
