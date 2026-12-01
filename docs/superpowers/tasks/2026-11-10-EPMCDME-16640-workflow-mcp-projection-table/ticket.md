# EPMCDME-16640 — Subtask C: [MCP] Workflow MCP projection table: counts, filter and delete guard for workflows

(Verbatim from Jira; parent EPMCDME-15629; blocked by EPMCDME-16490 (Subtask B); blocks EPMCDME-16492 (UI))

## Description

Take the first step for workflows: add the `workflow_mcp_servers` table as a projection of the workflow YAML and plug workflows into the counts, filters, delete guard and sort built in EPMCDME-16490. **This ticket also removes the deprecated API field `usage_count`** (decision of 2026-11-03: backend and UI are delivered as one feature, so there is no follow-up ticket). It ships together with EPMCDME-16492, which stops reading the field.

**Filtering is part of this task:** the Workflows list (and the MCP picker searches that include workflows) can be filtered by MCP catalog entry with the repeatable parameter `mcp_config_ids`, using an index-backed semi-join on `workflow_mcp_servers` and the same link rule as for assistants and skills. The normaliser and most of the plumbing already exist on the on-hold branch and in EPMCDME-16490; only the JSONB expansion is replaced (see Implementation notes).

A workflow is defined by the YAML that users write, and the YAML format cannot change now. So the YAML stays the source of truth and the table is its projection:
- One row per MCP entry per node: `workflow_id` (FK, `ON DELETE CASCADE`), `node_kind` (assistant or tool), `node_id`, `position`, `mcp_config_id` (FK to `mcp_configs`, nullable, RESTRICT), `enabled`, `use_custom_config`. No `config` column and no uniqueness constraints (the same MCP in several nodes is normal; the audit found 12 production workflows doing it).
- The table is fully replaced from the parsed YAML on every save, in the same transaction, right after `parse_execution_config`: workflow create, update, version rollback, the generator with `persist=True` and the preconfigured workflows script. The same replacement runs at the end of the restore helper from EPMCDME-16489.
- The executor keeps reading the YAML. `workflows.assistants` / `workflows.tools` stay as its cache and are not dropped.
- Entries of a node that only reference an Assistant entity by `assistant_id` are not followed: an MCP held only by that Assistant does not count for the workflow.

Workflows are not affected by the column drop in EPMCDME-16490: this table is additive (old pods keep working and simply do not write it), which is why this ticket keeps its own re-sync.

Counts, filters and the delete check treat workflows exactly like assistants and skills (same link rule, same permission check, same `null` on failure, same 409 fail-closed). Once the YAML constraint is gone, the projection can become the source of truth the same way as for assistants and skills.

## Preconditions
- EPMCDME-16489 and EPMCDME-16490 are merged (link predicate, per-node duplicate check, shared read layer and shared normaliser).
- Production audit (2026-10-30): 835 workflow entries, 178 with a catalog id, 152 link entries, 129 distinct (workflow, config) pairs, 102 workflows with at least one link.

## Steps to Reproduce (current behaviour)
1. Create a workflow that uses a catalog MCP in an assistant node and another one in a tool node.
1. Open `GET /v1/mcp-configs` as an admin: `linked_workflows_count` is `null` (after EPMCDME-16490).
1. Try to delete the MCP: it is allowed although the workflow depends on it.
1. Filter workflows by that MCP: the filter does not find them.

## Expected Result
- `linked_workflows_count` equals the number of workflows with an enabled, catalog-referenced, non-custom link in any node.
- Deleting an MCP that a workflow uses returns 409 with the per-type counts.
- The workflows list can be filtered by MCP using the table; the MCP list can be sorted by the sum of all three counts.
- The MCP responses (list and details) no longer contain `usage_count`.

## Actual Result
- Workflows are not covered by the delete check.
- No count or filter exists for workflows on main.
- `usage_count` is still returned (computed and deprecated since EPMCDME-16490).

## Affected Areas
- DB: new table `workflow_mcp_servers`, Alembic migration with backfill, downgrade; `src/external/alembic/env.py` imports the model.
- Backend (codemie): new model; workflow create / update / rollback paths and `parse_execution_config` (`workflows/workflow.py:164`); `routers/workflow.py`; `workflow_version_service.py`; `workflow_generator_service.py`; `preconfigured_workflows.py`; the restore helper from EPMCDME-16489; `MCPConfigService` read layer; workflow list filter (`workflow_config_repository`, `compose_filter_functions`); `routers/mcp_config`; `MCPConfigResponse` (remove `usage_count`).
- API contract: `linked_workflows_count` filled; the repeatable `mcp_config_ids` parameter on the Workflows list; `usage_count` removed; OpenAPI baseline.

## Acceptance Criteria

**Table and backfill**
1. `workflow_mcp_servers` exists with the columns above, an index on `mcp_config_id` and an index on `workflow_id`; the model exists; the migration has a working downgrade.
2. The migration backfills the table from the current `workflows.assistants[].mcp_servers[]` and `workflows.tools[].mcp_server` columns (single `INSERT ... SELECT`, idempotent, re-runnable), tolerates malformed JSON (logged count) and does not follow `assistant_id` references. Backfill time is recorded in the MR.
3. A post-migration check compares per config the count of workflows with a link with the audit numbers (129 distinct pairs on production); every difference is explained and recorded in the MR and the release notes.

**Re-sync after cutover**
4. During the rollout old pods save workflows without projection rows. A re-sync command (idempotent, SQL or script) rebuilds the projection of each workflow from the stored `assistants` / `tools` columns (compares every workflow, no timestamp filter; only workflows whose projection differs are rewritten). The migration backfill uses the same logic. The release notes say to run it once after the old pods are gone; a verification query must show no difference to the JSON-derived links, and the result goes to the MR. Migrations run at application start in every pod (lock on `alembic_version`), so the backfill runs inside the deploy.

**Projection on save**
5. On every workflow save (create, update, rollback, generator with `persist=True`, preconfigured workflows) the rows of that workflow are deleted and re-inserted from the parsed YAML in the same transaction. A projection failure fails the workflow save. A repository-wide search confirms there is no other writer of the workflow YAML or the derived columns; the list is recorded in the MR.
6. **The delete rule applies on every projection rebuild, not only in the backfill and on delete** (Yana, MR note 2503314). A leftover `mcp_config_id` of a missing config never fails a save, because the YAML a user or a rollback submits can still carry the id of a config deleted in the meantime: for a custom copy (`use_custom_config=true`) the projection row is stored without the id, for a non-link entry the projection row is not stored (the YAML keeps its text; the projection is derived, not a source of truth). The rebuild checks the ids against the catalog itself and does not rely on save validation, which after EPMCDME-16489 checks links only. A test saves and rolls back a workflow whose YAML carries a deleted id (link, disabled, custom) and expects no 500 and the rows described here.
7. The same MCP in several nodes produces one row per node.

**Counts, filter, guard, sort**
8. `linked_workflows_count` is filled by the read layer from EPMCDME-16490 for users who pass the single permission check, with the same `null`-on-failure rule. Autonomous workflows count like any other workflow.
9. The Workflows list (and the MCP picker searches that include workflows) accept the repeatable parameter `mcp_config_ids` and return only workflows that have a link (link rule) to one of the given configs, using an index-backed semi-join on `workflow_mcp_servers`; visibility rules are unchanged. The parameter goes through the shared normaliser from EPMCDME-16490 (blank list matches nothing, `None` means no filter, a single string is accepted, cap 400), unknown or inaccessible ids give an empty result, and the filter combines with the other workflow filters and search with consistent paging and totals. The parameter is documented in the OpenAPI baseline.
10. The delete guard counts workflow links with the other types: 409 with `Assistants N, Skills N, Workflows N`, fails closed. On delete, in the same transaction, non-link projection rows of the config are deleted and custom copies lose only `mcp_config_id`; the YAML is not touched. The guard and the delete are atomic, as in EPMCDME-16490.
11. For admins and maintainers the MCP list is sorted by the sum of the three counts across all configs before pagination; for other users by name.

**Removal of usage_count**
12. The field `usage_count` is removed from `MCPConfigResponse` and from every other MCP config API model, together with the code that computes it. A repository-wide search for `usage_count` (MCP-related code and tests) is recorded in the MR; historic migrations are left as they are. The sort by usage keeps working on the sum of the three counts (the query parameter is not renamed unless EPMCDME-16492 needs it). The change is released together with EPMCDME-16492, which stops reading the field; the release notes mention the removal.

**Quality**
13. OpenAPI baseline regenerated (CI), without `usage_count`. Tests cover: replace-on-save for every path, multi-node duplicates, tool and assistant nodes, autonomous workflows, `assistant_id` not followed, custom / disabled entries, deleted ids on save and rollback, backfill with dirty data, counts, filter, 409, sort across pages, null on failure. Postgres-gated tests run with `PG_URL` and the output is attached to the MR.

## Implementation notes (backend branch `EPMCDME-15629_mcp-assets-count`, MR codemie!4439; checked 2026-11-03)
The branch stays untouched until B and C are merged and is the source for the plumbing below; it is **not** merged. Take the structure, drop the JSONB queries. The shared normaliser (`service/filter/mcp_config_ids.py`) and the `linked_workflows_count` field are brought in by EPMCDME-16490.

**Reuse:**
1. The `mcp_config_ids` parameter on the Workflows list in `routers/workflow.py` with the shared normaliser (commit b59893cf, "Rename workflows MCP filter to mcp_config_ids and normalize its ids"); adjust to the final normaliser rules from EPMCDME-16490.
2. `compose_workflow_mcp_config_filter` in `service/filter/compose_filter_functions.py` and its registration in `filter_services.py`: keep the composition; replace the JSONB body (it uses `mcp_server_link_columns`) with an `EXISTS` semi-join on `workflow_mcp_servers`.
3. The `linked_workflows_count` field of `MCPConfigResponse` (commit 688cb925).

**Do not copy (replaced by the table):** the JSONB expansion of `assistants` / `tools` in `repository/workflow_config_repository.py` (commit 86e82b31 guards that expansion).

**Tests to take as a starting point** (adapt to the table; Postgres-gated tests need `PG_URL`): `tests/codemie/repository/test_workflow_config_repository.py`, `tests/codemie/service/filter/test_compose_workflow_mcp_config_filter_postgres.py`, the MCP cases in `tests/codemie/rest_api/routers/test_workflow.py`, and the workflow cases of `tests/codemie/service/test_mcp_config_linked_counts_postgres.py`.

## Out of Scope
- Changing the YAML format or making the table the source of truth.
- Changing how the executor resolves MCP servers.
- Dropping `workflows.assistants` / `workflows.tools` (they stay as the executor cache).
- Assistant and skill tables (EPMCDME-16490); UI (EPMCDME-16492).

## Developer instructions (from user)
Re-use common logic from the parent branch (the current branch is based on the EPMCDME-16490 work: assistant/skill MCP tables, shared normaliser `service/filter/mcp_config_ids.py`, read layer in MCPConfigService, delete guard). Check branch `EPMCDME-15629_mcp-assets-count` (not merged to main; local or origin) for workflow logic (router param, compose_workflow_mcp_config_filter, linked_workflows_count). Dirty file `.codemie/codemie-cli.config.json` is unrelated; never stage it.
