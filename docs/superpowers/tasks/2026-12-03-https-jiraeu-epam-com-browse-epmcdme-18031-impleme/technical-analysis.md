# Technical Research

**Task**: acs postgres pytest alembic test-target
**Generated**: 2026-12-03
**Research path**: filesystem

---

## 1. Original Context

User request: "https://jiraeu.epam.com/browse/EPMCDME-18031 implement everything except CI part"
Scope: implement sections 1-4 of the ticket below. Section 5 (CI, Platform team, KubeRocketCI pipeline) is OUT of scope. Acceptance criteria that depend only on CI (the CI sidecar, pipeline failing on skipped tests, concurrent pipelines not sharing a database, Sonar analysis run in the pipeline) are out of scope, but the in-repo Sonar config changes in section 1 (sonar-project.properties, scripts/sonar/run-local-sonar.js) are in scope.

Ticket EPMCDME-18031: [G0] ACS test target on PostgreSQL 17 in the merge pipeline (codemie). Type Task, epic EPMCDME-17675 (ACS - Access Control System), relates to story EPMCDME-18030.

Problem
This task is a part of the story EPMCDME-18030 in the epic EPMCDME-17675 (ACS, the Access Control System).
The ACS access rule is Python code in a new package src/codemie_acs: it composes SQL with SQLAlchemy Core, and PostgreSQL 17 evaluates it in each query. Only tests on a real PostgreSQL 17 with the Alembic migrations applied can verify it. The repository has no such target today: the root suite replaces the database engine with a mock (mock_database_engine in tests/conftest.py). A test that passes only on SQLite or a mock is not sufficient, and a skipped ACS test must fail CI.

What to do

1. Package src/codemie_acs
* src/codemie_acs/__init__.py with the license header, no other module.
* pyproject.toml: add codemie_acs (from src) to packages and to known-first-party of the Ruff isort settings.
* .coveragerc: add src/codemie_acs/* to include. Do not use --cov=src/codemie_acs: it changes the paths in the XML and Sonar reports 0 %.
* sonar-project.properties: sonar.sources=src/codemie,src/codemie_acs and sonar.python.coverage.reportPaths=coverage.xml,coverage-acs.xml. scripts/sonar/run-local-sonar.js also makes coverage-acs.xml.
* .ai-run/guides/architecture/project-structure.md: add the package and its import rules:
  ** codemie imports only codemie_acs/api.py and codemie_acs/bootstrap.py (tests can also import codemie_acs/testing.py).
  ** In codemie_acs, only codemie_acs/legacy imports feature modules of codemie (for example Ability, and the models and repositories of assistants, integrations, conversations). Other modules import only the configuration, clients/postgres.py, the exceptions, the User model and the logger. codemie_acs/legacy does not import codemie_acs/models.py.

2. Test configuration
* Tests live in tests/codemie_acs/.
* pytest-acs.ini at the repository root:
[pytest]
testpaths = tests/codemie_acs
pythonpath = src
addopts = --import-mode=importlib --confcutdir=tests/codemie_acs -p no:cacheprovider -p no:xdist -ra
asyncio_default_fixture_loop_scope = function
env =
    DEFAULT_DB_SCHEMA=codemie
    PG_IAM_AUTH_PROVIDER=
    PG_POOL_SIZE=10
    SPEND_LEDGER_POOL_SIZE=0
--confcutdir keeps tests/conftest.py (and its engine mock) out. The env block (pytest-env) pins settings that a developer's .env could change and that CI does not have.
* Root pytest.ini: add --ignore=tests/codemie_acs to addopts, so make test and make coverage do not collect these tests.

3. tests/codemie_acs/conftest.py
The only input is ACS_TEST_PG_URL: the URL of a PostgreSQL 17 server and a role that can CREATE DATABASE; the database in the URL is only used to connect. Do not reuse TEST_LOCAL_PG_URL: root test files already read it with another meaning, and sharing it breaks make test.
* Before any codemie import: set ENV=acs-test (any value except local; .env would otherwise set local) and PG_URL to the template database below.
* Session start:
  ** connect with an AUTOCOMMIT engine; retry the first connection for up to 5 s (Docker Desktop publishes the port about 1 s after the container is healthy);
  ** not reachable: skip locally; stop with an error when CI is 1, true or yes;
  ** server_version_num < 170000: stop with an error;
  ** drop acs_t_* databases older than 6 hours (left by interrupted runs; put the epoch in the name);
  ** create the template acs_t_<epoch>_<hex>_tpl, run alembic upgrade head on it once (alembic.command.upgrade in the process; src/external/alembic/env.py connects through PostgresClient.get_engine()), then dispose codemie's engines (a template must have no open connection).
* Each test (autouse fixture): CREATE DATABASE <clone> TEMPLATE <template>, set config.PG_URL to the clone, reset the engine caches of PostgresClient (sync, async, ledger), run the test, then DROP DATABASE <clone> WITH (FORCE). A clone takes 20 to 50 ms. No row cleanup: tests may commit, use several connections and write history tables.
* An async autouse fixture disposes codemie's async and ledger engines in the test's event loop (cleanup_async_engine() is sync and leaves asyncpg connections open). Add a public async dispose to PostgresClient for this.
* Fixtures sync_engine (psycopg2) and async_engine (asyncpg) on the clone, with search_path=codemie,public. Later ACS tests need both drivers: asyncpg uses prepared statements, and after five executions PostgreSQL can switch to a generic plan that ignores the partial indexes.
* Session end: drop the template. A pytest_runtest_logreport hook counts skips (xfail is not a skip), and pytest_sessionfinish sets exit status 1 when any test skipped.
* At least one smoke test: the server is PostgreSQL 17, the Alembic version is head, codemie_acs imports, and codemie's sync and async engines point at the test's clone. With no test, pytest exits 5.

4. Local run: make test-acs
No developer setup is needed. The target picks the server in this order:
 1. ACS_TEST_PG_URL, when set.
 2. The developer's own PostgreSQL, found by tests/codemie_acs/dev_server.py. The script builds the URL with PostgresClient._get_connection_string() (so PG_URL, POSTGRES_* from .env, or the config.py defaults, which point at the dev stack on localhost:5432). It prints the URL to stdout and exits 0 when the server answers within 2 s (connect_timeout=2), is version 17 or later, and the role has CREATEDB or superuser. Otherwise, or when PG_IAM_AUTH_PROVIDER is set, it writes one line to stderr with the reason (for example "[acs] the dev PostgreSQL at … is 160015, the ACS tests need 17; starting postgres-test") and exits 1. On success it writes "[acs] using the dev PostgreSQL at …" (password hidden).
 3. A postgres-test container. make test-acs ACS_PG=container skips step 2 and always uses it.

docker-compose.yml, new service:
  postgres-test:
    image: ${ACS_TEST_PG_IMAGE:-postgres:17}
    profiles: [test]
    environment:
      - POSTGRES_PASSWORD=postgres
    command: ["postgres", "-c", "fsync=off", "-c", "synchronous_commit=off", "-c", "full_page_writes=off"]
    ports:
      - "127.0.0.1:${ACS_TEST_PG_PORT:-}:5432"
    tmpfs:
      - /var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U postgres"]
      interval: 1s
      timeout: 3s
      retries: 60
Pin the image to postgres:17.<minor>, the same tag as CI.

Makefile (recipe lines start with a tab):
COMPOSE ?= $(shell docker compose version >/dev/null 2>&1 && echo "docker compose" || echo docker-compose)
ACS_COMPOSE = $(COMPOSE) --profile test
ACS_PG ?= auto

test-acs:
	@url="$$ACS_TEST_PG_URL"; \
	if [ -z "$$url" ] && [ "$(ACS_PG)" != "container" ]; then \
	  url="$$(poetry run python tests/codemie_acs/dev_server.py)"; \
	fi; \
	if [ -z "$$url" ]; then \
	  $(ACS_COMPOSE) up -d --wait postgres-test >/dev/null || exit 1; \
	  url="postgresql://postgres:postgres@$$($(ACS_COMPOSE) port postgres-test 5432)/postgres"; \
	fi; \
	ACS_TEST_PG_URL="$$url" poetry run pytest -c pytest-acs.ini --cov --cov-report=xml:coverage-acs.xml

test-acs-db-stop:
	@$(ACS_COMPOSE) stop postgres-test

.ai-run/guides/quality-gates.md: add make test-acs, the server order, ACS_PG=container, make test-acs-db-stop and ACS_TEST_PG_URL.

5. CI (Platform team, KubeRocketCI review pipeline) -- OUT OF SCOPE for this run (PostgreSQL 17 sidecar in the Tekton Task, the CI step, registry-mirror image pull, passing coverage-acs.xml to the Sonar analysis in the pipeline).

Acceptance criteria
1. make test-acs runs alembic upgrade head on PostgreSQL 17 and runs tests/codemie_acs with no engine mock (tests/conftest.py is not loaded).
2. Each ACS test runs on its own database cloned from the migrated template; after the run no acs_t_* database is left.
3. A server older than 17 stops the run with an error.
4. A skipped ACS test makes make test-acs exit non-zero.
5. In CI (CI=true), an unreachable server stops the run with an error; locally the tests skip and the run exits non-zero.
6. Locally, with no variable set, make test-acs passes on the dev stack's PostgreSQL 17 when it is usable, else on postgres-test, and prints one line saying which server it used and why.
7. make test-acs ACS_PG=container always uses postgres-test; ACS_TEST_PG_URL overrides both.
8. Setting ACS_TEST_PG_URL does not change the result of make test, and make test does not collect tests/codemie_acs.
9. (CI only - out of scope) A merge request with a failed or skipped test in tests/codemie_acs fails the pipeline, and concurrent merge request pipelines do not share a database.
10. The application image imports codemie_acs.
11. The Sonar analysis includes src/codemie_acs, with coverage from coverage-acs.xml.
12. make check-deps and make license-check pass.

Research focus: tests/conftest.py and mock_database_engine; pytest.ini, .coveragerc, pyproject.toml packages / ruff isort config; Makefile and docker-compose.yml; PostgresClient (src/codemie/clients/postgres.py: get_engine, async/ledger engines, caches, _get_connection_string, cleanup_async_engine); config.py PG_URL / POSTGRES_* / ENV / DEFAULT_DB_SCHEMA / PG_IAM_AUTH_PROVIDER / SPEND_LEDGER_POOL_SIZE; src/external/alembic/env.py; Dockerfile (does the image copy src/codemie_acs? check poetry packages handling); sonar-project.properties and scripts/sonar/run-local-sonar.js; make check-deps and make license-check (license header expectations); pytest-env / pytest-asyncio / psycopg2 / asyncpg availability in pyproject; .ai-run/guides/architecture/project-structure.md and .ai-run/guides/quality-gates.md.

feature_area: acs postgres pytest alembic test-target

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: run tests against a real, migrated PostgreSQL (not a mock)**
- `tests/conftest.py:134` `mock_database_engine`: session, autouse; patches `PostgresClient.get_engine` and `scheduler_settings_service._get_lock_engine` with a MagicMock. Applies to everything under `tests/` (loaded unless `--confcutdir` stops it). Only `get_engine` is mocked; async and ledger engines are not.
- `tests/conftest.py:77` autouse `isolate_run_reporting_state` and `:122` autouse `require_pytest_plugins` (needs `pytest_env`, `pytest_mock`): also root-only; neither runs under `--confcutdir=tests/codemie_acs`.
- Live-Postgres tests already exist, each reading `TEST_LOCAL_PG_URL` (default or skip-if-unset): about 55 files, e.g. `tests/codemie/repository/cli_analytics/support/live_engine.py:25` (default `postgresql://postgres:password@localhost:5432/postgres`, skips when unreachable), `tests/codemie/service/pg_conversations.py:41` (`skipif` when unset), `tests/external/alembic/test_mcp_rows_migration_postgres.py`, `tests/codemie/rest_api/models/mcp_rows_pg_support.py`. They share one server and clean rows; none uses a template database, none fails on skip. These run under `make test` (root suite), which is why ACS uses a different variable.
- Migration application in-process: `src/codemie/clients/postgres.py:291` `alembic_upgrade_postgres()` (`Config(config.ALEMBIC_INI_PATH)`, `script_location=config.ALEMBIC_MIGRATIONS_DIR`, `command.upgrade(cfg, "head")`); called by `src/codemie/rest_api/main.py:553`. `config.ALEMBIC_INI_PATH` = `src/external/alembic/alembic.ini` (`config.py:170-171`). No `alembic.ini` at the repo root.
- `src/external/alembic/env.py:~212` `run_migrations_online` uses `PostgresClient.get_engine()`, runs `SET search_path TO <DEFAULT_DB_SCHEMA>, public`, locks `alembic_version`. env.py imports ~50 model modules from `codemie.*` at load time (import of the whole app model layer, no mock needed). Migration `f90b60343f8c` does `CREATE SCHEMA IF NOT EXISTS <DEFAULT_DB_SCHEMA>`; one migration `e3b7c1a95d42` runs `CREATE EXTENSION IF NOT EXISTS pg_trgm` (contrib, present in plain `postgres:17`); no migration references pgvector (dev stack uses `pgvector/pgvector:pg17`, `docker-compose.yml:107`). 234 files in `src/external/alembic/versions`.
- `src/codemie/rest_api/main.py:553` is also what production runs; there is no other migration runner.

**Purpose B: engines, caches and settings the test fixtures must steer**
- `PostgresClient` (`src/codemie/clients/postgres.py:84`): class-level dicts keyed by `os.getpid()`: `_engines`, `_async_engines`, `_ledger_async_engines`, plus `_ledger_stream_slots` (asyncio semaphore, keyed by pid, built from async engine pool size).
  - `get_engine()` (:150) sync engine, `connect_args options=-c search_path=<DEFAULT_DB_SCHEMA>,public`, `pool_size=config.PG_POOL_SIZE` if `initial_pid == pid`, registers `atexit.register(cls.cleanup_engine)` on each creation.
  - `get_async_engine()` (:191) asyncpg, `server_settings.search_path`, `max_overflow=0`.
  - `get_ledger_async_engine()` (:225) returns `get_async_engine()` when `SPEND_LEDGER_POOL_SIZE <= 0`, otherwise a separate engine in `_ledger_async_engines`.
  - `cleanup_engine` (:171) sync `dispose()`; `cleanup_async_engine` (:206) and `cleanup_ledger_async_engine` (:256) are sync, call `engine.sync_engine.dispose()` and pop the cache (cleanup_async_engine also pops `_ledger_stream_slots`). **No async dispose exists** (`grep "async def" postgres.py` finds only `get_async_session` / `get_ledger_async_session` / `ledger_stream_slot`).
  - `_get_connection_string(async_mode)` (:99): `config.PG_URL` wins (converted to `postgresql+asyncpg://` and `sslmode`->`ssl` for async); otherwise built from `POSTGRES_USER/HOST/PORT/DB/PASSWORD` (quote_plus), `PG_IAM_AUTH_PROVIDER` yields a URL without password plus `sslmode=require`. Underscore-private classmethod; no existing external caller in tests besides engine creation.
  - `get_libpq_url()` (:127) public alternative that renders a plain `postgresql://` URL (adds IAM token when configured).
  - `create_dedicated_engine(pool_size)` (:174): unmanaged engines (not in the caches), `atexit.register(engine.dispose)`.
  - Other engines outside the three caches: `scheduler_settings_service._get_lock_engine` (patched by the root mock; not read in this research), and the CLI analytics engine (`CLI_ANALYTICS_PG_URL`, `config.py:248`).
- Engines are created lazily; the URL is read from `config.PG_URL` (the module-level `config = Config()` singleton, `config.py:1485`) at creation time, so reassigning `config.PG_URL` plus clearing the caches redirects later engines (the mechanism the ticket specifies).
- `Config` (`src/codemie/configs/config.py:44`, pydantic-settings `BaseSettings`): `ENV: str = "local"` (:52), `POSTGRES_HOST/PORT/DB/USER/PASSWORD` defaults `localhost/5432/postgres/postgres/password` (:88-92), `PG_URL: str = ""` (:94), `PG_POOL_SIZE: int = 10` (:95), `DEFAULT_DB_SCHEMA: str = "codemie"` (:96), `PG_IAM_AUTH_PROVIDER: Literal["","gcp","aws","azure"] = ""` (:134), `SPEND_LEDGER_POOL_SIZE: int = Field(default=0, ge=0)` (:895). `model_config.env_file` = repo `.env` and `.env.local` (:1166); `load_env_files` (:1473) also pushes `.env.local` then `.env` into `os.environ` without overriding existing vars, at import of `codemie.configs.config`. Hence the ticket's "set ENV and PG_URL before any codemie import" (process env wins over `.env`).
- `config.ENV` consumers: `is_local` property (:1434, used by `configs/logger.py:39,86,158`), `rest_api/main.py:1484` (`if config.ENV != ENV_LOCAL`), `rest_api/security/idp/local.py:96`, `rest_api/security/user_providers/persistent.py:104`, `triggers/bindings/utils.py:61`, `enterprise/langfuse/dependencies.py:106`. Setting `ENV=acs-test` flips all of these to non-local behaviour (logger format, auth paths).

**Purpose C: dev-server discovery (`dev_server.py`) and the container**
- Existing dev Postgres: `docker-compose.yml:106` service `postgres`, image `pgvector/pgvector:pg17`, container_name `postgres`, `5432:5432`, user `postgres` / password `password` / db `postgres`, volume `postgres_data`, healthcheck every 10s. These match the `config.py` defaults, which is what `_get_connection_string()` yields with no `.env`.
- `docker-compose.yml:1-8` header documents profiles (`app`, `litellm`, `observability`, `full`; "no profile = base services only"). No `test` profile and no `postgres-test`, `tmpfs`, `ACS_*` anywhere (`grep -n "test-acs\|ACS_\|pg_isready"` found only the existing healthcheck). Volumes block at :301.
- Ticket YAML uses `${ACS_TEST_PG_PORT:-}` inside `"127.0.0.1:${...}:5432"`: with the variable unset this renders `127.0.0.1::5432`, which Compose accepts as host-ip + ephemeral host port (not verified by running Compose here).

**Purpose D: package wiring (pyproject, coverage, Sonar, Docker, license)**
- `pyproject.toml:16` `packages = [{ include = "codemie", from = "src" }, { include = "codemie_tools", from = "src" }]`; `pyproject.toml:263` `known-first-party = ["codemie", "codemie_tools"]`; `pyproject.toml:274` per-file ignore for `src/codemie_tools/*` (no entry for the new package). `[tool.ruff.lint] select` has no `S`/`PL`/`ARG`; strict set is applied by `make ruff-changed`.
- `.coveragerc` (15 lines): `core = sysmon`, `include = src/codemie/*, src/codemie_tools/*`, `omit = */templates/*, */codemie/clients/provider/*`; the comment block explains `include` vs `source` for Sonar paths. `make test` has no `--cov`; `make coverage` and `scripts/sonar/run-local-sonar.js:~284` run `pytest tests/ ... --cov --cov-report=xml:coverage.xml`.
- `sonar-project.properties` (7 lines): `sonar.sources=src/codemie`, `sonar.python.coverage.reportPaths=coverage.xml`, `sonar.tests=tests`, `sonar.exclusions=...src/codemie/clients/provider/**`. Note `src/codemie_tools` is not in `sonar.sources` today although `.coveragerc` includes it. `run-local-sonar.js` (`readSonarProperties`, :~75) only reads `sonar.projectKey`; coverage generation is one `runCommand('poetry', ['run','pytest','tests/',...])` at :~284 gated by `SONAR_SKIP_TESTS`; scanner is run afterwards with `-Dsonar.projectKey/branch.name/qualitygate.wait`. Nothing there reads `sonar.python.coverage.reportPaths`.
- `Dockerfile`: builder `poetry install --only main ... --no-root`, then `COPY ./src /app/src` and `COPY ./pytest.ini /app`; CMD runs `uvicorn codemie.rest_api.main:app` from `/app` with `src` on the path via the poetry-installed environment/`.pth` (the package list in `[tool.poetry] packages` is not used with `--no-root`). The whole `src/` is copied, so `src/codemie_acs` lands in the image with no Dockerfile edit; `docker-compose.yml:38` also bind-mounts `./src`. No import path setup for `src/` was read in the Dockerfile (how `codemie` resolves at runtime — `pythonpath` in pytest.ini only affects tests — was not traced).
- `.gitlab-ci.yml` (651 bytes): only a `pre-ci-guard` wait job (`EXPECTED_CONTEXTS: ci-pipeline, compliance-report`); there is no test job in-repo. `.github/` has only ISSUE_TEMPLATE. `.pre-commit-config.yaml:18` pre-push hook runs `scripts/git-hooks/pre_push.sh` (pytest + sonar-local).
- `make check-deps` -> `python scripts/check_poetry_lock.py` (runs `poetry check --lock`; compares pyproject content hash with poetry.lock). **Editing `[tool.poetry] packages` is inside the hash input only if Poetry hashes it; not verified** — run `make check-deps` after the change. `make license-check` -> `scripts/license_headers/check_license_headers.py --check --quiet`: `.py` files under `src/`, `scripts/`, `tests/` need the Apache header (`COMMENT_STYLES` `.py` -> `#`, `INCLUDE_PREFIXES` at :243); excluded: `src/external/alembic/versions/`, `src/codemie/clients/provider/client/`, `tests/fixtures|data|__snapshots__`. `.yml/.yaml/.js/.sh` also in COMMENT_STYLES. `pytest-acs.ini` and `Makefile` carry the same header (Makefile line 1-12 `#` header), `.ini` is likely excluded (not read; `Makefile` header exists as a convention). New `tests/codemie_acs/*.py` and `src/codemie_acs/__init__.py` need the header (copy from `src/codemie/clients/postgres.py:1-12`).

**Purpose E: Python test dependencies**
- `pyproject.toml` dev group (:209-219): pytest ^8.3.1, pytest-asyncio ^1.4.0, pytest-cov ^7.1.0, pytest-env ^1.1.3 (lock 1.1.5), pytest-mock, pytest-httpx, pytest-xdist ^3.6.1. Main: `psycopg2-binary ^2.9.10` (:68, lock 2.9.10), `asyncpg ^0.30.0` (:99), `alembic ^1.15.2` (lock 1.15.2), `alembic-postgresql-enum ^1.7.0`, `psycopg[binary,pool] ^3.2.9` (:141). No new dependency is implied by the ticket; `-p no:xdist` is valid because xdist is installed.
- `pytest.ini` (root): `testpaths = tests`, `pythonpath = src`, `addopts = --import-mode=importlib -n 3`, `asyncio_default_fixture_loop_scope = function`, `env =` block (ENV=local, REPOS_LOCAL_DIR, PG_URL=postgresql://pg:pg123@localhost:111/postgres, MARKETPLACE_APPROVAL_GATE_ENABLED=false), markers `enterprise`, `performance`, filterwarnings. No `--ignore` entries today. `-n 3` is xdist; no `pytest_asyncio` mode is set (default strict, so async tests/fixtures need `@pytest_asyncio.fixture` / marks).

**Other touched code**
- `Makefile`: targets `test` (`poetry run pytest tests/`, :27), `coverage` (:60), `check-deps`, `license-check`, `sonar-local`, `run`; no `COMPOSE`/`ACS_*` variables; recipes use tabs; license header at top. `.PHONY` not used.
- `.ai-run/guides/architecture/project-structure.md`: 29 lines; "Main Packages" paragraph (`codemie`, `codemie_tools`), table "Area/Use", "Where New Code Belongs" Avoid/Prefer table, evidence lines citing `pyproject.toml:16`.
- `.ai-run/guides/quality-gates.md`: sections per gate (Lint, Build, License Headers, Secret Scan, Tests `make test`, Coverage `make coverage`, Static Analysis, Full Verification, Test Harness), each with Run/Pass/Fail/Skip-if; "After merge" says no pipeline in-repo runs gates.
- Import-rule targets: `codemie.core.ability.Ability` (`src/codemie/core/ability.py:119`), `codemie.rest_api.security.user.User` (`src/codemie/rest_api/security/user.py:105`). `codemie_acs/api.py`, `bootstrap.py`, `testing.py`, `legacy/`, `models.py` do not exist and are named only as import-rule subjects.

### Decisions Already in the Code
- Root suite never touches a real DB through `get_engine`: session mock (`tests/conftest.py:134`), `pytest.ini` PG_URL pointing at dead port 111; alternative (real DB) is used only per-file via `TEST_LOCAL_PG_URL` skip-if-absent. Reason: `tests/conftest.py:136-141` docstring ("prevent actual database connections").
- Engine caches are per-pid class dicts with `atexit` cleanup (`postgres.py:85-89,162,200`). Cleanup helpers are sync-only; reason none found.
- Settings are one module-level `config` object read lazily; `.env` is loaded into `os.environ` at import (`config.py:1473-1483`), process env has priority. Convention for test pinning: `pytest.ini` `env =` block with pytest-env (`pytest.ini`, and `tests/conftest.py:107-120` message).
- Convention for live-DB tests: skip (not fail) when unreachable (`live_engine.py:34`, `pg_conversations.py:42`). The ticket reverses this for ACS in CI.
- License headers are mandatory for `.py` in src/scripts/tests and applied via `make license-fix`.
- Sonar sources limited to `src/codemie`; `src/codemie_tools` has coverage included but is not a Sonar source (`sonar-project.properties`, `.coveragerc`).
- Data in a form it was not stored for: `tests/codemie_acs/dev_server.py` needs the connection URL as a plain string from `PostgresClient._get_connection_string()` (private, returns `config.PG_URL` or a `postgresql://user:pass@host:port/db` built from `POSTGRES_*`; returns a URL without password under IAM). Usual alternative: `get_libpq_url()` (public; adds IAM token).

### Task Statements Checked Against the Code
- "the root suite replaces the database engine with a mock (mock_database_engine in tests/conftest.py)": holds (`tests/conftest.py:134`).
- "--confcutdir keeps tests/conftest.py out": holds in the sense that the only conftest above `tests/codemie_acs` is `tests/conftest.py`; no `tests/__init__.py`-level plugin registration was found beyond it (`tests/__init__.py` exists). Behaviour of `--confcutdir` with `-c pytest-acs.ini` is unverified by a run.
- "Do not reuse TEST_LOCAL_PG_URL: root test files already read it": holds (about 55 files under `tests/`, e.g. `live_engine.py:25`, `pg_conversations.py:41`).
- "cleanup_async_engine() is sync and leaves asyncpg connections open": holds (`postgres.py:206-212`, `sync_engine.dispose()` only).
- "src/external/alembic/env.py connects through PostgresClient.get_engine()": holds (`env.py` `connectable = PostgresClient.get_engine()`).
- "the config.py defaults point at the dev stack on localhost:5432": holds (`config.py:88-92`; `docker-compose.yml:106-116` user `postgres`, password `password`, port 5432).
- "ENV=acs-test (any value except local; .env would otherwise set local)": holds that the default is `local` (`config.py:52`) and `.env`/`.env.local` are loaded (`:1166`, `:1473`); `.env` content not read (secret-guard). Other values change behaviour at the `config.ENV` consumers listed above.
- "Pin the image to postgres:17.<minor>, the same tag as CI": unverified; CI config for the sidecar is outside this repository (`.gitlab-ci.yml` has no test job). The minor version is not in the repo; dev stack uses `pgvector/pgvector:pg17` (floating).
- "The application image imports codemie_acs": the Dockerfile copies all of `src/` (`Dockerfile:COPY ./src /app/src`); import resolution inside the image is not traced (see Purpose D).
- "make test does not collect tests/codemie_acs" requires a root `--ignore`; keeps in place `testpaths = tests` and `-n 3` (`pytest.ini`); `make coverage` and `run-local-sonar.js:~284` run `pytest tests/` too and so also pick up the ignore.
- "dev stack's PostgreSQL 17": holds for the image tag (`pgvector/pgvector:pg17`); the role is the superuser `postgres`.
- "PostgreSQL 17 evaluates it ... partial indexes / generic plan after five executions": unverified (PostgreSQL behaviour, outside the repo).

### Consumers of Changed Contracts
- `PostgresClient` caches (`_engines`, `_async_engines`, `_ledger_async_engines`, `_ledger_stream_slots`): consumers are `get_engine`, `get_async_engine`, `get_ledger_async_engine`, `get_shared_ledger_stream_slots`, `cleanup_*`, and `get_session` / `transactional_session` / `get_async_session` / `get_ledger_async_session` / `ledger_stream_slot` in the same file. Tests/other modules touching these names: not enumerated by a repo-wide search (tests directory search was blocked by the secret guard for non-narrowed greps; `grep -rn` limited to specific files done).
- A new public async dispose on `PostgresClient` adds a method; existing callers of `cleanup_async_engine` / `cleanup_ledger_async_engine` (`atexit` registrations at `postgres.py:200,251`) are untouched.
- `config.PG_URL` reassignment: read at engine-creation time by `_get_connection_string` (`postgres.py:101`) and by `Config(PG_URL=...)` users such as `tests/.../live_engine.py:35`; also `CLI_ANALYTICS_PG_URL` falls back to the application database per `config.py:246`.
- Root `pytest.ini` `addopts` change: consumed by `make test`, `make coverage`, `run-local-sonar.js` coverage step, and the pre-push hook (`scripts/git-hooks/pre_push.sh`, not read), and by the `COPY ./pytest.ini /app` image layer.
- `.coveragerc` `include`: consumed by `make coverage`, `sonar-local`, and the new `make test-acs` (`--cov` without args reads `include`).
- `sonar-project.properties`: read by `sonar-scanner` and, for `sonar.projectKey` only, by `run-local-sonar.js`.
- `.ai-run/guides/*`: `AGENTS.md` table lists `project-structure.md` and `quality-gates.md`; no edit needed there for an existing guide.

### Architecture and Layers Affected
- Build and packaging (pyproject, `.coveragerc`, Sonar, Dockerfile unchanged), test infrastructure (new pytest config and conftest), data-access client (`clients/postgres.py` public async dispose), dev tooling (Makefile, docker-compose), documentation guides. No API, service or repository layer is touched.

### Integration Points
- `codemie.clients.postgres.PostgresClient`, `codemie.configs.config` (module singleton), `src/external/alembic` (migration runner via `alembic.command.upgrade` and `config.ALEMBIC_INI_PATH`), pytest plugins pytest-env / pytest-asyncio / pytest-cov, psycopg2, asyncpg, docker-compose (`--profile test`), Poetry (`poetry run`), Sonar.

### Patterns and Conventions
- Apache header at top of every `.py`, `.sh`, `.yml`, Makefile; the header text is at `src/codemie/clients/postgres.py:1-12`.
- No code comments policy from the user's memory (`no-code-comments`), tests mock-based in other areas but live-DB here by ticket design; SDLC runs must include tests (smoke test required).
- Makefile style: one target per line group, comments above targets, `poetry run ...` prefix.
- Compose style: top-of-file profile documentation; services use `container_name`; ticket service sets no `container_name`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/architecture/project-structure.md` (to be extended), `.ai-run/guides/quality-gates.md` (to be extended), `.ai-run/guides/testing/testing-patterns.md` (says "Makefile test target runs all tests at `Makefile:27`"; says tests only when asked, overridden here by the SDLC-tests memory), `.ai-run/guides/development/configuration-patterns.md` and `.ai-run/guides/data/database-patterns.md` (not read). `AGENTS.md` conflict rule: current source wins over guides.

### Architectural Decisions
- None found for ACS in-repo (`grep` of `.ai-run/guides/architecture` finds no `acs`). Import rules for `codemie_acs` come only from the ticket. `docs/` ACS design is private per user memory and must not be referenced in guides.

### Derived Conventions
- Guides state commands by Makefile target, with Run / Pass / Fail / Skip-if bullets (`quality-gates.md`); the new gate should follow that shape.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie_acs` and `src/codemie_acs` do not exist. Closest precedents: the live-Postgres files under `tests/codemie/repository/cli_analytics/postgres/` (asyncpg, `live_engine.py`), `tests/external/alembic/test_*_postgres.py` (migration tests on a real server), `tests/codemie/rest_api/models/mcp_rows_pg_support.py`.

### Testing Framework and Patterns
- pytest 8, pytest-asyncio 1.4 (strict mode by default, loop scope function), pytest-env, pytest-mock, pytest-cov (`core=sysmon`), xdist (`-n 3` root). Root conftest hooks: `pytest_addoption` `--skip-enterprise` (:53), `pytest_collection_modifyitems` (:63). No `pytest_runtest_logreport` or `pytest_sessionfinish` hooks anywhere in root conftest.

### Coverage Gaps
- Everything new is untested: conftest logic (skip vs error on `CI`, version gate, stale-database sweep, template/clone lifecycle, dev_server.py decisions) has only the required smoke test; `dev_server.py` has no test in the ticket. Acceptance criteria 3-5 (old server, skip exit code, unreachable in CI) depend on a second server or env manipulation and have no existing harness.

---

## 5. Configuration and Environment

### Environment Variables
- New by the ticket: `ACS_TEST_PG_URL`, `ACS_PG` (make variable), `ACS_TEST_PG_IMAGE`, `ACS_TEST_PG_PORT`, `CI` (read: 1/true/yes).
- Existing and relevant: `ENV`, `PG_URL`, `POSTGRES_HOST/PORT/DB/USER/PASSWORD`, `PG_POOL_SIZE`, `DEFAULT_DB_SCHEMA`, `PG_IAM_AUTH_PROVIDER`, `SPEND_LEDGER_POOL_SIZE`, `TEST_LOCAL_PG_URL` (root tests; must stay untouched), `CLI_ANALYTICS_PG_URL`. `.env.example` exists at the repo root (first lines are a header; no ACS entries; not otherwise read).

### Configuration Files
- `pytest.ini` (root, edit), `pytest-acs.ini` (new, root), `.coveragerc`, `pyproject.toml`, `sonar-project.properties`, `scripts/sonar/run-local-sonar.js`, `docker-compose.yml`, `Makefile`. Alembic ini at `src/external/alembic/alembic.ini` (`sqlalchemy.url = driver://...` placeholder; env.py ignores it online).

### Feature Flags and Deployment Concerns
- No flag. `docker-compose.yml` has no `test` profile today; `postgres-test` is attached to profile `test` only, so plain `docker compose up` stays unchanged. Dockerfile copies all of `src/` and `README.md`, `pytest.ini`; it does not copy `tests/` (compose bind-mounts `./tests` for dev). `.gitleaks.toml` allowlist exists; `POSTGRES_PASSWORD=postgres` and the `postgresql://postgres:postgres@` URL literals appear in new files (no gitleaks rule read).

---

## 6. Risk Indicators

- Speculative: `ENV=acs-test` changes behaviour at the `config.ENV` consumers (logger format, local IdP, persistent user provider, `main.py:1484`); any smoke or later ACS test that imports those paths sees non-local branches.
- `tests/conftest.py` stays out only via `--confcutdir`; root-only autouse fixtures (`isolate_run_reporting_state`, `require_pytest_plugins`) are also out, so ACS tests get no reset of `litellm_context` or reporting sinks.
- Engine-cache reset touches four class dicts across three engine kinds, plus `atexit` re-registration each time `get_engine()` re-creates an engine (`postgres.py:162,200`); with a clone per test, atexit handlers accumulate per test (they pop by pid, so later ones are no-ops).
- The template database must have no open connections: `alembic.command.upgrade` runs `env.py`, which uses `PostgresClient.get_engine()` and `atexit`-registered engines; the sync engine pool and any async engine created during env.py import must be disposed before `CREATE DATABASE ... TEMPLATE`. `alembic_postgresql_enum` patching in `env.py` runs at import (module-level `patch(...).start()`), and env.py is re-executed per `command.upgrade` call.
- `dev_server.py` relies on private `_get_connection_string()`; under `PG_IAM_AUTH_PROVIDER` the URL has no password (ticket: exit 1 in that case). `.env` read at import also means `dev_server.py` runs with developer-specific settings (and `load_dotenv`) before ACS_TEST_PG_URL logic.
- `-n 3` in root addopts plus `--ignore=tests/codemie_acs`: the ignore must also hold for `scripts/sonar/run-local-sonar.js` and `make coverage` (both call `pytest tests/`), and `pytest tests/codemie_acs` directly with the root `pytest.ini` would not be ignored when an explicit path is given (explicit path overrides `--ignore`? not verified).
- Skip counting: `pytest_runtest_logreport` must distinguish `skip` marks from xfail (`report.skipped` is true for both; xfail sets `report.wasxfail`). The ticket specifies that; conftest-level `pytest.skip` for unreachable server in non-CI mode also counts and makes the run exit 1 (AC5).
- `poetry.lock` hash: after editing `pyproject.toml` run `make check-deps`; no dependency version changes are implied.
- Sonar: adding `src/codemie_acs` to `sonar.sources` while `src/codemie_tools` is absent is an existing asymmetry; `sonar.exclusions` and `sonar.tests=tests` mean `tests/codemie_acs` is a Sonar test path. `reportPaths` is read by the scanner, not by `run-local-sonar.js`, so the local script must run a second pytest (`-c pytest-acs.ini`) which needs a database server and a docker/dev PG; the script's current flow has no such step (design decision for the spec: what happens when no server exists).
- Compose port rendering `127.0.0.1::5432` with the variable unset and the `make test-acs` recipe `$(ACS_COMPOSE) port postgres-test 5432` output format (`0.0.0.0:PORT` vs `127.0.0.1:PORT`) are unverified; docker-compose v1 (`docker-compose`, standalone) vs `docker compose` plugin differences matter (user's machine has the standalone binary only, per memory).
- `--wait` on `up -d` needs Compose >= 2.1 and healthcheck; v1 standalone does not support `--wait`.
- Missing docs: no ACS design in-repo; import-rule text must be written from the ticket only.

---

## 7. Summary for Complexity Assessment

The change spans packaging/config (pyproject, `.coveragerc`, Sonar properties, root `pytest.ini`), one new pytest config and conftest with a database-lifecycle fixture set, a helper script, one small public addition to `PostgresClient` (async dispose), a Compose service, two Makefile targets, `run-local-sonar.js` and two guides. About 12 existing files are edited and 6 to 7 created (`src/codemie_acs/__init__.py`, `pytest-acs.ini`, `tests/codemie_acs/{conftest.py,dev_server.py,smoke test}`). No API, service or repository code changes. No migration or schema change.

Technical novelty sits in `tests/codemie_acs/conftest.py`: template-database cloning per test, redirecting module-level singletons (`config.PG_URL`, per-pid engine caches), and managing async engines on the test's loop. The repo has no precedent for template clones or fail-on-skip; its live-DB tests share one server and skip when absent. All referenced mechanics (`alembic.command.upgrade` via `env.py`, `PostgresClient` cache dicts, `Config` env loading) were read and exist as the ticket describes; the one missing piece (async dispose) is called out by the ticket.

Test posture: only the required smoke test, plus behaviour that can only be verified by running against servers of different versions and with `CI` set. Key risks: template connections left open, `ENV=acs-test` non-local branches, Compose variant differences (`--wait`, port output), `--ignore` semantics for explicit paths, and `run-local-sonar.js` needing a database for the second coverage run.

---

## 8. External References

None named by the task. (Ticket EPMCDME-18031 at `https://jiraeu.epam.com/browse/EPMCDME-18031` is the source of `task_context`, quoted in Section 1; it was not fetched, and the CI minor tag for `postgres:17.<minor>` is not in this repository.)
