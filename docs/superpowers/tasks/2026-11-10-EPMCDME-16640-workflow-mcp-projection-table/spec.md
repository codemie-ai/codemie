# EPMCDME-16640 - Workflow MCP projection table

Source: `ticket.md` (AC 1-13), `technical-analysis.md`, `branch-15629-workflow-diff.md`. Size L.

## Goal

Add `workflow_mcp_servers`, a projection of the workflow YAML. Plug workflows into the counts, filter, delete guard and sort from EPMCDME-16490. The YAML stays the source of truth, and the executor keeps reading `workflows.assistants/tools`.

## Behavior

**Table.** One row per MCP entry per node.
- Columns: `id` (surrogate uuid PK, as in `McpServerRowBase`), `workflow_id` (FK CASCADE), `node_kind` (assistant|tool), `node_id` (nullable: an assistant node's id is optional, `workflow_models.py:54`), `position` (index of the entry in the node's MCP list, 0 for a tool node), `mcp_config_id` (FK `mcp_configs`, nullable, RESTRICT), `enabled`, `use_custom_config`.
- `node_id` and `position` are read by the re-sync diff, which compares rows as a set of tuples. Nothing else reads them.
- Indexes on `mcp_config_id` and `workflow_id`. No `config`, `name` or `options` columns, and no uniqueness constraints.
- The row class is a sibling of `AssistantMcpServer` in `rest_api/models/mcp_server_rows.py`. It does not inherit `McpServerRowBase`, because that base stores `config`.
- It is imported in `src/external/alembic/env.py`.
- The same MCP in several nodes gives one row per node. Nodes that only carry `assistant_id` are not followed.

**One rule, one place.** The per-entry rule (keep the row, keep it without the id, or drop it, for a link, a disabled entry and a custom copy) is extracted next to `is_link` in `access_control.py`, together with a pure rebuild function: workflow `assistants`/`tools` JSON plus the set of existing config ids in, the list of row values out (no session, no ORM). Everything that decides which rows exist calls it: `apply_delete_rule`, the `before_flush` hook, the re-sync and the migration backfill. There is no SQL restatement of the rule and no parity test.

**Rebuild on save: a hook, not call sites.** The rebuild runs inside the session that saves the workflow, before commit, so it is part of the same transaction by construction.
- Mechanism: a `before_flush` listener for `WorkflowConfig`, modeled on the existing listener at `mcp_rows.py:199`. When a new or changed `WorkflowConfig` has `yaml_config`, `assistants` or `tools` dirty, it locks the workflow row, calls `parse_execution_config` (`workflow_config.py:240`) on the instance, deletes the workflow's rows and re-inserts them from the pure rebuild function.
- `BaseModelWithSQLSupport.save/update` open their own sessions (`base.py:514-546`), so a call made after them would be a second transaction. The hook avoids that. `WorkflowConfig.update` merges a detached copy (`workflow_config.py:328`); the merged instance is dirty in the saving session, so the listener fires.
- Every writer is covered with no per-path code: create (`workflow_service.py:216`), update (`:265`), rollback (`workflow_version_service.py:106-127`), preconfigured (`preconfigured_workflows.py:125-130`), and `llm_retirement_service.py:196` (it changes no MCP entry, so the listener sees no dirty field and does nothing). The generator `persist=True` path (`workflow_generator_service.py:110-118`) is not a separate site: it calls `WorkflowService.create_workflow`. The existing `after_workflow_links_changed` seam and its two call sites are removed.
- The restore helper from EPMCDME-16489 (`workflow_yaml_editor.disable_dead_links_in_yaml`) only edits YAML text. Its output is persisted by rollback and preconfigured, so those two paths and their tests are where the helper is covered; the ticket's "replacement at the end of the restore helper" is met by the hook.
- Untouched on purpose: `bedrock_flow_service` (the save at `:652` has no YAML, assistants or tools) and the `schema_url` update at `workflow_service.py:813`. Tests pin both as "no rows written".
- A failure in the hook fails the save.
- Locks, in this order: the workflow row (`FOR UPDATE`), then the referenced config ids, sorted, with `FOR KEY SHARE`, through the existing `apply_delete_rule` / `_existing_config_ids` (`mcp_rows.py:209-285`). This serializes concurrent saves of one workflow, so no duplicate rows, and a concurrent config delete either waits or is seen as missing, never an `IntegrityError`.
- A custom copy with a missing id is stored without the id. A non-link entry with a missing id is not stored. The YAML is untouched.

**Access check precedes the rebuild.** The projection acts as a delete guard, so it must only hold ids the author may use. Verified on every path:
- create and update use `MCPAccessControlService` (`workflow_service.py:50`).
- the generator runs `MCPAccessControlService.validate_workflow_mcp` at `workflow_generator_service.py:116` before `create_workflow`, so it is checked once there and once in create.
- rollback and preconfigured run `disable_dead_links_in_yaml`, which removes dead links but is not an access check; their YAML comes from stored versions or the platform, not from a new user input.
- A test saves a workflow naming another user's private config through create and through the generator and expects a rejection with no rows.

**Migration.** A new revision with `down_revision = 'e4c1a7b9d2f6'` (the EPMCDME-16490 revision, the current head).
- The revision creates the table, then runs the backfill through the shared Python rebuild function, not through SQL. This differs from the way `e4c1a7b9d2f6` fills assistants and skills (`_INSERT_SQL`, `:148`); see Decisions. Ticket AC 2 is reworded to match (see Ticket text changes).
- Backfill mechanics: keyset-paginate `workflows` by id in batches. Per batch, read `id, assistants, tools` with plain SQL, read the existing config ids of the batch (sorted, `FOR KEY SHARE`, as in the hook), call the pure rebuild function per workflow, delete that workflow's rows and bulk-insert the result. The insert uses a table object defined inside the revision, so the old revision does not break when the model gains columns later. Per workflow it is idempotent: a re-run gives the same rows.
- SQL does only fetching and inserting. Non-array or malformed JSON is tolerated: the workflow gets no rows and the skipped count is logged. `assistant_id` is not followed.
- App-code dependency: the revision imports the rule module from `codemie`. There is precedent in `1935354d6b50_migrate_autonomous_wf_to_subassistants.py` and three other revisions that import `codemie`. The rule function must be pure and import-light (no session, no settings at import time), and the revision must work in the Alembic environment. Later edits of the rule change what an old revision would do on a database that still has to run it; a fresh install has no workflows, and every deployed database has already passed this revision, so this is accepted and recorded as a risk.
- The downgrade drops the table.
- A re-sync command runs the same Python rebuild over every workflow, compares the result with the stored rows (set of tuples) and rewrites only the workflows that differ. It also provides the verification query (rows against the JSON-derived links).
- Deploy step, recorded in the MR and the release notes: run the re-sync once after all pods run the new version. Old pods write YAML without rows during a rolling deploy, and the delete guard counts rows only, so until the re-sync runs a config may be deletable while a workflow links it.
- The backfill runs at pod start and is now a Python loop, slower than one statement. Before merge, time it on a production copy; two pods racing is safe because each workflow is rebuilt idempotently under its row lock.
- Post-migration audit (kept): per config, the count of workflows with a link from the table is compared with the JSON-derived count (computed independently of the rule, by a plain JSON query). The totals are compared with the 2026-10-30 audit: 129 distinct (workflow, config) pairs and 102 workflows with a link. Every difference is explained in the MR and the release notes.

**Counts, filter, guard, sort.**
- `LINKED_ASSET_TYPES` (`mcp_config_service.py:923`) gets a third entry for workflows, which drives counts, the delete guard, non-link cleanup and sort.
- It reuses `link_clause` and `count_links_by_config`.
- `MCPConfigResponse` gets `linked_workflows_count`, next to `linked_skills_count` (`mcp_config.py:392`), filled for users who pass the permission check, with `null` on failure. Autonomous workflows count.
- Filter shape, as on the branch EPMCDME-15629 and as assistants and skills do in the parent: `mcp_config_ids` is a key of the JSON `filters` parameter of `GET /v1/workflows`, registered in `WorkflowFilter` (`filter_services.py:56`) with `field_name` `["assistants", "tools"]` and `apply_empty_list: True` (as `AssistantFilter`, `:161-166`), so `[]` reaches the composer. The router normalises it with `normalize_mcp_config_ids_or_400` (as `catalog.py:131` and `skill.py:275`: a bad shape or more than 400 ids is a 400) and documents it in the endpoint docstring.
- `compose_workflow_mcp_config_filter` keeps the branch's name and registration, and replaces its JSONB body with an `EXISTS` semi-join on `workflow_mcp_servers` (`workflow_id = model_class.id`, `mcp_config_id IN ids`, `link_clause`), modeled on the parent's `compose_mcp_config_filter` (`compose_filter_functions.py:240`). It normalises with `normalize_mcp_config_ids` again (`None` no filter, `[]` matches nothing via `false()`, a single string accepted) and always narrows with `where`. It combines with the other workflow filters and keeps paging and totals consistent.
- The 409 on delete carries the per-type counts for assistants, skills and workflows. The message and help text are built from `LINKED_ASSET_TYPES`, which removes the hard-coded type names at `mcp_config_service.py:754,767,836` and in the router docs. On delete, in the same transaction, non-link rows are removed and custom copies lose only `mcp_config_id`.
- Sort by usage sums the three counts.

**`usage_count` removal (ticket AC 12).** The field is already always null (EPMCDME-16490 dropped the column), so removal only drops a response key.
- Remove `usage_count` and the `_usage_count_is_always_null` validator from `MCPConfigResponse` (`rest_api/models/mcp_config.py:376-408`) and from any other MCP config API model. A search of `src/` found it in no other MCP model; the remaining `usage_count` hits (assistant, skill, kata, analytics) are unrelated.
- Remove any code that computes or passes it, and the "`usage_count` is deprecated and always null" sentences in the router docstrings (`routers/mcp_config.py:135,177`). Drop the mention from the `linked_*_count` field text.
- Update the four MCP test files that reference it: `test_mcp_config_response_counts.py`, `test_mcp_config_service_linked_counts.py`, `test_mcp_config_linked_counts_postgres.py`, `test_mcp_rows_migration_postgres.py` (the last only where it asserts the API field, not the column that `e4c1a7b9d2f6` drops and restores).
- Regenerate the OpenAPI baseline (`tests/codemie/rest_api/router_guards/baselines/openapi.json`) without it.
- Historic alembic revisions stay untouched, including the downgrade of `e4c1a7b9d2f6` that restores the column.
- Sort keeps working on the sum of the three counts. It ships with EPMCDME-16492 (the UI), which must stop reading the field in the same release; the release notes say so.

## Branch EPMCDME-15629 port list

Read with `git show origin/EPMCDME-15629_mcp-assets-count:<path>`; the workflow hunks of `routers/workflow.py`, `compose_filter_functions.py`, `filter_services.py` and `routers/mcp_config.py` are extracted in `branch-15629-workflow-diff.md`.
- `src/codemie/service/filter/compose_filter_functions.py`: take `compose_workflow_mcp_config_filter` (name, docstring, lazy-free signature) and replace the body as above. Do not port `mcp_server_link_columns` or the branch's JSONB `compose_mcp_config_filter`; the parent's table-based one stays.
- `src/codemie/service/filter/filter_services.py`: take the `WorkflowFilter` `mcp_config_ids` entry, add `apply_empty_list`.
- `src/codemie/rest_api/models/mcp_config.py`: take the `linked_workflows_count` field and its description (commit 688cb925), adapted to the parent's wording.
- `src/codemie/service/mcp_config_service.py`: read the `linked_workflows_count` wiring for naming and the permission rule only; the counter is the third `LINKED_ASSET_TYPES` entry, not a JSONB counter.
- `src/codemie/rest_api/routers/workflow.py` and `routers/mcp_config.py`: nothing to port (an import reformat; the parent already passes `user=user`). Check commit b59893cf for the router test expectations.
- Do not port `src/codemie/repository/workflow_config_repository.py` (`_mcp_reference_exists_clause`, the JSONB expansion, commit 86e82b31) or the branch's `mcp_server_link_columns`.
- Tests to adapt to the table: `tests/codemie/repository/test_workflow_config_repository.py`, `tests/codemie/service/filter/test_compose_workflow_mcp_config_filter_postgres.py`, the MCP cases in `tests/codemie/rest_api/routers/test_workflow.py`, the workflow cases of `tests/codemie/service/test_mcp_config_linked_counts_postgres.py`.

## Deliverables in the MR and release notes

- Ticket text changes: ticket AC 2 wording is updated to the text of AC 2 below (the Jira ticket is updated by its owner).
- Backfill time on a production copy.
- The post-migration audit comparison (per config, 129 pairs, 102 workflows) with each difference explained.
- The re-sync run and its verification result; the release note to run the re-sync once after the old pods are gone.
- The repository-wide list of writers of the workflow YAML or derived columns (the ticket's AC 5 search).
- The repository-wide `usage_count` search: what was removed, what was left as unrelated, historic migrations untouched.
- PG-gated test output (`PG_URL`).
- The OpenAPI baseline diff (`linked_workflows_count`, the `mcp_config_ids` filter text, the removed `usage_count`).
- Release notes: `usage_count` is removed from the MCP config API and ships with EPMCDME-16492.

## Acceptance criteria

1. The table, model, indexes, `env.py` import and a migration with a working downgrade exist. Its `down_revision` is `e4c1a7b9d2f6`.
2. The migration backfills the table from the current `workflows.assistants[].mcp_servers[]` and `workflows.tools[].mcp_server` columns by running the same per-entry rule and rebuild function as the save path (idempotent, re-runnable, batched per workflow), tolerates malformed JSON (logged count) and does not follow `assistant_id` references. Backfill time is recorded in the MR.
3. The re-sync command rewrites only the workflows whose projection differs, and its verification query shows no difference.
4. Create, update, rollback, generator `persist=True` and preconfigured workflows each replace the rows in the same transaction as the workflow save, through one `before_flush` hook. A hook failure fails the save and leaves neither the workflow nor rows changed. A wiring-guard test (like `test_mcp_rows_wiring_guard.py`) fails when a `WorkflowConfig` write does not reach the hook; bedrock and `schema_url` writes are pinned as writing no rows.
5. A deleted config id on save or rollback never causes a 500, including when the config is deleted concurrently (two-session PG test of the lock order). A link, a disabled entry and a custom copy each give the rows described above.
6. The same MCP in several nodes gives one row per node. Concurrent saves of one workflow leave no duplicate rows.
7. `linked_workflows_count` equals the number of workflows with a link in any node. It is `null` for users without the permission and on failure.
8. The workflows list filter `mcp_config_ids` (JSON `filters`) follows the shared normaliser, ignores unknown ids, combines with other filters, and gives consistent totals. A malformed value is a 400.
9. Deleting a config used by a workflow returns 409 with the three counts. The guard and the delete are atomic and fail closed.
10. The MCP list sorts by the sum of the three counts across pages for admins and maintainers, and by name otherwise.
11. `usage_count` is gone from `MCPConfigResponse` and every other MCP config API model, from the code computing it, the router docstrings, the four MCP test files and the regenerated OpenAPI baseline. Historic migrations are untouched, sort still uses the sum of the three counts, and the repo-wide search is recorded in the MR.
12. A workflow naming an inaccessible config is rejected on create and on the generator path, and no rows are written.
13. PG-gated tests cover:
    - replace-on-save for each path, including the rollback and preconfigured paths that persist the restore helper's output
    - multi-node duplicates and tool/assistant nodes, including a node with no id
    - autonomous workflows
    - `assistant_id` not followed
    - custom and disabled entries
    - deleted ids on save and rollback
    - backfill with dirty data (malformed JSON, deleted ids), and the backfill versus a normal save on the same fixtures giving equal rows
    - the revision runs in the Alembic environment (upgrade and downgrade)
    - counts
    - filter and filter/count parity
    - 409
    - sort
    - `null` on failure
    - explicit and implicit `parse_execution_config` do not double-parse
14. The post-migration audit comparison is run and recorded: per-config link counts match the JSON-derived counts, totals are compared with 129 pairs and 102 workflows, and every difference is explained.

## Non-goals

- Changing the YAML format, or making the table the source of truth.
- Changing how the executor resolves MCP servers.
- Dropping `workflows.assistants/tools`.
- Changing the assistant and skill tables.
- UI changes (EPMCDME-16492).
- Editing historic alembic revisions, or touching the unrelated `usage_count` fields (assistant, skill, kata, analytics).
- Following `assistant_id` references.
- A separate MCP picker search for workflows. None exists, and only the workflows list gets the filter.
- Renaming the sort query parameter.
- Porting the branch's JSONB expansion in `workflow_config_repository.py`.

## Decisions

- The rebuild is a `before_flush` hook on `WorkflowConfig` in the saving session, over explicit calls at five sites after the save. The save methods commit in their own sessions, so later calls would be a second transaction; the hook also covers future writers.
- The hook replaces the `after_workflow_links_changed` seam. The seam and its test patches are removed.
- The rebuild locks the workflow row first, then the sorted config ids, over an unlocked catalog read. It prevents duplicate rows and the `IntegrityError` on a concurrent config delete.
- No rebuild for `bedrock_flow_service` (`:652`) or the `schema_url` update (`workflow_service.py:813`), pinned by tests. A bedrock workflow gets zero rows, and deleting a workflow cascades. The `llm_retirement_service` writer goes through the hook and does nothing because no MCP field changes.
- The per-entry rule lives in one pure Python function next to `is_link`, called by `apply_delete_rule`, the hook, the re-sync and the migration backfill, over any SQL copy of the rule and a parity test.
- The migration backfill calls the shared Python rebuild per workflow in batches, over a single `INSERT ... SELECT`. The cost is a slower, app-code-dependent revision; the gain is a single source of the rule. This follows the user's follow-up and reverses the earlier "SQL backfill" choice. — user
- The re-sync runs the same Python rebuild as the backfill, over re-running SQL.
- The backfill inserts through a table object defined in the revision, over importing the ORM row class, so later model changes do not break the old revision.
- The workflows list filter follows the parent and the branch: `mcp_config_ids` inside the JSON `filters`, registered in `WorkflowFilter` with `apply_empty_list`, over a native repeated query parameter.
- The row has a surrogate uuid PK, a nullable `node_id` and `position` as the entry's index in its node, over a composite key.
- Re-sync is a documented deploy step after all pods are upgraded, over relying on the backfill alone.
- The access check stays where it is (create, update, generator) and the rebuild trusts it, over a second check inside the rebuild. Rollback and preconfigured keep `disable_dead_links_in_yaml`.
- `parse_execution_config` is at `workflow_config.py:240`; the ticket's `workflows/workflow.py:164` is a caller only.
- The 409 keeps the existing per-type counts dict as `details` and adds workflows. The message reads "Assistants N, Skills N, Workflows N".
- The workflow row class is standalone, over inheriting `McpServerRowBase`.
- `usage_count` is removed from the MCP config API in this ticket, over leaving it to EPMCDME-16492 — user.
- The `usage_count` removal is limited to MCP config models, code, docs and tests plus the OpenAPI baseline, over a repo-wide rename; historic migrations stay as they are.

## Open risks

- Production audit numbers (ticket AC 3), the count of assistant nodes with a null id, and the backfill duration are verified only on a real database. The Python backfill is slower than one statement; time it before merge.
- Lock order (workflow row, then config keys) against the delete's `FOR UPDATE` is covered by a test but not proven deadlock-free.
- Until the re-sync runs after a rolling deploy, the guard can miss links written by old pods.
- The revision depends on app code (the rule module). A later change to the rule or its imports can break or alter the revision on a database that has not yet run it; precedent exists (`1935354d6b50`), and deployed databases are past it.
- The audit's JSON-derived counts must be computed independently of the rule, or the comparison proves nothing.
- Removing `usage_count` breaks a client that still reads the key; it must ship with EPMCDME-16492.
- `linked_workflows_count` wiring and the `linked_workflows_count` field text on the branch were not extracted; read them with `git show` when porting.
