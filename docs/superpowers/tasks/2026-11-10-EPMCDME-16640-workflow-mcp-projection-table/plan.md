# EPMCDME-16640 Workflow MCP Projection Table Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Add `workflow_mcp_servers`, a projection of workflow YAML-derived `assistants`/`tools`, and plug workflows into MCP counts, filter, delete guard and sort; remove `usage_count` from the MCP API.

**Architecture:** One pure rule/rebuild function next to `is_link` is called by a `before_flush` hook on `WorkflowConfig`, the migration backfill, the re-sync command and `apply_delete_rule`. Counts/guard/sort come from a third `LINKED_ASSET_TYPES` entry reusing `link_clause` / `count_links_by_config`.

**Tech Stack:** SQLModel, Alembic, FastAPI, pytest (PG-gated via `PG_URL`).

**Spec:** `docs/superpowers/tasks/2026-11-10-EPMCDME-16640-workflow-mcp-projection-table/spec.md` (also `technical-analysis.md`, `branch-15629-workflow-diff.md`).

## Global Constraints

- Commit per task using the repository's existing convention, subject prefix `EPMCDME-16640:`. Never stage `.codemie/codemie-cli.config.json`.
- Tests run in WSL/docker with `--skip-enterprise`; PG tests need `PG_URL`. The implementer handles the runner.
- Migration `down_revision = 'e4c1a7b9d2f6'`; confirm first: `cd src/external && alembic heads` (must print only `e4c1a7b9d2f6`) or `grep -rn "down_revision" src/external/alembic/versions | grep e4c1a7b9d2f6`.
- Row class standalone in `rest_api/models/mcp_server_rows.py`, not a `McpServerRowBase` subclass. Columns: `id` uuid str PK, `workflow_id` FK CASCADE, `node_kind` (assistant|tool), `node_id` nullable, `position`, `mcp_config_id` FK mcp_configs RESTRICT nullable, `enabled`, `use_custom_config`. Indexes on `mcp_config_id` and `workflow_id`; no uniqueness, no config/name/options.
- Lock order: workflow row `FOR UPDATE`, then sorted config ids `FOR KEY SHARE` (`mcp_rows.py:209-285`).
- Historic revisions untouched; `assistant_id` references never followed; YAML stays source of truth; executor and `workflows.assistants/tools` unchanged.

## Review Focus

- Assistant node with null `id` and same MCP in several nodes: one row per node, no crash.
- Malformed/non-array JSON in `assistants`/`tools` during backfill: workflow skipped, count logged.
- Config deleted concurrently with a save/rollback: no 500, no IntegrityError.
- `mcp_config_ids=[]`, a single string, over 400 ids on the workflows list: matches nothing / accepted / 400.
- Autonomous workflows count toward `linked_workflows_count`.

---

### Task 1: Pure per-entry rule and rebuild function

**Files:** Modify `src/codemie/service/mcp/access_control.py` (next to `is_link`, `:98`); Modify `src/codemie/rest_api/models/mcp_rows.py` (`apply_delete_rule:253` calls the rule); Test `tests/codemie/service/mcp/test_workflow_mcp_rebuild.py`.

**Interfaces:** Produces `entry_row_decision(enabled, use_custom_config, mcp_config_id, existing_ids) -> Literal["keep","keep_without_id","drop"]` and `rebuild_workflow_rows(assistants: Any, tools: Any, existing_config_ids: set[str]) -> list[WorkflowMcpRowValues]` (TypedDict/dataclass: node_kind, node_id, position, mcp_config_id, enabled, use_custom_config). No session, no ORM, import-light.

Test-first: yes — `test_rebuild_*` fail with ImportError: link, disabled and custom entries with present/missing id give keep / keep / keep-without-id / drop; same MCP in 2 nodes gives 2 rows; assistant node with `id=None` gives `node_id=None`; node with only `assistant_id` gives no rows; non-list input returns `[]`.

- [ ] Write the tests, run `pytest tests/codemie/service/mcp/test_workflow_mcp_rebuild.py --skip-enterprise` (FAIL).
- [ ] Implement both functions; entries come from `assistants[].mcp_servers[]` (position = list index) and `tools[].mcp_server` (position 0). Tolerate dicts and models. Make `apply_delete_rule` call `entry_row_decision` instead of its inline rule; existing `test_mcp_rows_delete_rule_postgres.py` must still pass.
- [ ] Run both test files (PASS); commit.

### Task 2: Model, env.py import, migration with Python backfill

**Files:** Modify `src/codemie/rest_api/models/mcp_server_rows.py` (add `WorkflowMcpServer`); Modify `src/external/alembic/env.py:84`; Create `src/external/alembic/versions/<rev>_add_workflow_mcp_servers.py`; Test `tests/external/alembic/test_workflow_mcp_migration_postgres.py` (template: `test_mcp_rows_migration_postgres.py`).

**Interfaces:** Consumes `rebuild_workflow_rows`. Produces table `workflow_mcp_servers` and model `WorkflowMcpServer`.

Test-first: yes — PG test fails because revision is missing: upgrade creates the table, backfills a fixture (link, custom with deleted id, disabled, null-id node, malformed JSON, `assistant_id`-only) to the same rows a normal rebuild gives; re-running upgrade logic is idempotent; downgrade drops the table.

- [ ] Write test; run it (FAIL).
- [ ] Add model; import in `env.py`.
- [ ] Revision: create table + indexes; backfill by keyset pagination on `workflows.id`, per batch read `id, assistants, tools` with plain SQL, read existing config ids (sorted, `FOR KEY SHARE`), call `rebuild_workflow_rows`, delete that workflow's rows, bulk-insert via a `sa.table(...)` defined inside the revision; log skipped malformed count; downgrade drops the table. Revision imports `codemie` rule module (precedent `1935354d6b50_migrate_autonomous_wf_to_subassistants.py`; read it first).
- [ ] Run `alembic heads` (single head = new revision), run test (PASS); commit.

### Task 3: `before_flush` hook on WorkflowConfig, remove seam

**Files:** Modify `src/codemie/rest_api/models/workflow_config.py` (listener modeled on `mcp_rows.py:199`); Modify `src/codemie/service/mcp/access_control.py:145` (delete `after_workflow_links_changed`); Modify `src/codemie/service/workflow_version_service.py:127` and `src/external/deployment_scripts/preconfigured_workflows.py:130` (remove seam calls and now-unused "links changed" bookkeeping); Tests `tests/codemie/rest_api/models/test_workflow_mcp_hook_postgres.py`, `test_workflow_mcp_wiring_guard.py`; update `tests/codemie/service/test_workflow_version_service.py:683`, `tests/external/deployment_scripts/test_preconfigured_workflows.py:151,256`.

**Interfaces:** Consumes `rebuild_workflow_rows`, `_existing_config_ids`. Produces: on flush of a new/dirty `WorkflowConfig` with `yaml_config`/`assistants`/`tools` changed, lock workflow row, `parse_execution_config()`, delete its rows, insert rebuilt rows, all in the saving session. Hook failure fails the save.

Test-first: yes — PG tests fail because no rows are written: replace-on-save via create, update, rollback, preconfigured and generator `persist=True`; deleted id on save and rollback gives no 500; two-session test (config delete vs save) gives no IntegrityError and no duplicates; concurrent saves leave no duplicate rows; hook error rolls back workflow and rows; autonomous workflow gets rows; explicit plus implicit `parse_execution_config` does not double-parse; bedrock save (`bedrock_flow_service.py:652`) and `schema_url` update (`workflow_service.py:813`) write no rows; `llm_retirement_service` write changes no rows; wiring guard fails when a `WorkflowConfig` write does not reach the hook (model: `test_mcp_rows_wiring_guard.py`).

- [ ] Write tests; run (FAIL).
- [ ] Implement listener; remove seam and its patches.
- [ ] Add access-check tests: create and generator (`workflow_generator_service.py:116`) with another user's private config are rejected, zero rows. Fix only if they fail.
- [ ] Run workflow, version, preconfigured and generator test dirs (PASS); commit.

### Task 4: Re-sync command and post-migration audit query

**Files:** Create `src/codemie/service/mcp/workflow_mcp_resync.py` (`resync_workflow_mcp_rows(session) -> ResyncResult`, `verification_query`) plus CLI entry following existing command conventions (`grep -rn "deployment_scripts" Makefile pyproject.toml`); Test `tests/codemie/service/mcp/test_workflow_mcp_resync_postgres.py`.

**Interfaces:** Consumes `rebuild_workflow_rows`. Produces `ResyncResult(rewritten: int, unchanged: int, skipped: int)`; compares stored rows to rebuilt as set of tuples `(node_kind,node_id,position,mcp_config_id,enabled,use_custom_config)`; rewrites only differing workflows. Audit: per-config linked-workflow count from a plain JSON query independent of the rule, versus table; totals reported (129 pairs, 102 workflows expected).

Test-first: yes — fails with ImportError: drifted workflow rewritten, identical untouched, verification reports zero diff afterwards.

- [ ] Test, implement, pass; commit.

### Task 5: Third LINKED_ASSET_TYPES entry, counts, 409, sort

**Files:** Modify `src/codemie/service/mcp_config_service.py` (`:923` tuple, `:754`, `:763-767`, `:836`); Modify `src/codemie/rest_api/models/mcp_config.py:392` (`linked_workflows_count`); Modify `src/codemie/rest_api/routers/mcp_config.py:135,177`; Tests `tests/codemie/service/test_mcp_config_linked_counts_postgres.py`, `test_mcp_config_service_linked_counts.py`, `tests/codemie/rest_api/models/test_mcp_config_response_counts.py`.

**Interfaces:** Consumes `WorkflowMcpServer`, `link_clause`, `count_links_by_config`. Port: `git show origin/EPMCDME-15629_mcp-assets-count:src/codemie/rest_api/models/mcp_config.py` for the `linked_workflows_count` field text (commit 688cb925), and `...:src/codemie/service/mcp_config_service.py` for naming and permission rule only. Do not port the JSONB counter.

Test-first: yes — fails as field is absent: count equals workflows with a link in any node (autonomous included); null for users without permission and on SAVEPOINT failure; delete of linked config returns 409 with details for all three types and message `Assistants N, Skills N, Workflows N` built from `LINKED_ASSET_TYPES`; delete clears non-link rows, custom copies lose only id; list sorts by sum of three counts across pages for admin/maintainer, by name otherwise.

- [ ] Adapt branch workflow cases of the counts test via `git show origin/EPMCDME-15629_mcp-assets-count:tests/codemie/service/test_mcp_config_linked_counts_postgres.py`; run (FAIL).
- [ ] Implement entry, field, message/help text and docstrings from the tuple; run (PASS); commit.

### Task 6: `mcp_config_ids` filter on GET /v1/workflows

**Files:** Modify `src/codemie/service/filter/compose_filter_functions.py` (add `compose_workflow_mcp_config_filter`, model `compose_mcp_config_filter:240`); Modify `src/codemie/service/filter/filter_services.py:56`; Modify `src/codemie/rest_api/routers/workflow.py:299-326`; Tests `tests/codemie/service/filter/test_compose_workflow_mcp_config_filter_postgres.py`, MCP cases in `tests/codemie/rest_api/routers/test_workflow.py`, `tests/codemie/repository/test_workflow_config_repository.py` (only cases that fit the table filter).

**Interfaces:** Produces `compose_workflow_mcp_config_filter(query, model_class, field_name, filter_value)`: `normalize_mcp_config_ids`; None unchanged, `[]` gives `where(false())`, else `exists()` on `WorkflowMcpServer` with `workflow_id == model_class.id`, `mcp_config_id.in_(ids)`, `link_clause`. `WorkflowFilter` entry `mcp_config_ids`, `field_name` `["assistants","tools"]`, `apply_empty_list: True`. Router normalises with `normalize_mcp_config_ids_or_400` and documents the key.

Port steps: run `git show origin/EPMCDME-15629_mcp-assets-count:src/codemie/service/filter/compose_filter_functions.py` and `...:src/codemie/service/filter/filter_services.py`, take name, docstring and registration; run `git show origin/EPMCDME-15629_mcp-assets-count:src/codemie/rest_api/routers/workflow.py` and `...:tests/codemie/rest_api/routers/test_workflow.py`, `...:tests/codemie/service/filter/test_compose_workflow_mcp_config_filter_postgres.py`, `...:tests/codemie/repository/test_workflow_config_repository.py` for tests to adapt (see `branch-15629-workflow-diff.md`). Do not port `workflow_config_repository.py` JSONB expansion or `mcp_server_link_columns`.

Test-first: yes — fails as key is unregistered: filter returns only linked workflows; unknown ids ignored; `[]` matches nothing; single string accepted; malformed or over 400 ids gives 400; combines with other filters; totals consistent; filter result equals `linked_workflows_count` for the same config.

- [ ] Adapt tests, run (FAIL); implement; run (PASS); commit.

### Task 7: Remove `usage_count` from MCP API

**Files:** Modify `src/codemie/rest_api/models/mcp_config.py:376-408` (field and `_usage_count_is_always_null`, text in `linked_*_count` descriptions); Modify `src/codemie/rest_api/routers/mcp_config.py:135,177`; Modify the four MCP tests (`test_mcp_config_response_counts.py`, `test_mcp_config_service_linked_counts.py`, `test_mcp_config_linked_counts_postgres.py`, `tests/external/alembic/test_mcp_rows_migration_postgres.py` only where the API field is asserted); regenerate `tests/codemie/rest_api/router_guards/baselines/openapi.json` via `regenerate_baselines.py` (locate it with Glob).

Confirm scope first: `grep -rn "usage_count" src tests --include=*.py` and record which hits are MCP versus unrelated (assistant, skill, kata, analytics, historic migrations stay).

Test-first: yes — update `test_mcp_config_response_counts.py` to assert `"usage_count" not in MCPConfigResponse.model_fields` and absent from `model_dump()`; fails until removed.

- [ ] Update tests (FAIL), remove field/validator/docs, regenerate baseline, check diff holds only `linked_workflows_count`, `mcp_config_ids` text, `usage_count` removal; run MCP config tests (PASS); commit.

## Negative-constraint pass

negative-constraints: YAML format/executor/columns unchanged (no task touches them); no SQL restatement of the rule (Tasks 1-4 share the Python function); no second access check (Task 3 tests only); no JSONB port (Task 6); historic revisions and unrelated `usage_count` untouched (Task 7); assistant/skill tables unchanged; bedrock and `schema_url` pinned as no rows (Task 3).
