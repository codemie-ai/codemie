# Reuse facts: branch EPMCDME-15629_mcp-assets-count (MR codemie!4439)

Source: read-only research via `git diff main...EPMCDME-15629_mcp-assets-count` and `git show`, no checkout. The branch exists locally and on origin (earlier analysis wrongly said "not on disk"). Merge-base with main: 780a76268. 104 files, about 7000 added lines. Read a file with `git show EPMCDME-15629_mcp-assets-count:<path>`.

User decision (plan gate, 2026-11-06): reuse the branch's filter logic. Take structure, drop JSONB queries, replace with row-table EXISTS semi-joins. Do not merge or cherry-pick the branch wholesale; port by diff.

## Reuse as-is

- `src/codemie/service/filter/mcp_config_ids.py` (new, 37 lines). `normalize_mcp_config_ids(value) -> list[str] | None`: None or "" -> None; non-list or non-str item -> `ValidationException("Invalid mcp_config_ids format: mcp_config_ids must be a list of strings")`; strips, drops blanks, dedupes in order, `or None`; unknown ids kept. NOTE: a bare string is NOT wrapped on the branch (the current spec says "string = one-element list"; reconcile in favour of the branch behaviour unless the ticket text says otherwise). Tests: `tests/codemie/service/filter/test_mcp_config_ids.py`.
- `src/codemie/rest_api/routers/skill.py::_parse_mcp_config_ids(value)`: same rules, bad shape raises `ExtendedHTTPException` 400, message "Invalid mcp_config_ids format", details "mcp_config_ids must be a list of strings", help "Check the mcp_config_ids filter format". `list_skills` calls it on `parsed_filters.get("mcp_config_ids")` and passes `mcp_config_ids=` to `SkillService.list_skills`. Docstring bullet changes the OpenAPI `/v1/skills` description. Old singular key `mcp_config_id` is not recognised, no alias. Router tests (8) in `tests/codemie/rest_api/routers/test_skill_router.py`, all mock-based.
- `src/codemie/rest_api/routers/assistant/catalog.py`: imports `_parse_mcp_config_ids` from the skill router (consider moving it into a shared utils module) and, in `index_assistants`, after filter-JSON parsing and before the TEMPLATES branch, normalises `parsed_filters["mcp_config_ids"]`. 5 mock tests in `tests/codemie/rest_api/routers/test_assistant.py`.
- `src/codemie/service/filter/filter_services.py`: `AssistantFilter` gets `"mcp_config_ids": {"field_name": "mcp_servers", "filter_compose_func": fltr_func.compose_mcp_config_filter}`. Keep the key, point at the row table. (WorkflowFilter entry: out of scope, EPMCDME-16640.) Tests: `tests/codemie/service/filter/test_filter_services.py`.
- `src/codemie/rest_api/models/mcp_config.py`: `MCPConfigResponse` gains `linked_assistants_count`, `linked_skills_count`, `linked_workflows_count` (branch: `int = 0`; this ticket: nullable per spec, so `int | None`). Test: `tests/codemie/rest_api/models/test_mcp_config_response_counts.py`.
- `src/codemie/rest_api/routers/mcp_config.py`: `list_mcp_configs` passes `user=user` to `MCPConfigService.list_configs`.
- `src/codemie/service/skill_service.py`: `list_skills(..., mcp_config_ids)` forwards to the repository.
- Sort test `tests/codemie/service/assistant/test_assistant_repository_sort.py::test_mcp_config_filter_with_sort_preserves_order_by` is storage-agnostic (mock Session, asserts EXISTS / ORDER BY): reuse as-is.

## Reuse the skeleton, replace the JSONB body

- `src/codemie/service/filter/compose_filter_functions.py`:
  - `mcp_server_link_columns(...)` is JSONB-specific (`jsonb_array_elements`, `astext`, enabled defaults to true): delete.
  - `compose_mcp_config_filter(query, model_class, field_name, filter_value)`: keep signature, inline normalise (strip, drop blanks), empty -> query unchanged, `query.where(exists)`. Replace the EXISTS body with a correlated semi-join on `AssistantMcpServer` (`assistant_id == Assistant.id`, `mcp_config_id.in_(ids)`, shared link predicate).
- `src/codemie/repository/skill_repository.py`:
  - Reusable: `_apply_filters(..., mcp_config_ids=None)` ending in `query.where(_mcp_link_exists(ids))`; `count_linked_by_mcp_config(session, user, config_ids) -> dict[str,int]` (empty guard, one grouped query, `count(distinct(Skill.id))`, `group_by(config_id)`, zero-seeded dict).
  - Replace: `_mcp_link_elements()` and `_mcp_link_exists()` and the count query's `linked_config_id`/`is_enabled` with `SkillMcpServer` joined on `skill_id`.
  - CAUTION: the branch changed the existing `list_accessible_to_user` signature (`SkillAdminScope` dataclass replacing `user_is_global_admin` and `user_admin_projects`) only to cut Sonar parameter count. That is a breaking change for callers and tests; do not repeat it unless needed. Prefer adding `mcp_config_ids` without the refactor.
  - Count visibility on the branch is viewer-scoped (`_build_access_conditions`). The spec decides: counts ignore viewer visibility (global), shown only to admins/maintainers. Follow the spec/ticket.
- `src/codemie/service/assistant/assistant_repository.py`: `count_linked_by_mcp_config(self, session, user, config_ids)` (empty guard, grouped query, `distinct(Assistant.id)`, zero seed). The branch applies `_apply_scope_filters(..., AssistantScope.ALL)` (viewer-scoped); the spec says global. `_guarded_array` helper is unused: do not port.
- `src/codemie/service/mcp_config_service.py`: `list_configs` gains required `user: User`; `_apply_linked_counts(responses, user)` with lazy repository imports (cycle avoidance) and one `Session(MCPConfig.get_engine())`; `_safe_counts` returns zeros on error. Keep the structure and fill loop; CHANGE error semantics to null on failure (spec/ticket), add the fail-closed parameter and admin/maintainer gate per spec. `list_configs(user=...)` is a breaking signature change: update every caller.

## Do not port

- Workflow pieces: `compose_workflow_mcp_config_filter`, `workflow_config_repository.py` changes, `WorkflowFilter` entry, workflow tests (EPMCDME-16640).
- OpenAPI baseline hunks: main drifted about 1900 lines; regenerate the baseline with `regenerate_baselines.py` instead of merging. The baseline test is `@pytest.mark.enterprise` (cannot run with `--skip-enterprise`).
- The branch has NO sort-by-count code and NO delete guard: those are new work in this ticket.

## Drift

No drift between merge-base and main/HEAD in: `skill_repository.py`, `assistant_repository.py`, `service/filter/*`, `mcp_config_service.py`, `models/mcp_config.py`, `routers/mcp_config.py`, `routers/skill.py`. `catalog.py` and `skill_service.py` drifted in different hunks (clean merge expected). `openapi.json` is the real conflict (regenerate).

## Tests to reuse (structure)

`tests/codemie/service/test_mcp_config_linked_counts_postgres.py` (671 lines, PG_URL-gated): fixtures `engine`/`session`, helpers `_servers`, `_add_assistant`, `_add_skill`, `_user`, `_response_for`. Keep: structure, the parity pattern (filter result equals badge count), dedupe, search/sort combinations, unknown id returns empty. Rewrite: `_add_*` write row-table rows; drop the non-array JSON and missing-`enabled`-key cases (JSONB-only). Visibility cases must follow the spec's global-count rule, not the branch's viewer-scoped one. Also reusable: `tests/codemie/service/test_mcp_config_service_linked_counts.py` (mock-based, 166 lines), `tests/codemie/repository/test_skill_repository.py` (+157 lines; rewrite `jsonb_array_elements` assertions).

## Branch docs (decisions)

`docs/superpowers/tasks/2026-10-26-mr-4439-new-proposal/` (on the branch): counts global, only for users passing one admin/maintainer check, null on failure, delete check fails closed; `include_linked_counts`, statement timeout and EXPLAIN dropped; the normaliser stays. See `source-proposal.md` before copying visibility semantics (it supersedes the in-branch viewer-scoped counts).

## Gotchas

- One shared link predicate for filter, counts and the delete guard (already in the spec).
- `list_configs(user=...)` and any `list_accessible_to_user` signature change break existing callers and tests.
- Router-to-router private import of `_parse_mcp_config_ids`: move to a shared utils module.
- Postgres-gated tests need `PG_URL`, run via WSL or docker with `--skip-enterprise`.
