# Technical Research

**Task**: workflow mcp projection filter (EPMCDME-16640)
**Generated**: 2026-11-10
**Research path**: codegraph

---

## 1. Original Context

Implement Jira sub-task EPMCDME-16640 (workflow_mcp_servers projection table, counts, mcp_config_ids filter, delete guard, usage_count removal). The full verbatim ticket (description, acceptance criteria, implementation notes, developer instructions) is at C:/Epam/codemie-dev/codemie/docs/superpowers/tasks/2026-11-10-EPMCDME-16640-workflow-mcp-projection-table/ticket.md — read it first. Current branch EPMCDME-16640_workflow-mcp-projection-table already contains the parent work (EPMCDME-16489/16490: assistant & skill MCP tables, shared normaliser, read layer, delete guard) — identify exactly what is reusable there (e.g. link predicate, MCPConfigService read layer, per-type counts, restore helper, compose filters, delete guard, migration/backfill patterns). Also inspect branch EPMCDME-15629_mcp-assets-count (not merged; check via git show/git diff against main with git commands, local or origin/) for workflow logic: routers/workflow.py param, compose_workflow_mcp_config_filter, filter_services registration, linked_workflows_count, tests. Enumerate every writer of workflow YAML/assistants/tools columns (create, update, rollback, generator persist=True, preconfigured_workflows) and usage_count occurrences.

(Feature area: workflow mcp projection filter. Ticket text is in ticket.md; AC 1-13 apply.)

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A - store MCP entries as rows and apply the link rule (assistants, skills)**
- `src/codemie/rest_api/models/mcp_server_rows.py:55-120` - `McpServerRowBase` (id uuid str PK, position, mcp_config_id FK mcp_configs RESTRICT nullable, enabled, use_custom_config, name, options JSONB, config JSONB) + `AssistantMcpServer` / `SkillMcpServer` (parent FK ON DELETE CASCADE, indexes on mcp_config_id and (parent_id, position)). Alembic `env.py:84` imports both. Consumers: mcp_rows.py, repositories, MCPConfigService, migration e4c1a7b9d2f6.
- `src/codemie/rest_api/models/mcp_rows.py` - `McpRowsMixin`, `attach_mcp_rows` (relationship, setter, `before_flush` hook), `apply_delete_rule:253` (flush-time rule: custom copy with missing config -> id NULL; other rows with missing config dropped; key-share lock on config ids, sorted). Hook is bound to the row class registry `_ATTACHMENTS` (parent-class keyed). Workflows are not attached; `Workflow.assistants/tools` stay JSON columns.
- `src/codemie/service/mcp/link_predicate.py:21` `link_clause(row_cls)` (enabled AND mcp_config_id NOT NULL AND NOT use_custom_config) and `:34` `count_links_by_config(session, row_cls, asset_id_column, config_ids)` (grouped distinct-asset count, zero-seeded, global, no viewer scoping). Python twin: `service/mcp/access_control.py:98` `is_link`. Both are row-class-generic (columns `enabled`, `mcp_config_id`, `use_custom_config`).
- `src/codemie/repository/skill_repository.py:319` `_mcp_link_exists`, `:364` `count_linked_by_mcp_config` (staticmethod); `AssistantRepository().count_linked_by_mcp_config` (instance method, `service/assistant/assistant_repository.py`).
- `src/codemie/service/filter/compose_filter_functions.py:240` `compose_mcp_config_filter` (Assistant): normalises via `normalize_mcp_config_ids`, None -> unchanged, [] -> `where(false())`, else correlated `exists().where(row.assistant_id == model_class.id, row.mcp_config_id.in_(ids), link_clause(row))`. Registered at `filter_services.py:161` (`AssistantFilter`).
- `src/codemie/service/filter/mcp_config_ids.py:19-48` shared normaliser (cap `MAX_MCP_CONFIG_IDS=400`, `ValidationException`); `rest_api/routers/utils.py:256` `normalize_mcp_config_ids_or_400` (400 "Invalid mcp_config_ids format"). Used by `routers/assistant/catalog.py:132`, `routers/skill.py:275`. Both take the value from the JSON `filters` query parameter (`parsed_filters["mcp_config_ids"]`), not a native repeated query param.

**Purpose B - counts, sort, delete guard on MCP configs**
- `src/codemie/service/mcp_config_service.py:96` `LinkedAssetType(asset_type,row_table,response_field,counter,row_model,asset_fk)`; `:923` `LINKED_ASSET_TYPES` tuple with two entries (assistants, skills) - adding a third entry drives `_linked_counts:938` (grouped query per type in own SAVEPOINT, None on failure), `_apply_linked_counts:962`, `_locked_link_counts:774` (delete guard), `_clear_non_link_rows:782` (custom -> id NULL; non-link rows deleted; iterates all LINKED_ASSET_TYPES), `list_configs:816` sort (`sort_by_usage`; sums over `counts.values()`, so it scales to three types automatically; docstring line 836 says "assistants + skills").
- `delete:725`: row lock on the config (`with_for_update`), 409 `ExtendedHTTPException` with `details=linked` (the dict of per-type counts keyed by response_field), `help` text "Remove this MCP server from all assistants and skills" (`:754`, `:767`, IntegrityError branch `:763` details "Assistants or skills reference this configuration").
- `src/codemie/rest_api/models/mcp_config.py:376-408` `MCPConfigResponse`: `usage_count` (deprecated, validator forces None), `linked_assistants_count`, `linked_skills_count`; no `linked_workflows_count` field on this branch.
- `routers/mcp_config.py:135,177` docstrings mention `usage_count` and the counts.

**Purpose C - restore / rollback with unavailable MCP links**
- `src/codemie/service/mcp/workflow_yaml_editor.py` (`disable_dead_links_in_yaml(text, strict_lookup=)`, scratch `WorkflowConfig` parse at `:181-183`) - the restore helper from EPMCDME-16489 for workflows. `rest_api/models/mcp_restore.py` `DisabledMcpServer`/`DisabledMcpResponse` (reasons missing/inactive/not_public).
- `src/codemie/service/mcp/access_control.py:145` `after_workflow_links_changed(workflow)`: documented no-op seam, "EPMCDME-16640 fills this in". Called after save at `workflow_version_service.py:127` and `preconfigured_workflows.py:130` (only when links changed). Tests patch it (`test_workflow_version_service.py:683`, `test_preconfigured_workflows.py:151,256`).

**Purpose D - workflow list filtering**
- `routers/workflow.py:299` `get_workflows(filters: Optional[str] json, ...)` -> `WorkflowConfigIndexService.run` -> `_query_postgres` (`workflow_config_index_service.py:236`): `WorkflowFilter.add_sql_filters(query, WorkflowConfig, filters)` at `:267`, ordering `update_date desc`, total = `count(*)` over the filtered subquery, then offset/limit. `WorkflowFilter` (`filter_services.py:56`) has no `mcp_config_ids` entry. `workflow_config_repository.py` holds only `set_publish_state` and `recompute_unique_users_count` (no JSONB expansion on this branch).
- "MCP picker searches that include workflows": none found beyond the workflow list; searched `mcp_config_ids`, `WorkflowFilter` in `src`.

**Branch EPMCDME-15629_mcp-assets-count (workflow logic)** - no git/Bash tool was available in this run, so no `git show`/`git diff` was executed. Facts available from the prior task note `docs/superpowers/tasks/2026-11-05-EPMCDME-16490-mcp-tables/branch-15629-reuse.md` (produced from git on 2026-11-06): branch exists locally and on origin, merge-base 780a76268, 104 files; its workflow pieces (`compose_workflow_mcp_config_filter`, `workflow_config_repository.py` JSONB expansion, `WorkflowFilter` entry, workflow tests, `linked_workflows_count` at `int = 0`, router param in commit b59893cf) were explicitly deferred to this ticket; its tests to adapt: `tests/codemie/repository/test_workflow_config_repository.py`, `tests/codemie/service/filter/test_compose_workflow_mcp_config_filter_postgres.py`, MCP cases in `tests/codemie/rest_api/routers/test_workflow.py`, workflow cases of `tests/codemie/service/test_mcp_config_linked_counts_postgres.py` (this file exists on the current branch under that name; ticket spells it `test_mcp_config_linked_counts...`). The branch's router param form for workflows (ticket: "repeatable `mcp_config_ids`" vs. the current JSON `filters` convention) is unverified here; settle with `git show EPMCDME-15629_mcp-assets-count:src/codemie/rest_api/routers/workflow.py`.

**Writers of workflow YAML / `assistants` / `tools` columns (all found)**
- Create: `routers/workflow.py:582 create_workflow` (parse `:597`, `_normalize_workflow_model_ids`, `_rewrite_yaml_config_from_objects`) -> `_persist_and_finalize_new_workflow:500` -> `workflow_service.py:216 create_workflow` -> `workflow_config.save(refresh=True)` `:223`.
- Update: `routers/workflow.py:624 update_workflow` (parse `:645`) -> `workflow_service.py:265 update_workflow` -> sets fields, `parse_execution_config():931`, `stored_config.update(...)` `:947/:958` (`WorkflowConfig.update`, `workflow_config.py:328`, requires existing row, merges via `BaseModelWithSQLSupport.update`).
- Rollback: `workflow_version_service.py:106-126` (restore YAML via `disable_dead_links_in_yaml`, `states=[]`, `parse_execution_config():111`, `workflow.update(yaml_config_history=...)` `:126`, then `after_workflow_links_changed` `:127`). Route `routers/workflow.py:978`.
- Generator persist=True: `workflow_generator_service.py:110-118` (`WorkflowConfig(**request.model_dump())`, no explicit `parse_execution_config()` call; `create_workflow` -> `save`). Request flag `models/workflow_generator.py:27`, passed at `routers/workflow.py:902`.
- Preconfigured: `external/deployment_scripts/preconfigured_workflows.py:61` (YAML string replace of PRECONFIGURED ids), `:95-97` (sets `yaml_config`, `assistants`, `tools` from edited YAML), `:125-128` `WorkflowConfig(**template.model_dump())` + `save(refresh=True)`, `:130` seam call only if links changed.
- Other writers the ticket did not list:
  - `service/aws_bedrock/bedrock_flow_service.py:583-652` builds a `WorkflowConfig` (custom_nodes/states, no yaml_config, no assistants/tools) and `save(refresh=True)` `:652`; delete at `:443,:487`.
  - `service/llm_retirement_service.py:175-233` `_retire_workflows`: rewrites `assistants` JSON (`:216`) and `yaml_config` text (`:229`) for model replacement, persisted with `session.add` `:196` (bypasses `update()`); MCP entries are copied unchanged by `model_copy(update={"model":...})`.
  - `service/workflow_service.py:813` `workflow_config.update()` after `schema_url` change (not a YAML change).
  - `routers/workflow.py:162` `workflow_config.yaml_config = yaml.safe_dump(...)` inside `_run_pre_persist_update_validation` (in-memory, before update).
  - `workflow_config.py:200-222, 423-426` template/factory constructors (`WorkflowConfigTemplate` path); `workflows/workflow_generator/nodes/validation.py:298,353` build in-memory configs.
  - `WorkflowConfig.delete` (`workflow_config.py:344`) callers: `workflow_service.py:202`, bedrock.
- `parse_execution_config` is `workflow_config.py:240` (the ticket cites `workflows/workflow.py:164`, which only calls it at `:166`/`:260`). It sets `assistants`, `custom_nodes`, `tools`, `states` and `retry_policy`; other callers: `workflow_service.py:172` (read path `get_workflow`), `routers/workflow.py:516,743`, `workflow_yaml_editor.py:183`.

**Workflow MCP data shapes**
- `WorkflowAssistant.mcp_servers: list[MCPServerDetails]` (`core/workflow_models/workflow_models.py:64`); `WorkflowTool.mcp_server: Optional[MCPServerDetails]` (`:107`); `WorkflowAssistant.assistant_id` references a stored Assistant (not followed per ticket). Assistant node ids: `id` optional on `WorkflowAssistant` (`:54`); tool node id: `WorkflowTool.id` required (`:101`).
- Columns: `WorkflowConfig.assistants/custom_nodes/tools` (`workflow_config.py:78-85`) are Pydantic-list JSON columns; `minimal_response` defers them (`workflow_config_index_service.py:250-257`).

### Decisions Already in the Code
- Projection of a link is defined once as SQL (`link_clause`) with a Python twin (`is_link`); filter, counts, delete guard and sort all use it (`link_predicate.py:21`, `access_control.py:98`). Convention.
- Counts are global and not viewer-scoped; callers gate visibility (`link_predicate.py:34`).
- Count failure -> None per type (SAVEPOINT) and sort falls back to name order (`mcp_config_service.py:938,884`).
- Delete guard: row lock on config + count + clear non-link rows + delete in one transaction; IntegrityError from RESTRICT -> 409 (`mcp_config_service.py:744-768`).
- Assistants/skills delete rule runs at flush via `before_flush` hook keyed on attached row classes (`mcp_rows.py:199`); no equivalent exists for workflows (alternative for workflows: explicit rebuild call after parse; the ticket AC 5-6 describes the latter). Reason recorded: none found for workflows; the seam `after_workflow_links_changed` is documented as the placeholder.
- Rows for assistants/skills are the source of truth with `mcp_servers` computed from rows; for workflows the ticket keeps YAML as source (read direction: rows are derived from YAML, executor reads `assistants/tools` columns).
- `MCPServerDetails` row conversion exists (`McpServerRowBase.from_entry`) but stores `name`, `options`, `config`; the workflow table per ticket has no `config`/`name`/`options` columns, so `from_entry` is not reusable as is for the new table.
- Filter plumbing for lists is the JSON `filters` parameter (assistants, skills, workflows) and per-key `FILTER_CONFIG` entries.
- Latest migration known: `e4c1a7b9d2f6` (down `b7e2d4f6a8c1`), `src/external/alembic/versions/e4c1a7b9d2f6_move_assistant_and_skill_mcp_servers_to_rows.py`; a grep for children of that revision (single-quoted `down_revision`) found none, so it is probably head (not confirmed against double-quoted files).

### Task Statements Checked Against the Code
- "Normaliser and most of the plumbing already exist ... `linked_workflows_count` field brought in by 16490": normaliser and `routers/utils.py` helper hold; `linked_workflows_count` is contradicted - no such field in `MCPConfigResponse` (`mcp_config.py:360-408`) and none in `LINKED_ASSET_TYPES`.
- "usage_count removed ... deprecated since 16490": holds; field and always-None validator at `mcp_config.py:376,404`.
- "Parameter `mcp_config_ids` repeatable on the Workflows list": the list endpoint takes only `filters` JSON (`routers/workflow.py:299-326`); keeps the existing `filters` mechanism in place (consumers: UI, `WorkflowFilter.add_sql_filters`). Assistant and skill lists use the same JSON form; no repeated query param exists on main.
- "Restore helper from 16489 ... the same replacement runs at the end of the restore helper": the helper (`workflow_yaml_editor.disable_dead_links_in_yaml`) only edits YAML text; the persistence step is in `workflow_version_service.py:126-127` and `preconfigured_workflows.py:128-130`, behind `after_workflow_links_changed` (no-op). Holds with that correction.
- "Workflows are not affected by the column drop in 16490": holds; `workflows.assistants/tools` are untouched by `e4c1a7b9d2f6` (names assistants/skills only).
- "Same 409 as assistants and skills, `Assistants N, Skills N, Workflows N`": the current 409 `details` is a dict keyed by response field and the `help`/IntegrityError texts say "assistants and skills" (`mcp_config_service.py:754,767`); the string "Assistants N, Skills N, Workflows N" exists nowhere in `src`. Not yet present.
- "Entries of a node that only reference an Assistant by `assistant_id` are not followed": consistent with the model, `WorkflowAssistant.mcp_servers` is separate from `assistant_id`.
- "A repository-wide search confirms there is no other writer": contradicted by the list above (bedrock save, llm retirement, schema_url update); the first two write the table's source or can write YAML/assistants.
- "parse_execution_config (workflows/workflow.py:164)": location off; definition at `workflow_config.py:240`.
- "12 production workflows duplicate same MCP in several nodes; no uniqueness": unverified (production audit data outside the repository).

### Consumers of Changed Contracts
- `usage_count` (src): `rest_api/models/mcp_config.py:376,404-408`; docstrings `routers/mcp_config.py:135,177`. Same-name but unrelated (other meanings): `service/assistant/assistant_repository.py:342 increment_usage_count`, `repository/skill_user_interaction_repository.py`, `kata_user_interaction_repository.py`, `assistant_user_interaction_repository.py`, `service/assistant/assistant_user_interaction_service.py`, `service/leaderboard/collector.py`, `service/analytics/handlers/cli/*`, `rest_api/models/usage/*_user_interaction.py` - not MCP.
- `usage_count` (tests, MCP): `tests/codemie/rest_api/models/test_mcp_config_response_counts.py` (10), `tests/codemie/service/test_mcp_config_service_linked_counts.py` (2), `tests/codemie/service/test_mcp_config_linked_counts_postgres.py` (1), `tests/codemie/service/assistant/test_mcp_rows_assistant_writers_postgres.py` (1). Historic migrations (left as is): `9ad50751a56a`, `b8e7f4d19c3a`, `d5e9f2a3b1c7`, `e4c1a7b9d2f6` (+ older interaction migrations unrelated). `tests/external/alembic/test_mcp_rows_migration_postgres.py` (5), `tests/external/deployment_scripts/test_preconfigured_assistants.py` (2) also match.
- `LINKED_ASSET_TYPES` consumers: `_linked_counts`, `_locked_link_counts`, `_clear_non_link_rows`, `list_configs` sort - all iterate the tuple; `LinkedAssetType.counter` signature is `() -> Callable[[Session, list[str]], dict[str,int]]`.
- `list_configs`/`_apply_linked_counts` callers: `routers/mcp_config.py` (list, detail); counts null for non-admins.
- `after_workflow_links_changed`: `workflow_version_service.py:127`, `preconfigured_workflows.py:130` and their tests (patched as a seam).
- `WorkflowFilter.FILTER_CONFIG` / `add_sql_filters`: `workflow_config_index_service.py:267`; other filter keys with workflow semantics (`integration_type` on `tools`, `assistants`) show the existing JSON-column filter style.
- `MCPConfigResponse` shape is part of the OpenAPI baseline (enterprise-marked test; baseline regenerated via `regenerate_baselines.py` per the prior note).
- `MCPConfig` delete: RESTRICT FK of the new table's `mcp_config_id` blocks delete of a config with any leftover row, so `_clear_non_link_rows` must cover it (iterates `LINKED_ASSET_TYPES`, needs `row_model` and `asset_fk`).

### Architecture and Layers Affected
- Model layer: new table class next to `mcp_server_rows.py`; `WorkflowConfig` (`workflow_config.py`) as parent; alembic `env.py` import and a new migration after `e4c1a7b9d2f6`.
- Service layer: `MCPConfigService` (counts, guard, sort), `WorkflowService` (create/update), `WorkflowVersionService` (rollback), `WorkflowGeneratorService`, `access_control.after_workflow_links_changed`, `workflow_yaml_editor`.
- Repository/filter layer: `compose_filter_functions`, `filter_services.WorkflowFilter`, `WorkflowConfigIndexService`.
- API layer: `routers/workflow.py`, `routers/mcp_config.py`, `MCPConfigResponse`.
- Deployment scripts: `external/deployment_scripts/preconfigured_workflows.py`.

### Integration Points
- `mcp_configs.id` FK (RESTRICT) from the new table; `workflows.id` FK (CASCADE). Catalogue lookup helper `MCPConfig.get_by_ids` used in `access_control._build_catalog_map:139`.
- Circular imports: counters are imported lazily in `mcp_config_service.py:82-92`.

### Patterns and Conventions
- Lazy counter factories per asset type; model-agnostic `link_clause`/`count_links_by_config` on any class with the three columns.
- Filter compose functions take `(query, model_class, field_name, filter_value)`, use the shared normaliser, `where(false())` for empty list.
- Postgres-gated tests with `PG_URL`; helper support in `tests/codemie/rest_api/models/mcp_rows_pg_support.py`; wiring guard `test_mcp_rows_wiring_guard.py`; delete-rule PG test `test_mcp_rows_delete_rule_postgres.py`; migration test `tests/external/alembic/test_mcp_rows_migration_postgres.py` (backfill template).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/integration/mcp-integration.md` (MCP). Layered architecture, database and repository patterns guides under `.ai-run/guides/` apply (not read in this run).
- Prior task folder `docs/superpowers/tasks/2026-11-05-EPMCDME-16490-mcp-tables/` (spec, plan, technical-analysis, `branch-15629-reuse.md`, `db-schema-before/after.md`, `handoff.md`) is the closest documentation of the parent decisions.

### Architectural Decisions
- `mcp_rows.py` module docstring (wiring caveats, `without_mcp_rows`), `link_predicate.py` docstrings (single link definition), `access_control.py:145` seam comment.

### Derived Conventions
- Count/filter/guard parity: the filter result equals the badge count (parity tests in the PG counts test).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/test_mcp_config_linked_counts_postgres.py`, `test_mcp_config_service_linked_counts.py`, `tests/codemie/rest_api/models/test_mcp_config_response_counts.py`, `tests/codemie/repository/test_mcp_rows_skill_writers_postgres.py`, `tests/codemie/service/assistant/test_mcp_rows_assistant_writers_postgres.py`, `tests/external/alembic/test_mcp_rows_migration_postgres.py`, `tests/codemie/service/test_workflow_version_service.py` (seam patched at `:683`), `tests/external/deployment_scripts/test_preconfigured_workflows.py`, `tests/codemie/rest_api/routers/test_workflow.py`.
- Workflow-specific MCP filter/count tests from branch 15629 are not on this branch.

### Testing Framework and Patterns
- pytest; Postgres-gated tests via `PG_URL`; per project memory run with `--skip-enterprise`, in WSL or docker.

### Coverage Gaps
- No tests for a workflow projection table, backfill, rebuild-on-save, deleted-id handling on save/rollback, bedrock/llm-retirement writers vs. projection.

---

## 5. Configuration and Environment

### Environment Variables
- `PG_URL` for Postgres-gated tests. No MCP-specific runtime env var found for this feature.

### Configuration Files
- `src/external/alembic/env.py` (model import list, line 84), `openapi.json` baseline (regenerated via `regenerate_baselines.py`).

### Feature Flags and Deployment Concerns
- Migrations run at application start in each pod (ticket). Old pods do not write the projection (ticket AC 4). Autonomous mode creation is blocked in `create_workflow` (410) but existing autonomous workflows exist.

---

## 6. Risk Indicators

- Branch 15629 contents for workflows were not read in this run (no git tool); only the earlier note stands in. Verify the router param shape and `compose_workflow_mcp_config_filter` text before porting.
- Writers not named by the ticket: `bedrock_flow_service.py:652` (save of a YAML-less config), `llm_retirement_service.py:196` (`session.add`, changes `assistants` JSON and YAML; MCP fields unchanged), `workflow_service.py:813` (`update()` for schema_url). Whether each needs the rebuild is a spec question.
- `WorkflowConfig.update` merges a detached copy (`workflow_config.py:328`; `mcp_rows.py:124` comment describes the same merge hazard for rows); generator `persist=True` does not call `parse_execution_config()` itself (relies on constructor/validation paths).
- Speculative: save-time rebuild needs the catalogue check of ids itself (AC 6); `apply_delete_rule` is keyed to attached parent classes and takes pairs of (parent, row), so reuse would need either attaching or a separate call.
- Speculative: `McpServerRowBase.from_entry` stores `name/options/config`; the ticket's table has no such columns, so a new row class does not inherit that base as is.
- `LINKED_ASSET_TYPES` third entry touches guard text (`mcp_config_service.py:754,767`), docstrings (`:836`, `routers/mcp_config.py:135,177`) that mention only assistants and skills.
- `mcp_config_service` 409 `details` is a dict of response fields; the ticket's "Assistants N, Skills N, Workflows N" wording is not what the code produces today (task statement, see section 2).
- Existing mechanism kept in place by the ticket: `after_workflow_links_changed` no-op seam and its two call sites cover only rollback and preconfigured (create, update, generator do not call it); see Existing Implementations, Purpose C.
- `workflow_config_index_service` count query wraps filtered query in a subquery; an EXISTS filter keeps totals consistent, but `minimal_response` defers JSON columns (no effect on EXISTS).
- Unverified: migration head (`e4c1a7b9d2f6`), production audit numbers, existence of an MCP "picker" search for workflows.
- Large write surface: 5 named save paths + 3 unnamed writers + migration + re-sync command + counts/guard/sort + filter + OpenAPI baseline + usage_count removal in ~4 test files.

---

## 7. Summary for Complexity Assessment

The change spans model, migration, service, repository/filter and router layers. A new SQLModel table (sibling of `AssistantMcpServer`/`SkillMcpServer`) and an Alembic migration with backfill and re-sync sit on top of existing, row-class-generic pieces: `link_clause`, `count_links_by_config`, the shared normaliser, `compose_mcp_config_filter` pattern, and the `LINKED_ASSET_TYPES` tuple that already drives counts, sort, delete guard and non-link cleanup. Workflow-specific work is the rebuild on each of five save paths (plus three further writers found), a `workflow_mcp_servers` write path with the delete rule applied independently of the flush hook used for assistants/skills, a new `WorkflowFilter` entry, `linked_workflows_count` and the removal of `usage_count`.

Technical novelty is moderate: the patterns are in the repo, but the workflow projection differs (YAML is the source, JSON columns remain the executor cache, parent is not attached to the rows mixin). The workflow list uses the JSON `filters` convention, not a native repeated parameter. Test posture: strong PG-gated templates exist for assistants/skills and the migration; nothing exists for workflows on this branch, and the 15629 workflow tests are only available through git.

Key risks: unlisted writers, rollback/restore deleted-id handling, backfill on malformed JSON, three-type guard/sort wording and OpenAPI baseline regeneration, and coordination with the UI ticket for `usage_count` removal.

---

## 8. External References

- `C:/Epam/codemie-dev/codemie/docs/superpowers/tasks/2026-11-10-EPMCDME-16640-workflow-mcp-projection-table/ticket.md` - resolved, read in full. Key facts: table columns `workflow_id` (FK CASCADE), `node_kind` (assistant|tool), `node_id`, `position`, `mcp_config_id` (FK mcp_configs, nullable, RESTRICT), `enabled`, `use_custom_config`; no `config` column, no unique constraints; indexes on `mcp_config_id` and `workflow_id`; full replace per save in the same transaction right after `parse_execution_config`; `assistant_id`-only nodes not followed; custom copy with deleted id stored without id, non-link row with deleted id not stored (AC 6); 409 text `Assistants N, Skills N, Workflows N` (AC 10); MCP list sorted by sum of three counts for admins/maintainers (AC 11); `usage_count` removed everywhere in MCP models (AC 12); production audit 835/178/152/129/102 numbers (AC 3).
- Branch `EPMCDME-15629_mcp-assets-count` (MR codemie!4439) - unresolved in this run (no git tool). Substitute: `docs/superpowers/tasks/2026-11-05-EPMCDME-16490-mcp-tables/branch-15629-reuse.md` (read in full): the branch's workflow pieces were deferred, its commit b59893cf renamed the workflows filter to `mcp_config_ids`, 86e82b31 guards the JSONB expansion, 688cb925 adds `linked_workflows_count`.
