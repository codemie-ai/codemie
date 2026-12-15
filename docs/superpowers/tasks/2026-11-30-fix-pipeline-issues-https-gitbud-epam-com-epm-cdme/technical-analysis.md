# Technical Research

**Task**: mcp-config ruff PLR0913 B008
**Generated**: 2026-11-30
**Research path**: filesystem

---

## 1. Original Context

Fix the failing CI pipeline of GitLab MR 4769 (branch EPMCDME-15540_sorting-mcp-servers-by-name, "Sort MCP servers by name", GET /v1/mcp-configs with sort_by/sort_order). The pipeline `build` task fails on the strict ruff check (scripts/check_ruff_changed.py, rules C901,B,SIM,PL,RET,ARG,PTH,UP,S) with 4 new issues in MR-changed files:
- src/codemie/repository/mcp_config_repository.py:68:9 PLR0913 Too many arguments (6 > 5)
- src/codemie/rest_api/routers/mcp_config.py:154:5 PLR0913 Too many arguments (9 > 5)
- src/codemie/rest_api/routers/mcp_config.py:162:39 B008 Do not perform function call `Query` in argument defaults
- src/codemie/service/mcp_config_service.py:727:9 PLR0913 Too many arguments (8 > 5)
Fix hint from the tool: change the code, or add `# noqa: <rule>  # <reason>` at the end of that line if the rule does not fit. Behavior of the endpoint must not change. Only these 4 issues are in scope (25 pre-existing issues are not counted).

(Also asked: research how other routers/repos/services handle PLR0913 and B008 (noqa usage, Annotated Query patterns, parameter objects), and how the 3 flagged functions are called and tested.)

---

## 2. Codebase Findings

### Existing Implementations

Purpose: satisfy the strict ruff gate on the 4 flagged lines without changing endpoint behavior.

- `src/codemie/repository/mcp_config_repository.py:68` `MCPConfigRepository.query_configs(self, session, filters, page=0, per_page=20, *, sort_by=None, sort_order="asc")` counts 6 with self (7 incl. keyword-only; ruff reports 6 > 5). Already takes `filters: MCPConfigListFilters` (a parameter object, `rest_api/models/mcp_config.py:400`, fields category/search/is_public/active_only). Only caller: `mcp_config_service.py:767` (positional session, filters, page, per_page; keyword sort_by, sort_order).
- `src/codemie/service/mcp_config_service.py:727` `MCPConfigService.list_configs(cls, page, per_page, category, search, is_public, active_only, sort_by, sort_order)`. Builds `MCPConfigListFilters` from 4 of the arguments, then calls count_configs and query_configs. Only caller: router `mcp_config.py:191` (all keyword args). Tests call it as `MCPConfigService.list_configs(**kwargs)`.
- `src/codemie/rest_api/routers/mcp_config.py:154` `list_mcp_configs(user=Depends(authenticate), page, per_page, category, search, is_public, active_only, sort_by, sort_order)`. Each param is `= Query(...)`. B008 is flagged only at line 162 (`sort_by: MCPConfigSortBy | None = Query(None, ...)`). The other `Query(...)` defaults and `Depends(authenticate)` in this file are not flagged (the tool reports only issues new to the MR diff; the pre-existing lines are likely in the 25 pre-existing issues or baseline-matched). Route has response_model, summary and description decorators.
- Other touched code: `MCPConfigSortBy` (models/mcp_config.py), `MCPConfigListFilters` dataclass.

### Decisions Already in the Code

- Repo-wide pyproject `[tool.ruff.lint]` selects E,F,B,N,C4,G,T20,RSE,SIM,C,W,PERF,ISC and ignores B008 (pyproject.toml:245). Strict gate (`scripts/check_ruff_changed.py`) re-selects B,PL,... on changed files only, with the rest of the config. B008 is in the base `ignore` list, but the strict gate's `--select` still flagged it, so the ignore does not suppress it there.
- Convention for PLR0913 on flat query-param signatures: inline `# noqa: PLR0913 - <reason>` on the `def` line. Examples: `routers/cli_analytics.py:792` ("FastAPI route: one parameter per query parameter"); `service/activity/activity_repository.py:141,453` ("flat filters mirror the query params"); `service/analytics/analytics_service.py:1568`; `service/analytics/handlers/cli_analytics_handler.py:1658,1714,1857`. About 149 `noqa: PLR0913|B008` occurrences across 74 src files.
- Convention for B008 on FastAPI defaults: inline `# noqa: B008 - FastAPI dependency injection` (e.g. `routers/admin.py:393`, `agent_workspace.py:228`, `analytics/headroom.py:62`, `budget_router.py:174`). Note noqa style in the repo uses ` - reason` (hyphen) rather than the tool's `  # reason`.
- Annotated Query pattern exists but is rare (4 hits): `routers/workflow.py:1020-1021` (`page: Annotated[int, Query(ge=0)] = 0`), `assistant/catalog.py:93` (`Annotated[AssistantScope, Query()] = ...`), `project_activity_events_router.py:65` (`filters: Annotated[ProjectActivityEventFilters, Query()]` — a query-model parameter object). `Annotated` is not imported in `mcp_config.py` (imports `Literal, Optional`, `Query`).
- Parameter-object-as-Depends pattern: `analytics/headroom.py:63` `params: AnalyticsFilterParams = Depends()  # noqa: B008`.

### Task Statements Checked Against the Code

- "Behavior of the endpoint must not change": the router test `tests/codemie/rest_api/routers/test_mcp_config_list_sort.py:72-85` asserts `list_configs.call_args.kwargs["sort_by"]` / `["sort_order"]`, so a router-to-service signature change (e.g. passing a filters object) would break these assertions. Holds as a constraint on the call shape.
- 3 of 4 issues named at line:col match current code (lines 68, 154, 162, 727). Holds.

### Consumers of Changed Contracts

- `query_configs`: caller `mcp_config_service.py:767`; tests `tests/codemie/repository/test_mcp_config_repository.py:50,57,76,99` via helper `_run("query_configs", filters, **kwargs)` (keyword `page`, `per_page`, `sort_by`, `sort_order`; line 76 `page=2, per_page=5`).
- `list_configs`: caller router `mcp_config.py:191` (keywords); tests `tests/codemie/service/test_mcp_config_service_list.py:45` (`**kwargs`).
- `list_mcp_configs`: HTTP only, via `LIST_URL = "/v1/mcp-configs"` in `test_mcp_config_list_sort.py`. Query parameter names, defaults, bounds (page ge=0, per_page 1..100) and descriptions are the OpenAPI contract. No other source imports them.

### Architecture and Layers Affected

Router (`rest_api/routers/mcp_config.py`) -> Service (`service/mcp_config_service.py`) -> Repository (`repository/mcp_config_repository.py`) -> `MCPConfig` SQLModel. Filters dataclass lives in `rest_api/models/mcp_config.py`.

### Integration Points

Internal only (FastAPI, SQLModel session via `get_session()`). No external services.

### Patterns and Conventions

Sync routes; services are classmethods; repository is a module singleton `mcp_config_repository`. Guides: `.ai-run/guides/standards/code-quality.md` and `api/rest-api-patterns.md` exist (grep of `.ai-run/guides` for PLR0913/B008/noqa found nothing).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` present; no mention of PLR0913, B008 or noqa policy.

### Architectural Decisions
None recorded for ruff suppressions. `scripts/check_ruff_changed.py` header documents the strict gate (only changed files, new issues).

### Derived Conventions
Inline `# noqa: RULE - reason` is the dominant suppression style for FastAPI flat query signatures and for service/repository methods that mirror them.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/repository/test_mcp_config_repository.py` (SQL compile of query_configs: filters, sort, paging).
- `tests/codemie/service/test_mcp_config_service_list.py` (list_configs with kwargs).
- `tests/codemie/rest_api/routers/test_mcp_config_list_sort.py` (query validation 422s, sort_by/sort_order forwarded as kwargs, defaults None/"asc").

### Testing Framework and Patterns
pytest; FastAPI async client with patched `MCPConfigService.list_configs`; mocked Session capturing `session.exec.call_args`.

### Coverage Gaps
None for the flagged functions; a signature refactor is covered only by keyword-based assertions listed above.

---

## 5. Configuration and Environment

### Environment Variables
None relevant.

### Configuration Files
`pyproject.toml` `[tool.ruff]` (line-length 120, B008 in base ignore, per-file-ignores; none for mcp_config files). `scripts/check_ruff_changed.py` (strict rule set).

### Feature Flags and Deployment Concerns
None.

---

## 6. Risk Indicators

- Speculative: changing `list_configs` or `query_configs` signatures (parameter object) ripples into tests that pass `**kwargs` and into `call_args.kwargs["sort_by"]` assertions in the router test.
- Speculative: switching the router to `Annotated[..., Query(...)]` for only `sort_by` would be inconsistent with the 7 sibling `Query(...)` defaults in the same signature, and the PLR0913 on the same def (9 args) remains.
- Speculative: a `noqa` on a multi-line signature must sit on the line the tool reports (`def` line 154 for PLR0913, line 162 for B008); `ruff format` could move comments.
- The repo's noqa style (` - reason`) differs from the tool hint (`  # reason`); both parse as noqa.
- Query parameter names, defaults and descriptions are the public OpenAPI contract.

---

## 7. Summary for Complexity Assessment

Three files in one vertical slice (router, service, repository) each carry one flagged signature, plus one B008 on a single `Query` default. The repository already uses a parameter object (`MCPConfigListFilters`) for the filter fields; page/per_page/sort_by/sort_order are separate arguments. All callers use keyword arguments except the service-to-repository call, which is positional for the first four.

The repo has a well-established precedent for these exact cases: inline `# noqa: PLR0913 - <reason>` on flat FastAPI query-param signatures and on methods mirroring them (cli_analytics, activity_repository, analytics_service), and `# noqa: B008 - FastAPI dependency injection` on `Query`/`Depends` defaults. A Annotated-Query refactor has only 4 precedents; a parameter-object refactor has one precedent for queries (`project_activity_events_router.py:65`).

Test posture is good: three test files cover the repository, service and router for this feature, and they depend on keyword names (`sort_by`, `sort_order`, `page`, `per_page`). Main risk is signature changes breaking those tests or the OpenAPI contract.

---

## 8. External References

None named by the task.
