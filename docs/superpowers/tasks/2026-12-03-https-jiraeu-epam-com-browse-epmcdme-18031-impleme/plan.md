# ACS test target on PostgreSQL 17 (EPMCDME-18031, sections 1-4) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add the `codemie_acs` package skeleton and `make test-acs`, which runs `tests/codemie_acs` on a real, migrated PostgreSQL 17 with one cloned database per test.

**Architecture:** A separate pytest config (`pytest-acs.ini`, `--confcutdir`) keeps the root engine mock out. `tests/codemie_acs/conftest.py` migrates a template database once and clones it per test. `make test-acs` picks the server: `ACS_TEST_PG_URL`, then the dev Postgres (`dev_server.py`), then a `postgres-test` container.

**Tech Stack:** pytest, pytest-env, pytest-asyncio, pytest-cov, psycopg2, asyncpg, SQLAlchemy, Alembic, docker-compose, Make.

**Spec:** the ticket EPMCDME-18031 sections 1-4, copied in `technical-analysis.md` section 1 (same directory). Section 5 (CI: Tekton sidecar, CI step, registry mirror, Sonar in the pipeline) and AC 9 are OUT of scope.

Commit per task using the repository's existing convention.

## Global Constraints

- Every new `.py` carries the Apache license header (copy `src/codemie/clients/postgres.py:1-12`). No explanatory code comments.
- `ACS_TEST_PG_URL` is the only input of the ACS conftest. Never read `TEST_LOCAL_PG_URL`.
- Do not use `--cov=src/codemie_acs`; coverage comes from `.coveragerc` `include`.
- Makefile recipe lines start with a tab. No feature docs under `docs/`.
- Tests are mock-based like the root suite wherever no server is needed; the ACS suite itself needs a PG 17 server.

Assumptions (adjust in review):
- `postgres-test` default image is `pgvector/pgvector:pg17`, the same image as the dev stack's `postgres` service, so the dev-server and container paths of `make test-acs` run on one server build. The CI sidecar should use this image too; the CI step is out of scope.
- `run-local-sonar.js` makes `coverage-acs.xml` by running `make test-acs` after the root coverage run, skipped under `SONAR_SKIP_TESTS`.
- Only the standalone `docker-compose` may exist locally; the `COMPOSE` fallback handles it, but `up -d --wait` needs Compose >= 2.1.
- `ENV=acs-test` flips non-local branches of `config.ENV` consumers (logger, local IdP, user provider, `main.py`). The smoke tests do not import `main.py`; accepted.
- Root-only autouse fixtures in `tests/conftest.py` do not load under `--confcutdir`; accepted.

## Acceptance criteria

- [ ] `make test-acs` runs `alembic upgrade head` on PostgreSQL 17 and runs `tests/codemie_acs` without `tests/conftest.py` (AC 1).
- [ ] Each ACS test runs on its own clone of the migrated template; no `acs_t_*` database remains after the run (AC 2).
- [ ] A server older than 17 stops the run with an error (AC 3).
- [ ] A skipped ACS test makes `make test-acs` exit non-zero; xfail does not (AC 4).
- [ ] With `CI=true` an unreachable server is an error; locally the tests skip and the run exits non-zero (AC 5).
- [ ] With no variable set, `make test-acs` uses the dev PG 17 when usable, else `postgres-test`, and prints one line naming the server and why (AC 6).
- [ ] `ACS_PG=container` always uses `postgres-test`; `ACS_TEST_PG_URL` overrides both (AC 7).
- [ ] `ACS_TEST_PG_URL` does not change `make test`, which does not collect `tests/codemie_acs` (AC 8).
- [ ] The application image imports `codemie_acs` (AC 10; the Dockerfile copies all of `src/`, no edit expected).
- [ ] Sonar config includes `src/codemie_acs` and `coverage-acs.xml` (AC 11, in-repo part only).
- [ ] `make check-deps` and `make license-check` pass (AC 12).

Negative constraints honored: no `--cov=src/codemie_acs` (Task 1 uses `.coveragerc` `include`; `make test-acs` in Task 5 uses bare `--cov`); no use of `TEST_LOCAL_PG_URL` (Global Constraints, Task 3); no CI work (section 5 and AC 9 excluded); `legacy` does not import `codemie_acs/models.py` and `codemie` imports only `api.py`/`bootstrap.py` (Task 1 guide text); no feature docs under `docs/`; no code comments.

## Review Focus

- `pytest tests/` (explicit path, as `make coverage` and `run-local-sonar.js` call it) must still ignore `tests/codemie_acs`; Task 1 step 4 and Task 3 step 5 check it.
- A skipped test must give a non-zero exit while an xfail must not (Task 3 step 4).
- No `acs_t_*` database remains after a normal run or a failing test (Task 3 step 4).
- `dev_server.py` must never print the password and must exit 1 under `PG_IAM_AUTH_PROVIDER` (Task 4 tests).
- Async engine disposal must clear the ledger engine and `_ledger_stream_slots` too (Task 2 tests).

---

### Task 1: Package skeleton, coverage, Sonar and pytest configuration

**Files:**
- Create: `src/codemie_acs/__init__.py` (license header only), `pytest-acs.ini`
- Modify: `pyproject.toml:16` (add `{ include = "codemie_acs", from = "src" }`), `pyproject.toml:263` (`known-first-party` gains `"codemie_acs"`), `.coveragerc` (`include` gains `src/codemie_acs/*`), `sonar-project.properties` (`sonar.sources=src/codemie,src/codemie_acs`; `sonar.python.coverage.reportPaths=coverage.xml,coverage-acs.xml`), `pytest.ini:4` (`addopts` gains `--ignore=tests/codemie_acs`), `scripts/sonar/run-local-sonar.js:380-389`, `.ai-run/guides/architecture/project-structure.md`

**Test-first: no** — configuration and documentation only; checked by the commands in the steps.

**Interfaces:**
- Produces: `pytest-acs.ini`, consumed by Tasks 3 and 5.

- [ ] **Step 1:** Create `pytest-acs.ini` with the exact content from the ticket (technical-analysis.md section 1, item 2): testpaths `tests/codemie_acs`, `pythonpath = src`, addopts `--import-mode=importlib --confcutdir=tests/codemie_acs -p no:cacheprovider -p no:xdist -ra`, `asyncio_default_fixture_loop_scope = function`, env block `DEFAULT_DB_SCHEMA=codemie`, `PG_IAM_AUTH_PROVIDER=`, `PG_POOL_SIZE=10`, `SPEND_LEDGER_POOL_SIZE=0`.
- [ ] **Step 2:** Apply the one-line edits listed under Files. In `run-local-sonar.js`, after the root coverage `runCommand` (inside the same else branch), add `runCommand('make', ['test-acs'], { description: 'ACS coverage generation' })` and extend the log text to name `coverage-acs.xml`; the `SONAR_SKIP_TESTS` message also names it.
- [ ] **Step 3:** In `project-structure.md` add `codemie_acs` to the Main Packages paragraph and a short "codemie_acs import rules" subsection stating exactly: `codemie` imports only `codemie_acs/api.py` and `codemie_acs/bootstrap.py` (tests may also import `codemie_acs/testing.py`); only `codemie_acs/legacy` imports `codemie` feature modules (for example `Ability`, models and repositories of assistants, integrations, conversations); other `codemie_acs` modules import only the configuration, `clients/postgres.py`, the exceptions, the `User` model and the logger; `codemie_acs/legacy` does not import `codemie_acs/models.py`. Do not reference private design docs or decision ids.
- [ ] **Step 4: Verify.** Run `make check-deps` and `make license-check`. The `--ignore` check for an explicit `tests/` path needs a test under `tests/codemie_acs`, so it runs in Task 3 step 5.
- [ ] **Step 5:** Commit.

---

### Task 2: Public async dispose on `PostgresClient`

**Files:**
- Modify: `src/codemie/clients/postgres.py` (new classmethod after `cleanup_ledger_async_engine`, around line 256)
- Test: `tests/codemie/clients/test_postgres_async_dispose.py` (root-suite style, as in `test_postgres_ledger_engine.py`: `patch.dict(..., clear=True)` on the caches, `AsyncMock` engines)

**Test-first: yes** — `test_dispose_async_engines_awaits_dispose_on_async_and_ledger_engines_and_clears_caches` fails with `AttributeError` before the method exists.

**Interfaces:**
- Produces: `PostgresClient.dispose_async_engines() -> None` (`@classmethod`, `async`). For the current pid it pops and awaits `dispose()` on the engine in `_async_engines` and in `_ledger_async_engines`, and pops `_ledger_stream_slots`. No-op when nothing is cached. Task 3 awaits it.

- [ ] **Step 1:** Write the failing tests: (a) both engines get `dispose` awaited once and all three caches lose the pid entry; (b) with empty caches the call does not raise; (c) only the async engine cached (ledger shared, `SPEND_LEDGER_POOL_SIZE=0`) works.
- [ ] **Step 2:** Run `poetry run pytest tests/codemie/clients/test_postgres_async_dispose.py -v`; expect FAIL.
- [ ] **Step 3:** Implement `dispose_async_engines`. Leave `cleanup_async_engine` and `cleanup_ledger_async_engine` untouched.
- [ ] **Step 4:** Rerun; expect PASS. Commit.

---

### Task 3: ACS conftest and smoke tests

**Files:**
- Create: `tests/codemie_acs/conftest.py`, `tests/codemie_acs/test_smoke.py`

**Test-first: yes** — write `test_smoke.py` first; `test_sync_and_async_engines_point_at_the_clone` fails with "fixture 'sync_engine' not found" until the conftest exists.

**Interfaces:**
- Consumes: `PostgresClient.dispose_async_engines()` (Task 2), `pytest-acs.ini` (Task 1).
- Produces: fixtures `sync_engine` (psycopg2 `Engine`) and `async_engine` (asyncpg `AsyncEngine`), both on the per-test clone with `search_path=codemie,public`; autouse per-test clone; autouse async dispose.

- [ ] **Step 1: `test_smoke.py`** with these tests (async ones are `@pytest.mark.asyncio`):
  - `test_server_is_postgresql_17`: `SHOW server_version_num` >= 170000.
  - `test_alembic_version_is_head`: `alembic_version.version_num` in schema `codemie` equals `ScriptDirectory.from_config(cfg).get_current_head()`, where `cfg = Config(config.ALEMBIC_INI_PATH)` with `script_location=config.ALEMBIC_MIGRATIONS_DIR`.
  - `test_codemie_acs_imports`: `import codemie_acs`.
  - `test_sync_and_async_engines_point_at_the_clone`: `current_database()` through `PostgresClient.get_engine()`, `sync_engine` and `async_engine` (and `get_async_engine()`) all equal one `acs_t_*` clone name that is not the template (`..._tpl`).
- [ ] **Step 2:** Run `ACS_TEST_PG_URL=<PG17 url> poetry run pytest -c pytest-acs.ini`; expect fixture-not-found errors.
- [ ] **Step 3: Implement `conftest.py`.** Module top, before any `codemie` import: read `ACS_TEST_PG_URL`, set `os.environ["ENV"]="acs-test"` and `os.environ["PG_URL"]` to the template URL. Then, with these exact behaviors:
  - Session fixture (autouse, session): connect with an `AUTOCOMMIT` psycopg2 engine, retrying the first connection for up to 5 s. Unreachable server (or `ACS_TEST_PG_URL` unset): `pytest.skip` locally, `pytest.exit(..., returncode=1)` when `CI` lower-cased is in `{"1","true","yes"}`. `server_version_num < 170000`: `pytest.exit` naming the version. Drop `acs_t_*` databases whose embedded epoch is older than 6 h (`DROP DATABASE ... WITH (FORCE)`). Create template `acs_t_<int epoch>_<8 hex>_tpl`, point `config.PG_URL` at it, reset the engine caches, run `alembic.command.upgrade(cfg, "head")` with `cfg` built as in the smoke test (mirrors `postgres.py:291`), then dispose codemie's sync, async and ledger engines synchronously so the template has no connection. Teardown drops the template.
  - Per-test autouse fixture: `CREATE DATABASE acs_t_<epoch>_<hex>_<n> TEMPLATE <tpl>`, set `config.PG_URL` to the clone URL, clear `_engines`, `_async_engines`, `_ledger_async_engines`, `_ledger_stream_slots`; after the test `PostgresClient.cleanup_engine()` and `DROP DATABASE ... WITH (FORCE)`.
  - Async autouse `pytest_asyncio.fixture` awaiting `PostgresClient.dispose_async_engines()` in teardown, so it runs before the clone drop.
  - `sync_engine` / `async_engine`: URLs built from the clone, with `connect_args` `options=-c search_path=codemie,public` (psycopg2) and `server_settings.search_path` (asyncpg); disposed after use.
  - `pytest_runtest_logreport(report)`: count when `report.skipped and not hasattr(report, "wasxfail")`. `pytest_sessionfinish(session, exitstatus)`: set `session.exitstatus = 1` when the count is above 0.
- [ ] **Step 4: Verify** against a PG 17 server (`ACS_TEST_PG_URL=... poetry run pytest -c pytest-acs.ini`): smoke tests pass and `SELECT datname FROM pg_database WHERE datname LIKE 'acs_t_%'` is empty afterwards. Then, with temporary tests removed afterwards: a deliberate `skip` exits 1, an `xfail` does not, an unset URL skips and exits 1, `CI=true` with an unreachable URL stops with an error, a PG 16 server stops with an error (AC 3-5).
- [ ] **Step 5:** Run `poetry run pytest tests/ --collect-only -q` and confirm `tests/codemie_acs` is not collected. If an explicit `tests/` path does not honor the root `--ignore`, add `--ignore=tests/codemie_acs` to the `make test`, `make coverage` and `run-local-sonar.js` invocations. Commit.

---

### Task 4: `dev_server.py`

**Files:**
- Create: `tests/codemie_acs/dev_server.py`, `tests/codemie_acs/test_dev_server.py`

**Test-first: yes** — `test_dev_server.py` loads the script via `importlib.util.spec_from_file_location` and fails with a missing-file error until it exists. Tests patch `psycopg2.connect` and `config`, so they need no server beyond what the suite's autouse fixtures already provide.

**Interfaces:**
- Produces: `dev_server.main() -> int`, run as `python tests/codemie_acs/dev_server.py`. Stdout is the URL only; exit 0 on success; otherwise one stderr line `[acs] <reason>; starting postgres-test` and exit 1. Used by Task 5.

- [ ] **Step 1:** Tests, one assertion group each:
  - usable server (version 170002, role with `CREATEDB`): returns 0, stdout equals the URL, stderr is `[acs] using the dev PostgreSQL at <host:port/db>` with no password.
  - version 160015: returns 1, one stderr line containing `160015` and `need 17`.
  - role without `CREATEDB` and not superuser: returns 1.
  - `psycopg2.OperationalError`: returns 1 with one stderr line.
  - `config.PG_IAM_AUTH_PROVIDER = "aws"`: returns 1 without calling `psycopg2.connect`.
  - `connect_timeout=2` is passed to `psycopg2.connect`.
- [ ] **Step 2:** Run the file; expect FAIL.
- [ ] **Step 3:** Implement. The URL comes from `PostgresClient._get_connection_string()`; query `SHOW server_version_num` and `SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user`; hide the password in the message with `make_url(url).render_as_string(hide_password=True)`.
- [ ] **Step 4:** Rerun; expect PASS. Run `poetry run python tests/codemie_acs/dev_server.py` against the dev stack: it prints the URL and exits 0. Commit.

---

### Task 5: Compose service, Makefile targets and quality-gates guide

**Files:**
- Modify: `docker-compose.yml` (header profile list and a new `postgres-test` service, ticket content verbatim, image default `${ACS_TEST_PG_IMAGE:-pgvector/pgvector:pg17}`, matching the dev stack), `Makefile` (after `test:`; ticket `COMPOSE`, `ACS_COMPOSE`, `ACS_PG ?= auto`, `test-acs`, `test-acs-db-stop`), `.ai-run/guides/quality-gates.md` (new "ACS tests" gate after Tests)

**Test-first: no** — build and docs configuration; verified by running the targets.

**Interfaces:**
- Consumes: `dev_server.py` (Task 4), `pytest-acs.ini` (Task 1).

- [ ] **Step 1:** Add the service and Makefile targets exactly as in the ticket (technical-analysis.md section 1, item 4; tab-indented recipes).
- [ ] **Step 2:** Document in `quality-gates.md`, in the Run/Pass/Fail/Skip-if shape: `make test-acs`; server order (1 `ACS_TEST_PG_URL`, 2 dev PostgreSQL via `dev_server.py`, 3 `postgres-test` container); `ACS_PG=container` skips step 2; `ACS_TEST_PG_URL` overrides both; `make test-acs-db-stop`; a skipped test fails the run; `CI=true` makes an unreachable server an error; `--wait` needs Compose >= 2.1.
- [ ] **Step 3: Verify.** `docker-compose config -q` (or `docker compose`) with and without `--profile test`; `make test-acs` on the dev PG 17 prints `[acs] using the dev PostgreSQL at ...` and passes; `make test-acs ACS_PG=container` starts `postgres-test` and passes; `ACS_TEST_PG_URL=... make test-acs` overrides both; `make test` with `ACS_TEST_PG_URL` set is unchanged and collects nothing under `tests/codemie_acs` (AC 8); `make test-acs-db-stop`; `make license-check` and `make check-deps`. Commit.
