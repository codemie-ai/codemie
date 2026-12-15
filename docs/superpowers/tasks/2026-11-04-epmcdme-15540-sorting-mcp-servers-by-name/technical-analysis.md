# Technical Research

**Task**: mcp sorting projects pagination
**Generated**: 2026-11-04
**Research path**: codegraph

---

## 1. Original Context

Please implement the backend side of EPMCDME-15540. When creating the plan, please check how projects management endpoints solve sorting, and try to see if you can reuse functions/classes from there before coming up with your own implementation. Please flag all scenarios where implementation needs to diverge from already established patterns.

Ticket body (full text, verbatim, incl. comments) is in: /home/botonddenes/Repos/codemie-dev/codemie/docs/superpowers/tasks/2026-11-04-epmcdme-15540-sorting-mcp-servers-by-name/ticket.local.md — read it first. Key points: Story "[MCP Management] Sorting of MCP Servers by Name". Backend must accept sort params on the API endpoint(s) behind the MCP Servers list (MCP Management page) and sort by Name case-insensitively across the full dataset (consistent across pages). Default ascending by Name; cycle asc → desc → none ("server order"). Only Name column in scope. The ticket names the user management module as reference pattern; the user additionally asks to examine the projects management endpoints' sorting implementation and reuse its functions/classes. Scope of THIS run: backend repo only (this repository, codemie). Frontend is out of scope.

Research focus: (1) the MCP servers/configs list endpoint(s), router, service, repository, models, and how pagination currently works there; (2) how projects management endpoints implement sorting (query params, enums/validation, repository ordering, case-insensitive ordering, defaults, null handling) and what is reusable (shared helpers/classes); (3) how user management implements sorting, for comparison; (4) any divergence the MCP list would force from those patterns (e.g. storage backend, pagination model, response shape, permission filtering, "server order" semantics when no sort given); (5) existing tests covering these endpoints.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: list MCP servers in a predictable order across pages**
- `GET /v1/mcp-configs` — `src/codemie/rest_api/routers/mcp_config.py:146-191` (`list_mcp_configs`). Sync handler, any authenticated user (no `admin_access_only`). Params: `page` (ge=0), `per_page` (1-100, default 20), `category`, `search`, `is_public`, `active_only` (default True). No sort params. Docstring line 167 documents the current order ("usage count, then alphabetically by name").
- `MCPConfigService.list_configs` — `src/codemie/service/mcp_config_service.py:728-799`. Only caller: the router (line 184). Rules:
  - loads **all** matching rows into memory: `MCPConfig.get_all_by_fields(filters)` when any filter is set (default, since `active_only=True` → `is_active=True`), else `list(MCPConfig.get_all())` (line 764). `get_all()` caps at 10 000 rows and orders by `update_date desc` (`src/codemie/rest_api/models/base.py:413-431`).
  - `category` and `search` filtered in Python (lines 767-780); search is case-insensitive substring on name/description.
  - ordering in Python: `all_configs.sort(key=lambda x: (-x.usage_count, x.name))` (line 783) — usage_count desc, then **case-sensitive** name asc. This is the only existing "server order".
  - pagination by list slicing; `total = len(...)` (lines 786-789).
- No repository class exists for MCP configs; persistence goes through `BaseModelWithSQLSupport` classmethods on `MCPConfig` (`src/codemie/rest_api/models/mcp_config.py:196`, table `mcp_configs`, PostgreSQL). `name: str` is non-optional, `index=True` (line 211); composite index `ix_mcp_configs_name_user` (line 260). No functional `lower(name)` index.
- `BaseModelWithSQLSupport.get_all_by_fields(fields, order_by: str | None, order_desc: bool)` — `base.py:491-508`. Already accepts a single-column order (raw column via `get_field_expression`, no `lower()`); 27 callers repo-wide.
- Response: `MCPConfigListResponse{total, configs, page, per_page}` — `mcp_config.py:386-392` (flat, differs from projects' `{data, pagination}`).

**Purpose B: backend name sorting (reference patterns)**
- User management (ticket's named reference):
  - Router `src/codemie/rest_api/routers/user_management_router.py:135-142`: `sort_by: Literal["name"] | None = Query(None)`, `sort_order: Literal["asc","desc"] = Query("asc")`, "ignored without sort_by".
  - Service passthrough `src/codemie/service/user/user_management_service.py:457-490, 660-695`.
  - Repo `src/codemie/repository/user_repository.py:49-51` `_SORT_COLUMN_MAP = {"name": func.lower(func.coalesce(func.nullif(UserDB.name, ""), UserDB.username))}` (case-insensitive, null/empty fallback); `query_users` lines 185-209: explicit sort → `(primary, email asc, id asc)`; no sort_by → name asc (same as explicit asc). SQL ORDER BY + OFFSET/LIMIT; separate `count_users` (line 175-183).
- Projects management (user-requested reference):
  - Router `src/codemie/rest_api/routers/projects/crud.py:253-256`: `sort_by: Optional[Literal["name","created_at"]] = Query(None, "...ignored when search is active")`, `sort_order: Literal["asc","desc"] = Query("asc")`; threaded through `_list_projects_sync` (lines 70-96) → `project_visibility_service.list_visible_projects_paginated` (`src/codemie/service/project/project_visibility_service.py:50-84`) → `application_repository.list_visible_projects_paginated` (`src/codemie/repository/application_repository.py:351-444`).
  - Repo `_SORT_COLUMN_MAP` at `application_repository.py:346-349` = `{"name": Application.name, "created_at": Application.date}` — **raw column, case-sensitive**, no `lower()`. Explicit sort → `(col asc|desc, Application.name asc)` (lines 422-425). No sort_by → `date desc, name asc` (line 437) — a distinct "server order".
  - Count query built separately without ORDER BY (lines 388-405).
- Shared helpers searched for (`_SORT_COLUMN_MAP`, `SortOrder`, `sort_by`, `order_by` helpers): none shared between users and projects. Each repository declares its own private `_SORT_COLUMN_MAP` and inlines the asc/desc ternary. `SortOrder(str, Enum){ASC,DESC}` exists at `src/codemie/rest_api/models/index.py:62` and is used by assistants catalog (`routers/assistant/catalog.py:97`, default DESC), index queries and conversation retrieval — not by users or projects (they use `Literal`).

### Decisions Already in the Code
- MCP list sorts/filters/paginates in Python after a full table read — `mcp_config_service.py:764-789`. Alternative: SQL ORDER BY/OFFSET/LIMIT (users/projects). Reason: none found.
- MCP default order is usage-popularity first — `mcp_config_service.py:783`, documented in router docstring `mcp_config.py:167`. Reason: none recorded beyond docstring.
- Sort param convention (users, projects): `sort_by: Literal[...] | None` default None + `sort_order: Literal["asc","desc"]` default "asc"; `sort_order` ignored without `sort_by`. Assistants catalog uses the `SortOrder` enum instead (default DESC) — two conventions coexist.
- Case-insensitive name sort convention exists only in users (`func.lower(...)`, `user_repository.py:50`); projects sort name case-sensitively (`application_repository.py:347`).
- Tie-breakers: users `email asc, id asc` (stay asc on desc); projects `name asc`.
- Default when no sort_by: users = name asc (no distinct "unsorted" state); projects = `date desc, name asc` (distinct server order).

### Task Statements Checked Against the Code
- "Backend must accept sort params on the endpoint(s) behind the MCP Servers list" — holds: one list endpoint, `GET /v1/mcp-configs`, no sort params today.
- "Sort ... across the full dataset (consistent across pages)" — holds structurally: the current implementation already sorts the full filtered set before slicing (`mcp_config_service.py:783-789`).
- "Default ascending by Name" — contradicted by current behaviour: default is `usage_count desc, name asc` (case-sensitive) (`mcp_config_service.py:783`).
- "cycle asc → desc → none ('server order')" — the only existing server order is usage_count-then-name; the users reference has no distinct "none" (no sort_by = name asc, `user_repository.py:207-208`); projects has one (date desc). Ticket text is self-inconsistent: Scenario 3 says the frontend *sends* a param for server order and Scenario 4 says *removing* it returns asc, while AC 3 says removing it returns server order (ticket.local.md lines 45-46 vs 58).
- "user management module ... serves as the reference pattern" — holds (`user_management_router.py:135-142`, `user_repository.py:49-209`).
- "reuse functions/classes from projects management" — no reusable public helper exists; the projects mechanism is a private class attribute + inline ternary on `ApplicationRepository`, bound to `Application` columns and case-sensitive.
- "Only Name column in scope" — holds; `MCPConfig.name` is non-null `str`, so the users' `coalesce/nullif` fallback has no MCP equivalent.
- "Frontend out of scope"; frontend `mcpStore.configs` shared with assistant MCP toolkit (ticket comment 1) — unverified: frontend not in this repo.

### Consumers of Changed Contracts
- `MCPConfigService.list_configs` — only caller `routers/mcp_config.py:184`. No tests call it (searched `list_configs` in `tests/`).
- `GET /v1/mcp-configs` query contract/default order — in-repo consumers: OpenAPI snapshot `tests/codemie/rest_api/router_guards/baselines/openapi.json:69802` (asserted by `test_openapi_snapshot.py:34`; regenerated manually via `regenerate_baselines.py`). External consumers (frontend MCP Management page and assistant MCP toolkit picker) — not in this repo; any change to the default order reaches them too.
- `BaseModelWithSQLSupport.get_all_by_fields` / `get_all` — 27 / 8 callers; only relevant if their signatures change.

### Architecture and Layers Affected
- API: `rest_api/routers/mcp_config.py` (`list_mcp_configs`).
- Service: `service/mcp_config_service.py` (`list_configs`).
- Model/persistence: `rest_api/models/mcp_config.py` (`MCPConfig`, `MCPConfigListResponse`); `rest_api/models/base.py` active-record helpers. No repository layer for MCP configs.

### Integration Points
- PostgreSQL `mcp_configs` via `PostgresClient.get_engine()` (`base.py:388`). No Elasticsearch involvement for the catalog list.

### Patterns and Conventions
- Literal-typed sort query params with defaults as above; `_SORT_COLUMN_MAP` class dict in repositories; stable tie-breakers; count query separated from ordered data query (users/projects).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` has no content on sorting (grep for `sort_by|sort_order|order_by` returned nothing). Relevant generic guides: `api/endpoint-conventions.md`, `data/repository-patterns.md`, `data/database-optimization.md` (pagination), `testing/testing-patterns.md`.

### Architectural Decisions
- Projects repo docstring "Code Review R1/R2/R4" (`application_repository.py:368-373`) records: count without ORDER BY, deterministic ordering for stable pagination, search relevance precedence.
- Users: EPMCDME-16070 / EPMCDME-16133 (test module docstring `tests/codemie/repository/test_user_repository_sort.py:15`).

### Derived Conventions
- Projects docstring and Query description say `sort_by` is ignored when search is active, but the code checks `sort_by` first (`application_repository.py:422` before `elif search` at 426) — docs and code disagree.

---

## 4. Testing Landscape

### Existing Coverage
- MCP list: **none** (no router or service test for `list_mcp_configs`/`list_configs`). Other MCP router tests: `tests/codemie/rest_api/routers/test_mcp_config.py` (clone), `test_mcp_config_test_endpoint.py` (test endpoint) — both use httpx `AsyncClient` with patched service.
- Users sorting: `tests/codemie/repository/test_user_repository_sort.py` (compiles ORDER BY to postgres SQL with `literal_binds` and asserts clause), `tests/codemie/rest_api/routers/test_user_management_router_sort.py`, plus pagination/crud router tests.
- Projects sorting: `tests/codemie/rest_api/routers/test_projects_router.py`, `test_projects_router_auditor.py`; repo pagination `tests/codemie/repository/test_application_repository_pagination.py`; service `tests/codemie/service/project/test_project_visibility_service.py`.
- OpenAPI contract: `tests/codemie/rest_api/router_guards/test_openapi_snapshot.py`.

### Testing Framework and Patterns
pytest (async via httpx AsyncClient), `unittest.mock` patching of service classmethods; SQL-compilation assertions for ORDER BY (users).

### Coverage Gaps
- `MCPConfigService.list_configs` filtering, ordering and pagination are entirely untested.

---

## 5. Configuration and Environment

### Environment Variables
None found for MCP catalog listing. (`ENABLE_USER_MANAGEMENT` gates users/projects endpoints, not MCP.)

### Configuration Files
None relevant.

### Feature Flags and Deployment Concerns
None found. `MCP_AUTH_ENABLED` only affects response warnings in `_to_response` (`mcp_config_service.py:895`).

---

## 6. Risk Indicators

- MCP list storage/paging model diverges from both references: in-memory sort + slice after full read (`mcp_config_service.py:764-789`) vs SQL ORDER BY/OFFSET/LIMIT; `get_all()` path caps at 10 000 rows.
- No reusable sort helper in projects (`application_repository.py:346-349`, private, Application-bound, case-sensitive) — projects' name sort does not meet the case-insensitive AC; users' `func.lower` map is the only case-insensitive precedent.
- Current case-sensitive Python sort (`x.name`) would order "Zeta" before "alpha" — conflicts with AC 5 if left in any path.
- "Server order" semantics undefined: existing default is usage_count desc (`mcp_config_service.py:783`); users reference has no unsorted state; ticket scenarios 3/4 contradict AC 3. Keeps the usage-count mechanism in place if "none" maps to current order (see Task Statements).
- Default order change on a shared endpoint (`GET /v1/mcp-configs`, any authenticated user) reaches consumers outside this repo (assistant MCP picker); router docstring line 167 documents current order.
- Two sort-param conventions coexist (`Literal` in users/projects vs `SortOrder` enum in assistants/index/conversations).
- OpenAPI snapshot baseline must be regenerated on any query-param change (`router_guards/baselines/openapi.json:69802`).
- Zero existing tests for the list path.
- Projects docs/code disagreement on search vs sort_by precedence (`application_repository.py:371` vs 422) — relevant if MCP `search` interacts with sort.
- Speculative: Python `str.lower()`/`casefold()` and PostgreSQL `lower()` with collation can order special characters differently; which side sorts determines AC 5 behaviour.

---

## 7. Summary for Complexity Assessment

The change surface is one endpoint (`GET /v1/mcp-configs`, `rest_api/routers/mcp_config.py:146`) and one service method (`MCPConfigService.list_configs`, `service/mcp_config_service.py:728`), on the API and service layers, with the `MCPConfig` active-record model underneath; there is no MCP repository class. The only in-repo consumers are the router itself and the OpenAPI snapshot baseline. Unlike users and projects, the MCP list loads all filtered rows, filters `category`/`search` in Python, sorts with `(-usage_count, name)` (case-sensitive) and paginates by slicing — so it already sorts across the full dataset, but its default is popularity-first, not name-ascending.

Reference patterns: user management (ticket's reference) uses `sort_by: Literal["name"] | None` + `sort_order: Literal["asc","desc"]="asc"`, a case-insensitive `func.lower(...)` `_SORT_COLUMN_MAP`, stable tie-breakers, and name-asc when no sort is given. Projects management uses the same param shape but a raw, case-sensitive `Application.name` column and a `date desc` default; its sort logic is a private class attribute plus inline ternary on `ApplicationRepository`, so there is no shared function or class to import. Divergences to flag: in-memory vs SQL ordering, flat `MCPConfigListResponse` vs `{data, pagination}`, case-insensitivity absent in projects, and the undefined/contradictory "server order" third state (ticket scenarios vs AC 3; existing usage-count order vs users' no-unsorted-state).

Test posture is weak: no test covers `list_configs` or the list route; the users repo has a SQL-compilation ORDER BY test template that can serve as precedent. Technical novelty is low; risk centres on the semantic ambiguity of "none/server order", the default-order change for external consumers of a shared endpoint, and case-insensitive ordering of special characters.

---

## 8. External References

- `/home/botonddenes/Repos/codemie-dev/codemie/docs/superpowers/tasks/2026-11-04-epmcdme-15540-sorting-mcp-servers-by-name/ticket.local.md` — resolved. Facts used:
  - Scenarios 1-5 (lines 43-47): load → asc by Name; click → desc; click again → "frontend sends the updated sort parameter and the backend returns the full dataset in server order"; click again → "frontend removes the sort parameter and the backend returns ... ascending"; paging keeps sort across full dataset.
  - AC (lines 56-61): default asc by Name; click → desc; click → "frontend removes the sort parameter and the list returns in server order"; unsorted → click → asc; mixed casing/special characters → case-insensitive alphabetical, no errors; consistent across pages.
  - Out of scope: Categories Management page; any column other than Name.
  - Comment 2: cycle asc → desc → none, default none; Comment 3/4: default changed to "Sort by alphabet"/ascending. Comment 5 (4 Nov): "we need to sort on BE side, please check user management for example."

## Facts Added by Review

Researched for the names the spec relies on, after the analysis above was written. Read like the facts layer; where a line here contradicts one above, this one was read later.

- `escape_like_wildcards(text)`: `src/codemie/core/db_utils.py:22-76`. It is the only function in that module. It returns empty/falsy input unchanged (`:65-66`). Otherwise it escapes `\` first, then `%`, then `_`, each prefixed with `\` (`:70-74`). It does not add the surrounding `%...%` and does not lower-case. Callers must pass `escape="\\"` to `ilike` (SQLAlchemy) or write `ESCAPE '\'` (raw SQL) themselves. It is not on the MCP list path today: `mcp_config_service.py` does not import it, and MCP search is done in Python (spec "Current behaviour").
- `repository/user_repository.py:617` (async active-user search) and `:638` (`_apply_filters`)
- `repository/application_repository.py:91`: `_apply_search_filters`, the projects list. It is used at `:119`, `:390` (count) and `:409` (data), over `coalesce(display_name,name)`, `name` and `description`, all with `escape="\\"`.
- `core/models.py:424`: Application name search
- `repository/cost_center_repository.py:75`
- `rest_api/models/conversation.py:978` and `rest_api/models/conversation_folder.py:140`: raw `text()` SQL whose term is lower-cased before escaping
- `service/filter/compose_filter_functions.py:53,60`: `compose_wildcard_filter` / `compose_multi_field_wildcard_filter`, used by `service/filter/filter_services.py` (IndexInfo, Workflow, Settings and Assistant filters)
- A second, private escaper with identical replace order: `_escape_like(term)`, `src/codemie/repository/cli_analytics/postgres/reader.py:110-112`. It has one consumer, `get_session_page` (`:897`), which strips and lower-cases the term, wraps it in `%...%`, and uses raw SQL `ILIKE $search::text ESCAPE '\'` (`:893-895`). It also returns `(0, [])` for a search containing `\x00`, because PostgreSQL text cannot hold NUL (`:886-887`). No `src` caller of `escape_like_wildcards` has a NUL guard.
- `UserRepository._apply_filters(query, search, filters)` is a `@staticmethod` at `src/codemie/repository/user_repository.py:632-689`.
- Callers: `count_users` (`:182`, `select(func.count()).select_from(query.subquery())`) and `query_users` (`:202`, then `ORDER BY ... OFFSET page*per_page LIMIT per_page`, `:203-209`). Both are called from `service/user/user_management_service.py:488-489`.
- Tests: `tests/codemie/repository/test_user_repository_list_with_projects.py:353-471` and `tests/codemie/rest_api/routers/test_user_management_router_auditor.py:191-240` (both inspect the SQLAlchemy statement). `tests/codemie/repository/test_user_repository.py:102-259` runs the search with `%`, `_` and `%admin%` against a `MagicMock(spec=Session)` (`:40-43`), so literal matching is not checked against a database there.
- Same purpose elsewhere: `ApplicationRepository._apply_search_filters` is applied separately to the count and data statements (`application_repository.py:390,409`). A nested `_apply_filters(stmt)` closure in `repository/skill_event_repository.py:157-187` wraps the count and page statements.
- `tests/codemie/repository/cli_analytics/postgres/` has 39 test files and no `conftest.py`. 17 of them (the `test_live_*` files, `test_reader_live_*`, `test_rollups_request_pairing_pg.py`) gate on `TEST_LOCAL_PG_URL`. The pattern in `test_live_session_page.py:49-80`:
- A main-DB precedent with the same env gate exists outside that directory: `tests/codemie/service/project/test_live_registration_lifecycle.py:35-68`.
- Convention: search uses `escape_like_wildcards(term)` with `f"%{escaped}%"` and `.ilike(..., escape="\\")`. It shows at `user_repository.py:638-645`, `application_repository.py:91-99`, `cost_center_repository.py:75-76` and `compose_filter_functions.py:53-54`. The alternative, a private copy, exists once (`cli_analytics/postgres/reader.py:110`, raw-SQL path). Recorded reason: none found.
- Users share one filter function between count and page (`user_repository.py:182,202`). Projects apply the search filter twice, once per statement (`application_repository.py:390,409`).
- "`core/db_utils.py:22`": **holds**.
- "use `escape_like_wildcards` with `ilike(pattern, escape="\\")` ... as `UserRepository._apply_filters` does (`user_repository.py:633-644`)": **holds**. The `ilike` block spans `:637-646`.
- "`%`, `_`, `\` match literally, as Python `in` does today": **holds** for the escaper (it escapes all three). Its database check runs on SQLite only (`test_db_utils.py:147`). No test in reach checks it on PostgreSQL for an ORM caller.
- "one test runs against a real PostgreSQL and is skipped when none is reachable (as the tests under `tests/codemie/repository/cli_analytics/postgres/` do)": the skip mechanism **holds** (`test_live_session_page.py:49-50,79-80`). The engine, driver and schema setup of those tests are for the analytics database (asyncpg, `AnalyticsPgEngine`), not the main SQLModel database that holds `mcp_configs`. The main-DB form of the same gate is `tests/codemie/service/project/test_live_registration_lifecycle.py`.
