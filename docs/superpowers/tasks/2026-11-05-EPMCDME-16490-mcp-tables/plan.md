# EPMCDME-16490 MCP servers as rows Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Move `assistants.mcp_servers` / `skills.mcp_servers` into FK tables; counts, filter, delete guard, sort read the rows; drop `mcp_configs.usage_count`.
**Architecture:** Relationship (`selectin`, delete-orphan, `passive_deletes`) + computed `mcp_servers` property/setter on `Assistant` and `Skill`, one reusable helper, `before_flush` delete-rule listener. Fallback if the spike fails: explicit sync in `save/update/delete`. Read layer (Tasks 8-11) is ported by diff from branch `EPMCDME-15629_mcp-assets-count`, JSONB queries replaced by row-table EXISTS semi-joins.
**Tech Stack:** SQLModel 0.0.38, Postgres, Alembic, pytest (`--skip-enterprise`; Postgres tests gated on `PG_URL`).
**Spec:** `spec.md`, `technical-analysis.md`, `branch-15629-reuse.md` in this directory.

Commit per task using the repository's existing convention, with work item EPMCDME-16490 (see `.ai-run/guides/standards/git-workflow.md`). Layering per `.ai-run/guides/architecture/layered-architecture.md` (routers parse and delegate, services orchestrate, repositories own queries); tests mirror `src/` under `tests/codemie/` (`testing-patterns.md`).

## Global Constraints
- Tables `assistant_mcp_servers`, `skill_mcp_servers`; id varchar(36) uuid4; asset FK CASCADE with the asset id type; `mcp_config_id` FK RESTRICT nullable; `position`, `enabled`, `use_custom_config`, `name`, `options` jsonb, `config` jsonb (NULL for empty).
- `options` = entry minus `name, enabled, use_custom_config, mcp_config_id, config` (complement rule).
- Link = `enabled AND mcp_config_id IS NOT NULL AND NOT use_custom_config`; one shared SQL expression.
- Delete rule on every write: custom copy with missing id gets NULL id; non-link row with missing config dropped; log asset id and config id.
- Snapshots (`assistant_configurations`) stay JSON. No dual-write, no old-pod shim. Drops last in the revision under `SET LOCAL lock_timeout`. Re-check head `b7e2d4f6a8c1`.
- Branch `EPMCDME-15629_mcp-assets-count`: no wholesale merge or cherry-pick, never checkout; port per file with `git show EPMCDME-15629_mcp-assets-count:<path>` / `git diff main...EPMCDME-15629_mcp-assets-count -- <path>`. Workflow pieces, OpenAPI baseline hunks and viewer-scoped counts are excluded. Workflows and removal of the `usage_count` API field are out of scope (EPMCDME-16640).

## Review Focus
- Stale detached copy merged after another writer: last full copy wins, no half-merge (Task 1).
- Non-owner filtering by a config used only by an invisible asset gets empty result (Task 10).
- Non-admin gets null counts on every handler; counts global, not viewer-scoped as on the branch (Task 9).
- Dirty/non-array JSON, duplicate entries, deleted config ids in backfill (Task 3).
- Statement counts on chat load, list page, whole-table loaders (Task 5).

### Task 1: Spike gate and permanent suite
**Files:** Create `tests/codemie/rest_api/models/test_mcp_rows_spike_postgres.py`; `src/codemie/rest_api/models/mcp_rows.py` (helper skeleton).
**Produces:** `attach_mcp_rows(parent_cls, row_cls)` helper (relationship, property, `__init__` shim).
Test-first: yes — one test per spike check (1)-(8) of the spec (property+relationship coexist; `Assistant(**x.model_dump())` unsaved writes nothing; save/update/delete persist, replace, cascade; detached read; stale copy; `transactional_session` outer commit; bare-script save; overlapping batch writers no deadlock).
- [ ] Write the eight tests against throwaway row models; run, expect FAIL.
- [ ] Implement the helper until green. If any check cannot pass, stop and switch Tasks 2, 4, 5 to the explicit-sync fallback and note it in the MR text.

### Task 2: Row models and wiring
**Files:** Create `src/codemie/rest_api/models/mcp_server_rows.py` (`AssistantMcpServer`, `SkillMcpServer`, entry<->row converters); Modify `assistant.py:667-752,1179` (remove field from `AssistantBase`, add mixin for `VirtualAssistant`, `VirtualIdeAssistant`, `PrebuiltAssistant`), `skill.py:599,661,744`, `src/external/alembic/env.py:82-119`.
Test-first: yes — fully populated `MCPServerDetails` (`settings`, `mcp_connect_auth_token`, `tools`) round-trips through rows with order kept; setter no-op on equal list.
- [ ] Failing round-trip test, implement converters (options via `PydanticListType` serialisation), run green.

### Task 3: Alembic revision
**Files:** Create revision on current head; Test `tests/external/alembic/test_mcp_rows_migration_postgres.py`.
Test-first: yes — upgrade/downgrade/upgrade round trip equals original JSON; non-array JSON, missing `enabled` (true), duplicates, absent config ids, idempotent rerun; `assistant_configurations` untouched.
- [ ] Failing tests, then create tables and indexes (`mcp_config_id`; asset id+position), `INSERT ... SELECT` with `jsonb_array_elements WITH ORDINALITY`, logged counts, drop three columns last, downgrade rebuilding JSON in position order and `usage_count` NOT NULL default 0.

### Task 4: Delete-rule listener
**Files:** Modify `mcp_rows.py`; Test `test_mcp_rows_delete_rule_postgres.py`.
Test-first: yes — rollback, import, stale-editor update, skill dict path each with deleted id on link, disabled and custom entries: no 500, rows as in spec; row failure fails asset write.
- [ ] Implement `before_flush` filtered to the two row classes, one query, share-lock `mcp_configs` ids in sorted order, log each case.

### Task 5: Writers and loaders
**Files:** Modify `base.py:514-553` only if the spike needs it, `assistant_version_service.py:316-433`, `routers/assistant/_ask.py:111`, `_sub_assistants.py`, `management.py`, `skill_repository.py:349-414`, `external/deployment_scripts/preconfigured_assistants.py`; loaders that never read servers opt out of eager load.
Test-first: yes — per writer (create, update, clone, import, delete cascade, rollback, sub-assistant publish, preconfigured, skill create/update/dict/delete) rows equal submitted list; transient copies write nothing; `datasource_cleanup`, detach-skill, `clone_count` leave rows unchanged; statement-count assertions.
- [ ] Failing tests per writer, fix, green. Record the writer/reader list for the MR.

### Task 6: Python readers and snapshots
**Files:** Modify consumers in technical-analysis Purpose C (toolkit_service, assistant_service, `_shared.py`, `assistant_handlers.py`, inline credentials, monitoring, conversation analysis, `skill_contributions.py`, marketplace adapter); `service/mcp/access_control.py:98` (`MCPAccessControlService.is_link`: keep logic, replace the docstring note, which says management.py:582-603 counts enabled custom copies and the ticket decides, with: custom copies are neither links nor counted, the SQL twin is `link_clause` in `service/mcp/link_predicate.py`); `service/assistant/assistant_version_compare_service.py:68` (`has_configuration_changes`: keeps comparing the request's `mcp_servers` against the snapshot JSON from `AssistantConfiguration.get_current_version`, so it stays snapshot-based; touch only if a reader change forces it); Delete `assistant_version_migration_service.py` and its test.
Test-first: no — behaviour-preserving; existing tests updated to row-backed objects, plus new test that a deleted config in a snapshot neither fails get/history/compare/`has_configuration_changes` nor creates a version.

### Task 7: Raw SQL consumers
**Files:** Modify `marketplace_management/audit_read_repository.py:197,434`, `leaderboard/collector.py:580`.
Test-first: yes — golden-result tests on seeded rows written against the old JSON query first, then rewritten as joins/EXISTS and asserted equal.

### Task 8: Shared link predicate and `mcp_config_ids` normaliser (port)
**Files:** Create `service/mcp/link_predicate.py` (`link_clause(row_cls)`); Create `service/filter/mcp_config_ids.py` and `tests/codemie/service/filter/test_mcp_config_ids.py` by `git show` from the branch; Modify `routers/skill.py` (delete `_parse_mcp_config_ids`, call the shared normaliser, map its `ValidationException` to the branch's `ExtendedHTTPException` 400 with message "Invalid mcp_config_ids format", details "mcp_config_ids must be a list of strings", help "Check the mcp_config_ids filter format"); `routers/assistant/catalog.py` (same call in `index_assistants`, drop the router-to-router import); `management.py:582-603` (remove the old `is_link`-twin counting).
**Keep from branch:** function name/signature, strip, drop blanks, dedupe in order, unknown ids kept, 400 shape and messages, the 8 skill-router and 5 assistant-router mock tests (adjust imports).
**Changed against branch:** bare string becomes a one-element list; blank list stays no filter (None), as on the branch; more than 400 ids raises the same 400; non-string/non-list stays 400.
Test-first: yes — `link_clause` truth table vs `is_link`; normaliser: None / `[]` / blank-only list = no filter, string to one element, 400 cap, non-list/non-string 400 via both routers.
- [ ] Port test and module by diff, edit expectations to the ticket rules, red, then implement.

### Task 9: Counts, response fields, usage_count deprecation (port plus new)
**Files:** Modify `service/assistant/assistant_repository.py` and `repository/skill_repository.py` (add `count_linked_by_mcp_config(session, user, config_ids) -> dict[str,int]`); `service/mcp_config_service.py` (`list_configs(..., user)`, `_apply_linked_counts`, remove `increment/decrement/adjust_usage`); `rest_api/models/mcp_config.py:253,379`; `routers/mcp_config.py` (list and details handlers, `user=user`); remove `_track_mcp_usage_*` in `management.py` and the `adjust_usage` calls in `preconfigured_assistants.py`; update every `list_configs` caller and test.
**Port from branch (by diff):** `count_linked_by_mcp_config` shape in both repositories (empty guard, one grouped query, `count(distinct(asset.id))`, `group_by(config_id)`, zero-seeded dict); `MCPConfigResponse` count fields; `_apply_linked_counts(responses, user)` with lazy repository imports and one `Session(MCPConfig.get_engine())`; tests `test_mcp_config_service_linked_counts.py` (mock), `test_mcp_config_response_counts.py`, `test_mcp_config_linked_counts_postgres.py` structure (fixtures, parity pattern, dedupe).
**Replace:** the JSONB count query (`linked_config_id`, `is_enabled`, `jsonb_array_elements`) by a join on `AssistantMcpServer` / `SkillMcpServer` filtered with `link_clause`. Do not port `_guarded_array`, workflow counts or `linked_workflows_count`, nor `SkillAdminScope`.
**Changed against branch:** counts global (no `_apply_scope_filters` / `_build_access_conditions`); required fail-closed count parameter; null for non-admins (per handler) and on failure (own session/SAVEPOINT), not zeros; fields `int | None`; a registry of (asset type, row table) in the service; `usage_count` stays in the API, deprecated in OpenAPI, null.
Test-first: yes — one grouped query per type counting distinct assets, excluding disabled/custom/snapshots; null when the parameter is absent, for non-admins, on failure; `usage_count` null and deprecated; Postgres `_add_*` helpers write row-table rows; JSONB-only cases (non-array, missing `enabled`) dropped.

### Task 10: `mcp_config_ids` filter (port plus new)
**Files:** Modify `service/filter/compose_filter_functions.py` (`compose_mcp_config_filter`), `service/filter/filter_services.py` (`AssistantFilter` entry `"mcp_config_ids"`), `repository/skill_repository.py` (`_apply_filters(..., mcp_config_ids=None)`, `list_accessible_to_user`), `service/skill_service.py` (`list_skills` forwards), `routers/skill.py` (`list_skills` passes parsed ids, docstring bullet), MCP picker list handlers in `routers/mcp_config.py`; regenerate the OpenAPI baseline with `regenerate_baselines.py`.
**Port from branch (by diff):** `compose_mcp_config_filter(query, model_class, field_name, filter_value)` skeleton (inline strip/drop blanks, empty list handled as in Task 8, `query.where(exists)`); `_apply_filters` tail; `AssistantFilter` entry; `list_skills` forwarding; tests `test_filter_services.py`, `test_assistant_repository_sort.py::test_mcp_config_filter_with_sort_preserves_order_by` (as-is), `test_skill_repository.py` additions (rewrite `jsonb_array_elements` assertions), the filter-equals-badge-count parity tests.
**Replace:** `mcp_server_link_columns`, `_mcp_link_elements`, `_mcp_link_exists` (JSONB) by correlated `EXISTS` on the row table (`row.asset_id == Asset.id`, `row.mcp_config_id.in_(ids)`, `link_clause`). Always a `where` that narrows; never an OR branch. Add `mcp_config_ids` to `list_accessible_to_user` as a plain parameter, no `SkillAdminScope` refactor unless Sonar parameter count forces it.
**Not ported:** `compose_workflow_mcp_config_filter`, `WorkflowFilter` entry, workflow tests, `openapi.json` hunks.
Test-first: yes — semi-join SQL asserts `assistant_mcp_servers` / `skill_mcp_servers`, not JSONB; never widens visibility (non-owner/invisible case returns empty); unknown id empty; combines with search and filters with consistent totals; parity with Task 9 counts.

### Task 11: Delete guard and sort (new work, no branch code)
**Files:** Modify `service/mcp_config_service.py:709-789`, `routers/mcp_config.py` delete handler.
Test-first: yes — delete locks the config row, 409 with per-type counts on any link (using `link_clause`), non-link rows removed, custom copies lose only the id, FK violation gives 409, error deletes nothing, no version created; sort by sum of counts (asc/desc) before pagination with name tie-break, name order for non-admins and on count failure.

**Pass for constraints stated as "not"/"without"/non-goals:** no dual-write and no shim honored (Tasks 3, 5); snapshots untouched (Tasks 3, 6); custom copies neither counted nor guarded (Tasks 8, 9, 11); `usage_count` returns null, no sum, API field not removed (Task 9); no wholesale merge of the branch and no checkout; workflow pieces, OpenAPI hunks and viewer-scoped counts excluded (Tasks 8-10); no `SkillAdminScope` refactor unless forced (Task 10); no workflows work in any task; no link-predicate validation work from EPMCDME-16489 (Task 8 only shares the SQL expression).
