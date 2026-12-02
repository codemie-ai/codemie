# Technical Research

**Task**: architecture tests AST import rules codemie_acs ACS tests/architecture set_config SET LOCAL enterprise mcp_auth SAML clients/postgres.py
**Generated**: 2026-12-01
**Research path**: filesystem

---

## 1. Original Context

Update Jira EPMCDME-18032 ([G0] Architecture import test: only ACS code touches ACS data, codemie) to match ACS design part G0.2 and spine AD-2 (docs/ACS-Design/initiative-barracuda/architecture-barracuda/architecture-barracuda.md AD-1, AD-2, Consistency Conventions). Requirement: add an AST test to tests/architecture/ that enforces: (1) only codemie_acs/service and codemie_acs/repository import codemie_acs/models.py, use acs_* tables or call acs_* SQL functions; (2) only clients/postgres.py and codemie_acs/repository set an acs.* setting (set_config or SET LOCAL); other settings such as repository/cli_analytics are not checked; (3) package rule 1: a module of codemie imports only codemie_acs/api.py and codemie_acs/bootstrap.py (tests may also import codemie_acs/testing.py); (4) package rule 2: inside codemie_acs only codemie_acs/legacy imports feature modules of codemie; other codemie_acs modules import only an allow-list of shared codemie modules held in the test (configuration, clients/postgres.py, exceptions, User model, logger); codemie_acs/legacy does not import codemie_acs/models.py; ACS routers and codemie_acs/rest_api/security.py import only codemie_acs/rest_api/schemas.py and the facade; (5) string literal check over src/ (not tests/) for 'acs_' or 'acs.' — allowed in src/codemie_acs/**, src/external/alembic/versions, and clients/postgres.py for acs.* setting names; (6) ignore the SAML 'acs' (assertion consumer service) names in src/codemie/enterprise/mcp_auth. The package src/codemie_acs does not exist yet on main (added empty by part G0.1). Verify: in CI a module of service/assistant fails when it imports codemie_acs/models.py or codemie_acs/service, sets an acs.* setting, or holds an acs_ string literal; a codemie_acs/service module that imports a codemie feature module fails; today's SAML code passes.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A — keep a boundary between modules enforced in CI by an AST test**
- `tests/architecture/test_routing_meta_isolation.py` — the only file in `tests/architecture/` (plus `__init__.py`; no `conftest.py`, no markers). `_SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "codemie"` (:47); `ast.parse` + `ast.walk` over `_SRC_ROOT.rglob("*.py")`; collects only `ast.ImportFrom` alias names (:54-60) — docstring states `import module` + dotted access "doesn't appear" in internal imports; `@pytest.mark.parametrize` over a `dict[name, owner Path]` (:63); assertion message lists offenders as repo-relative paths (:68-76). Long module docstring states the invariant and what is deliberately not guarded. Scans only `src/codemie`, not `src/codemie_tools` or `src/external`.
- `tests/codemie/repository/cli_analytics/test_layering.py:24-47` — layer rule "repository never imports service": handles both `ast.Import` (name prefix) and `ast.ImportFrom` with `level == 0` (module prefix); offenders as `path:lineno`; `assert modules` guards against an empty scan. Relative imports (`level > 0`) are skipped.
- Other AST scanners exist in tests (e.g. `tests/codemie/repository/cli_analytics/postgres/test_reader_scope_guard.py`, `tests/codemie/service/activity/test_activity_emit_sites.py`); none scans string literals for a prefix.
- None of these tests feed synthetic source (tmp_path / inline code) to the checker; all scan the real tree only.

**Purpose B — ACS data access, ACS settings, `codemie_acs` imports**
- None found. `src/codemie_acs` does not exist; `codemie_acs` occurs in no `.py` file in `src/` or `tests/`, nor in `pyproject.toml`, `pytest.ini`, `Makefile`, `sonar-project.properties`, `.ai-run/guides/`. `pyproject.toml:16` packages = `codemie`, `codemie_tools` only.
- `src/codemie/clients/postgres.py` (457 lines) imports only `codemie.configs.config` from codemie (:30); contains no `acs` text, no `set_config`, no `SET LOCAL`; holds `PostgresClient` (:92), `get_session` (:371), `transactional_session` (:395), `get_async_session` (:426).

**Shared allow-list candidates (exact module paths)**
- Configuration: `codemie.configs.config` (`config`, `Config`) — usually imported via package `codemie.configs` (`__init__.py` re-exports `config, Config, customer_config, logger, llm_config, mcp_commands_config`).
- Logger: `codemie.configs.logger` (236 lines), same re-export through `codemie.configs`.
- Postgres client: `codemie.clients.postgres`.
- Exceptions: `codemie.core.exceptions` (`ExtendedHTTPException` :44, `NotFoundException` :36, `ValidationException` :20). Sibling `codemie.core.errors` holds Pydantic error models (`BaseError` :58), `codemie.core.error_constants` exists.
- User model: `codemie.rest_api.security.user` (`class User(BaseModel)` :105, `UserContext` :208) — request identity; it itself imports `codemie.core.models`, `codemie.core.constants`, `codemie.rest_api.security.permissions`. Table model is a different module: `codemie.rest_api.models.user_management.UserDB` :39.

**`acs_` / `acs.` string literals in src/ today (AST scan of every `ast.Constant` str, incl. docstrings and f-string parts; case-sensitive and case-insensitive gave the same result)**
- `src/codemie`: 1 literal — `src/codemie/enterprise/mcp_auth/_initiate.py:438`, f-string part `"acs_url="` inside a `logger.info(...)` (constant reported at :437 by the AST of the implicit concatenation).
- `src/codemie_tools` (316 files): 0. `src/external` (257 files, incl. both alembic trees): 0.
- No false-positive words (`facs_`, `macs.`, `tracs_`, URLs) exist anywhere in `src/**/*.py`; `rg "acs[_.]"` over `src` hits only `enterprise/mcp_auth`.
- `tests/` (not scanned by the rule): 9 literals, all in `tests/enterprise/mcp_auth/` (`acs_url`, `build_saml_acs_url`, `_consume_saml_acs_response` as patch targets/kwargs).

**SAML names in `src/codemie/enterprise/mcp_auth` — identifiers vs literals**
- Identifiers: `build_saml_acs_url` (`_uri.py:105`, re-exported `dependencies.py:134`), local `acs_url` (`_uri.py:106`, `_initiate.py:388,416,492`, `_saml_callback.py:159,176,259,273`), `_consume_saml_acs_response` (`_saml_callback.py:154`, `dependencies.py:297`), `_handle_saml_acs_exception` (`_saml_callback.py:197`, `dependencies.py:300`), `saml_acs` / `saml_acs_enabled` (`router.py:446`), lazy import `from codemie_enterprise.mcp_auth import consume_saml_acs_response` (`_saml_callback.py:163`), constant name `_SAML_ACS_PATH` (`_constants.py:44`).
- Literals without `acs_`/`acs.`: `"/saml/acs"` (`router.py:434,443`), `"/v1/mcp-auth/saml/acs"` (`_constants.py:44`), `"ACS URL"` (`_uri.py:109`), `"...SAML ACS handling."` (`_saml_callback.py:65,168`).
- Only literal match: `"acs_url="` (above).

**`set_config` / `SET LOCAL` in src/ today (none name an `acs.*` setting)**
- `src/codemie/repository/spend_logs_repository.py:1345` — `text("SELECT set_config('statement_timeout', :ms, true)")`.
- `src/codemie/repository/cli_analytics/postgres/session_activity.py:118` — f-string `SET LOCAL statement_timeout`; `session_sort_keys.py:519` — f-string `SET LOCAL lock_timeout`.
- `src/external/alembic/versions/` — `2394f0863c6a…:39`, `b4c8e1f2a9d3…:147`, `40ad17194c0d…:30-31,44-45`, `b4e17194c0de…:31-32,49-50` (`lock_timeout`, `statement_timeout`).
- `src/external/alembic_cli_analytics/versions/` — ~20 `SET LOCAL lock_timeout` f-strings (a1c1a0000011…0022).
- `src/codemie/service/model_provider_readiness.py:85-86` — `botocore_session.set_config_variable(...)` (name collision, not SQL).

### Decisions Already in the Code
- Import style: absolute `from codemie.x import y` dominates; 70 files in `src/codemie` use relative `from .x import`; 5 use `import codemie.… [as …]`; lazy in-function imports exist (e.g. `_saml_callback.py:163`). Existing guard tests choose ImportFrom-only (`test_routing_meta_isolation.py:54-60`) or Import + absolute ImportFrom (`test_layering.py:24-30`).
- Dynamic imports by string: `importlib.import_module(...)` in `core/ability.py:71`, `service/permission/share_link_types.py:67`, `service/permission/named_grant_types.py:107`, `workflows/workflow.py:724,729`, `enterprise/mcp_auth/_uri.py:116`, others. A literal `"codemie_acs.<x>"` contains `acs.`; a bare `"codemie_acs"` contains neither `acs_` nor `acs.`.
- SQL function calls through SQLAlchemy `func.<name>(...)` are attribute access, not literals (26 distinct names used today, e.g. `func.clock_timestamp` ×21; none `acs_*`).
- Spine conventions that put `acs_`/`acs.` text into code (`architecture-barracuda.md:833-846`): tables `acs_<noun>`, functions `acs_<verb>_<noun>`, triggers `acs_<table>_<purpose>`, settings `acs.actor_id|subject_id|correlation_id|channel|reason|origin|epoch|gap_rule`, log lines `acs_<event>: key=value, domain=acs`, config prefix `ACS_`, `acs_code` in error `details`.

### Task Statements Checked Against the Code
- "src/codemie_acs does not exist yet on main (added empty by G0.1)" — holds (absent on this branch and `pyproject.toml:16`). G0.toml entries 1–5 carry `merged_into = "G0.26"`.
- "today's SAML code passes" — holds only with an exemption: one literal (`_initiate.py:438` `"acs_url="`) matches `acs_`; all other SAML names are identifiers.
- "other settings such as repository/cli_analytics are not checked" — holds: every current `set_config`/`SET LOCAL` names `statement_timeout`, `lock_timeout` or (tests) `search_path`.
- "tests may also import codemie_acs/testing.py" — test-seam spec §6 (`spec-barracuda/test-seam.md:109-116`) plans a separate `tests/architecture/test_acs_test_seam.py` that fails when a `src/` module imports `codemie_acs.testing`; same rule, second owner.
- "allowed in src/external/alembic/versions" — holds as a path; `src/external/alembic_cli_analytics/versions` and `src/external/alembic/env.py` are other paths.
- Verify "a module of service/assistant fails…" — `src/codemie/service/assistant/` exists; no module in it violates today, so a real-tree scan cannot show the failure.

### Consumers of Changed Contracts
- None found: the task adds a test file and changes no shared code. Searched `codemie_acs`, `acs_`, `acs.`, `set_config`, `SET LOCAL` across `src/`, `tests/`, config files.

### Architecture and Layers Affected
- Test layer only: `tests/architecture/`. Rules reference `src/codemie` (all layers), `src/codemie_acs` (future: `api.py`, `bootstrap.py`, `testing.py`, `models.py`, `rest_api/{security.py,schemas.py,routers/}`, `service/`, `legacy/`, `repository/`), `src/external/alembic/versions`.

### Integration Points
- `tests/conftest.py` (root) applies to the test; it mocks the engine for the session (test-seam §1 cites `:95-110`) and auto-marks only `tests/enterprise/` as `enterprise` (:63-74).

### Patterns and Conventions
- See Purpose A. Apache header + module docstring explaining the invariant; `from __future__ import annotations`; path-relative offender lists in assertion messages.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/` has no mention of `tests/architecture` or import-rule tests. `.ai-run/guides/architecture/project-structure.md` names `codemie` and `codemie_tools` only; G0.1 adds the AD-2 package rules there.
- Spine `architecture-barracuda.md:26-41` (layer table), `:105-128` (allowed import graph: `bootstrap` gives legacy to the facade, so `codemie_acs/service` does not import `codemie_acs/legacy`), `:132-150` (AD-1, AD-2), `:829-846` (Consistency Conventions), `:954-972` (source tree: `tests/architecture/` and `tests/codemie_acs/`).

### Architectural Decisions
- AD-2 text (`:146-150`) and part G0.2 (`story-g0-acs-ci-target-…md:59-73`, `G0.toml` entry 2): "A change of this list is a change of the test"; first allow-list = configuration, `clients/postgres.py`, exceptions, `User` model, logger.
- Consistency Conventions `:833`: "The prefix `acs` also names the SAML assertion consumer service in `enterprise/mcp_auth`. The AD-2 test ignores those names."

### Derived Conventions
- Architecture tests scan source with `ast`, run inside the normal suite, carry no marker.

---

## 4. Testing Landscape

### Existing Coverage
- No test covers ACS imports, `acs_` literals or `acs.*` settings.
- ACS tests location: `tests/codemie_acs/` (spine `:971`, test-seam §1: a test of an ACS route, `codemie_acs/service|legacy|repository` "goes in `tests/codemie_acs/`", own pytest configuration on PostgreSQL; root `pytest.ini` gets `--ignore=tests/codemie_acs` in G0.1). `tests/codemie/` mirrors `src/codemie/`. Neither `tests/codemie_acs/` nor the ignore exists yet.

### Testing Framework and Patterns
- pytest ^8.3.1, pytest-xdist, pytest-env, pytest-mock. `pytest.ini`: `testpaths = tests`, `pythonpath = src`, `addopts = --import-mode=importlib -n 3`, env `ENV=local`; markers `enterprise`, `performance`. `make test` = `poetry run pytest tests/`; `tests/architecture/` runs in that root run with no special selection.
- Runtime Python per `pyproject.toml:19` is `>=3.12,<3.14`.

### Coverage Gaps
- No existing checker accepts synthetic source; no negative-case fixtures exist for import guards.

---

## 5. Configuration and Environment

### Environment Variables
- None used by the guard tests.

### Configuration Files
- `pytest.ini` (above); `pyproject.toml:16` packages; `sonar-project.properties` and Ruff settings have no `codemie_acs` entries (G0.1 adds them).

### Feature Flags and Deployment Concerns
- None. The repository has no pipeline config; CI is external.

---

## 6. Risk Indicators

- Speculative: a scan of the real tree passes vacuously today (no `src/codemie_acs`, no violation in `service/assistant`); the Verify criteria ("fails when…") need the checker exercised on synthetic modules, a pattern no existing architecture test has.
- Speculative: an empty-scan guard like `test_layering.py`'s `assert modules` fails while `src/codemie_acs` is absent or empty (G0.1 ordering).
- SAML exemption shape: the only current literal hit is `"acs_url="` (`_initiate.py:438`); a whole-directory exemption of `enterprise/mcp_auth` also exempts any future ACS literal there, a name-based exemption must cover `acs_url`.
- Import-form coverage: relative imports (70 files), `import x as y`, lazy imports and `importlib.import_module` strings exist; `from codemie_acs import models` names the submodule in `alias.name`, not `node.module`.
- Allow-list granularity: config and logger are mostly imported via package `codemie.configs`, whose `__init__` also pulls `customer_config`, `llm_config`, `mcp_commands_config`; "User model" maps to `codemie.rest_api.security.user` (request `User`), not `user_management.UserDB`.
- Literal rule reach: any `src/codemie` docstring, log line or patch string containing `codemie_acs.api`/`codemie_acs.bootstrap` matches `acs.`; ACS log convention `acs_<event>:` from a codemie check site would also match.
- `acs_*` SQL functions called via `func.acs_x(...)` are attributes, not literals; parameterised `set_config(:name, …)` hides the setting name except through its bound literal.
- Overlap: planned `tests/architecture/test_acs_test_seam.py` (test-seam §6) also asserts "no `src/` module imports `codemie_acs.testing`".
- G0.3 (codemie-enterprise CI) reuses this test; `codemie_enterprise.mcp_auth` has SAML names too (`consume_saml_acs_response`).

---

## 7. Summary for Complexity Assessment

The change sits in the test layer only: one new module under `tests/architecture/`, next to the single existing guard `test_routing_meta_isolation.py`, which runs in the root `pytest tests/` run (`-n 3`, importlib mode, no marker, no conftest). Its rules read `src/codemie`, the not-yet-created `src/codemie_acs`, and `src/external/alembic/versions`. No production code, config or migration changes are implied by the task; G0.1 owns the package, `pyproject.toml`, Sonar/Ruff and the `tests/codemie_acs` ignore.

The technique is established (two in-repo AST import guards), but this test combines five rule families (models/tables/functions ownership, `acs.*` setting writers, two package rules with a held allow-list, a string-literal scan with path exemptions, a SAML exemption). Today the tree is clean apart from one SAML literal (`enterprise/mcp_auth/_initiate.py:438` `"acs_url="`); no false-positive words exist in `src/`, and every current `set_config`/`SET LOCAL` targets `statement_timeout`/`lock_timeout`.

Key risks: a real-tree scan cannot demonstrate the Verify failures because no ACS code exists; import-form coverage (relative, lazy, `from pkg import submodule`, `importlib` strings); allow-list module granularity (`codemie.configs` package vs submodules, which `User`); and the literal rule catching legitimate `codemie_acs.api` mentions inside `src/codemie`.

---

## 8. External References

- `docs/ACS-Design/initiative-barracuda/architecture-barracuda/architecture-barracuda.md` (in-repo, resolved): AD-1 `:132-140`, AD-2 `:142-150` (quoted rules match task items 1–5; "It examines no `set_config` or `SET LOCAL` call of a different setting, for example the calls in `repository/cli_analytics`"), Consistency Conventions `:829-846` (SAML `acs` ignore at `:833`; setting names at `:835`).
- `docs/ACS-Design/initiative-barracuda/epic-g0-platform-baseline/story-g0-acs-ci-target-ad-2-import-tests-switch-removal-and-the-l2.md:59-73` and `initiative-barracuda-ticket-parts/G0.toml` entry 2 (resolved): part G0.2 text and Verify; risk "low… main has no ACS code, thus the test only stops subsequent errors"; owner Development team. G0.3 (`:75-90`) reruns the test in codemie-enterprise.
- `docs/ACS-Design/initiative-barracuda/spec-barracuda/test-seam.md` §1, §6 (resolved): ACS tests in `tests/codemie_acs/`; separate `test_acs_test_seam.py` guard.
- Jira EPMCDME-18032: not readable from the filesystem; no local mapping of that key (ticket-index lists the combined story as G0.26).
