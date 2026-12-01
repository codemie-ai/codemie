## Description
Move the MCP servers of Assistants and Skills out of the asset JSON into their own tables with an FK to the MCP catalog, and switch counts, filters and the delete check for these two types to the tables. Build the generic read layer in `MCPConfigService` that the workflow ticket will extend. Remove the `usage_count` bookkeeping. **The same migration drops `assistants.mcp_servers`, `skills.mcp_servers` and `mcp_configs.usage_count`** (decision of the story owner, MR note 2502118; there is no later contract ticket).

**Filtering is part of this task:** the Assistants and Skills lists, and the MCP picker searches, can be filtered by MCP catalog entry with the repeatable parameter `mcp_config_ids`, using an index-backed semi-join on the new tables and the link rule below. Most of the plumbing already exists on the on-hold branch and is reused (see Implementation notes); only the JSONB queries are replaced.

**Tables** (`assistant_mcp_servers`, `skill_mcp_servers`), one row per MCP entry, including custom servers without a catalog id:
- Columns: id, asset id (FK to the asset, `ON DELETE CASCADE`), `position`, `mcp_config_id` (FK to `mcp_configs`, nullable, RESTRICT), `enabled`, `use_custom_config`, `name`, `options` jsonb, `config` jsonb.
- Index on `mcp_config_id` (and on asset id + position).
- The API keeps the same `mcp_servers` list (`MCPServerDetails`); it is assembled from the rows, in order.
- **Version snapshots stay JSON.** `assistant_configurations` (one immutable snapshot per assistant version, written by `create_initial_version`, `create_new_version` and `rollback_to_version`) keeps its `mcp_servers` JSON column; the migration does not touch it. Reasons: a snapshot must stay readable after the catalog changes (an FK with RESTRICT would block deleting any config that an old version mentions), deleting a config does not rewrite history, and snapshots must never count as usage. The snapshot JSON is still read in three places that must keep working: version get / history / compare, change detection (`has_configuration_changes` compares a request with the latest snapshot), and chat with a pinned version (`apply_version_to_assistant` puts the snapshot servers on an in-memory copy of the assistant; nothing is saved). Snapshots can hold ids of deleted configs, so they are never used as a source of FK values except through the sync mechanism below.
- **One sync mechanism covers every write path**; it is chosen and justified in the MR before the code is written. The model save path alone is not enough: skills are also written outside it (`SkillRepository.create` / `update` with a dict), and assistants through repository updates. The mechanism has to cover create, update, clone, import, delete (cascade), version rollback, marketplace sub-assistant publish, skill create / update, preconfigured assistants and skills, templates, and any other writer found by a repository-wide search. Rows are written in the same transaction as the asset. A failure of the row write fails the asset write. **The justification must also show that an assistant instance that is never saved writes no rows:** `apply_version_to_assistant` assigns `mcp_servers` on a transient copy through `update_assistant_config_fields`, and rollback uses the same function on the live assistant, where the rows must be written.
- The JSON columns `assistants.mcp_servers` and `skills.mcp_servers` and the column `mcp_configs.usage_count` are dropped in the same Alembic revision that creates and backfills the tables. There is no dual-write and no re-sync. The backfill is therefore irreversible and must be lossless (see Backfill).

**Rollout (decided in MR note 2502118):** the deploy is a rolling update and a few minutes of errors on old pods are acceptable. An old pod fails on assistants and skills (the column is gone) instead of writing to a column nobody reads, so no edit is lost. A dual-write would be worse: old pods would write only the JSON, new pods read the rows, and the first chat on a new pod writes the stale rows back, losing the edits made during the rollout. **Rollback of release 1** is a downgrade run with the NEW image, which rebuilds the columns from the rows, then the old image. The downgrade must be tested.

**Rollout facts (checked in the repo):** migrations run at application start in every pod (`rest_api/main.py:1106` -> `alembic upgrade head`; no init container, Helm hook or Job); `alembic/env.py` takes `LOCK TABLE alembic_version IN ACCESS EXCLUSIVE MODE`, so parallel pods serialize; all pending revisions run in one transaction; the startup probe allows 40 minutes. The chart uses a plain rolling Deployment by default, or Argo blue-green, so old and new pods overlap.

**Link rule (from EPMCDME-16489):** `enabled` AND `mcp_config_id` AND NOT `use_custom_config`. Counts, filters and the delete guard use the predicate on the rows. Disabled and custom-config rows exist in the table but never count and never block a delete.

**Shared read layer in `MCPConfigService`** (the workflow ticket only adds its table to it): a list of (asset type, table) pairs; one grouped count query per type for all config ids at once; one semi-join filter per type; one delete guard that checks every registered type.

## Preconditions
- EPMCDME-16489 is merged (the link predicate and save validation exist).
- Production audit is available (2026-10-30): clean data, no dangling ids, about 12.6k assistant entries and 421 skill entries to copy. The migration must still not depend on that: it handles entries that carry ids of deleted configs (an FK insert would fail the migration).
- The viewer is an admin or maintainer to receive counts; other users still use the list and the pickers.

## Steps to Reproduce (current behaviour)
1. Open `GET /v1/mcp-configs` as an admin and compare `usage_count` with the real number of dependent assets (drift; skills and workflows not visible).
1. Delete an MCP that is used only by a Skill: it succeeds.
1. Roll back an assistant or publish a sub-assistant to the marketplace and check `usage_count`: unchanged.
1. Pass `mcp_config_ids=["", " "]` (all blank) to the Assistants or Skills list.
1. Sort the MCP list by usage and page through it.

## Expected Result
- Counts and filters for Assistants and Skills read the tables (grouped query, index semi-join) and do not unnest JSON.
- A config with an enabled assistant or skill link cannot be deleted: 409 with per-type counts, and nothing is deleted on any error.
- Non-admin users see no counts and a name-sorted list.
- `usage_count` is no longer maintained anywhere.

## Actual Result
- `usage_count` is maintained by hand for assistants only (`_track_mcp_usage_on_create / _on_delete / _changes`, `preconfigured_assistants.py`) and drifts.
- Skills are not protected from delete.
- A failed count would be shown as zero (`_safe_counts` in the MR code).
- The all-blank filter normaliser result becomes no filter.

## Affected Areas
- DB: two new tables, Alembic migration with lossless backfill and the drop of `assistants.mcp_servers`, `skills.mcp_servers`, `mcp_configs.usage_count` (`src/external/alembic/env.py` must import the new models), downgrade that rebuilds the columns. `assistant_configurations` is not changed.
- Backend (codemie): new models; `Assistant` / `Skill` models and repositories (save path, load path, `SkillRepository.update`); every reader of `assistant.mcp_servers` / `skill.mcp_servers` (runtime resolution, API mapping, clone, export, versions, raw SQL such as `marketplace_management/audit_read_repository.py` and `leaderboard/collector.py`); `AssistantVersionService` (`create_new_version` reads `assistant.mcp_servers` for omitted fields; `update_assistant_config_fields` assigns it) and `AssistantVersionMigrationService`; `MCPConfigService` (list, details, delete); `routers/mcp_config`; `MCPConfigResponse`; `service/filter/compose_filter_functions.py` and `service/filter/mcp_config_ids.py`; assistants, skills and MCP picker routers; `routers/assistant/management.py` (the `_track_mcp_usage_on_create` family of functions); `preconfigured_assistants.py`.
- API contract: `linked_assistants_count`, `linked_skills_count` and `linked_workflows_count` nullable; the repeatable `mcp_config_ids` parameter on the Assistants and Skills lists; OpenAPI baseline.

## Acceptance Criteria

**Tables, models, migration**
1. `assistant_mcp_servers` and `skill_mcp_servers` exist with the columns, FKs and indexes above; models exist; `alembic/env.py` imports them; the migration has a working downgrade. `assistant_configurations` is not altered by the migration or the downgrade.

**Backfill**
1. The migration copies every MCP entry of every assistant and skill into the tables, preserving order (`position`), `enabled` (missing = true), `use_custom_config`, `name`, `options` and `config`. It is **lossless**: nothing the API returns today is lost silently, and an entry that carries the id of a deleted config does not fail the migration (an FK insert would). Such entries follow the delete rule below (agreed in MR notes 2502419 and 2503314): a custom copy (`use_custom_config=true`) is kept and only loses `mcp_config_id`; a non-link row that references a missing config is not stored. Every such case is counted and logged by the migration and the numbers go to the MR. It tolerates a non-array `mcp_servers`. It is set-based (single `INSERT ... SELECT`) and idempotent.
1. **The backfill is run on a production snapshot** (or an equally sized copy) before the MR is merged; its time, the row counts and the dropped / id-cleared cases are recorded in the MR (the audit measured links only).
1. A post-migration check compares per config the count of link rows with the audit numbers (assistants 2,060, skills 288 on production) and every difference is explained. The result goes to the MR and the release notes. This sign-off (the author compares, the story owner reviews it before the migration is merged) replaces the one planned for the contract ticket.
1. **Downgrade** rebuilds `assistants.mcp_servers` and `skills.mcp_servers` from the rows (same order and fields) and re-adds `mcp_configs.usage_count` (NOT NULL with a default). It is tested on the production snapshot (upgrade, downgrade, upgrade), the times are recorded in the MR, and the procedure (run the downgrade with the new image, then deploy the old one) is written into the release notes.

**Write path (same transaction as the asset write; a row-write failure fails the asset write)**
1. Assistants: create, update, clone, import, delete (cascade), version rollback, marketplace sub-assistant publish, preconfigured assistants script. Skills: create, update (incl. the dict path), delete, preconfigured skills. One sync mechanism covers all of them; a repository-wide search confirms there is no other writer of `mcp_servers`; the list of paths is recorded in the MR and a test per path proves that the rows match the submitted list.
1. **An assistant instance that is not saved writes no rows.** A test proves that `apply_version_to_assistant` (chat with a pinned version) leaves `assistant_mcp_servers` unchanged, and that rollback writes the rows in the same transaction as the live assistant.
1. Links are validated by `validate_on_save` (EPMCDME-16489) before the write, so the FK never fails a save of a link. An entry with an empty id counts as a custom server; in restricted mode such an entry blocks other users' saves, so an id is never replaced by an empty value on a non-custom entry (only custom copies lose the id).
1. **The delete rule applies in the sync mechanism itself, on every write, not only in the backfill and on delete** (Yana, MR note 2503314). After EPMCDME-16489 `validate_on_save` checks links only, so a disabled or custom entry that still carries the id of a deleted config reaches the sync (from an assistant rollback, an import, or an editor opened before the config was deleted) and would fail on the FK with a 500. The sync therefore checks the ids against the catalog in the same transaction: a custom copy is stored without the id, a non-link entry with a missing config is not stored, and each such case is logged. The mechanism must not rely on the save validation for this. Tests cover rollback, import, an update from a stale editor and the skill dict path, each with a deleted id on a link, a disabled and a custom entry: no 500, and the rows are as described.
1. **Every reader of the dropped columns moves to the rows in this ticket** (the claim that nothing reads them does not hold). A repository-wide search lists the readers and the list goes into the MR. Known ones: runtime resolution, API mapping, clone, export, versions (`AssistantVersionService.create_new_version` and `update_assistant_config_fields`), `AssistantVersionMigrationService` (dead code: no callers anywhere in the repo except its own unit tests; remove the service and its test file, or move it to the rows, and record which in the MR), `skill_repository` (expansion near line 370), `compose_filter_functions` / `filter_services`, `inline_credentials_collector`, `agent_monitoring_service`, skill contributions, and raw SQL: marketplace audit (`marketplace_management/audit_read_repository.py` near lines 197 and 434) and the leaderboard (`service/leaderboard/collector.py` near line 535, `assistants_with_mcps`). Tests prove that API responses (get, list, export, clone, version snapshot) and the marketplace audit and leaderboard queries return the same results as before.
1. **Version snapshots keep working on JSON.** Tests prove that, after the columns are dropped: version get, history and compare return the stored `mcp_servers`; `has_configuration_changes` still detects an MCP-only edit against the latest snapshot; chat with a pinned version (`apply_version_to_assistant`) gets the servers of that snapshot; and deleting a config that an old snapshot mentions neither fails nor creates a version.

**Counts**
1. Counts per asset type come from the tables, one grouped query per type for all MCP ids in one call, no JSON unnesting. They include every dependent asset regardless of the viewer's visibility. Snapshots in `assistant_configurations` are never counted.
1. Counts are filled only for users who pass one permission check (today `is_admin_or_maintainer`), evaluated inside the handler because `GET /v1/mcp-configs` is open to all users. For other users the counts are `null`.
1. If a count fails the field is `null` (not 0) and the error is logged.
1. List and details return the same numbers. `linked_assistants_count`, `linked_skills_count` and `linked_workflows_count` keep their names and flat integer shape (nullable); no new response fields. `linked_workflows_count` is `null` until the workflow ticket is merged. The API field `usage_count` stays, computed from the new counts, until EPMCDME-16640 removes it together with the UI switch.

**Filters**
1. The Assistants list, the Skills list and the MCP picker searches accept the repeatable parameter `mcp_config_ids` and return only assets that have a link (link rule) to one of the given configs, using an index-backed semi-join on the new tables; visibility rules of each list are unchanged. Unknown or inaccessible ids give an empty result. The parameter is documented in the OpenAPI baseline.
1. One normaliser in `service/filter/mcp_config_ids.py`: an empty or all-blank list matches nothing, `None` means no filter, a single string is accepted as a one-element list, a length cap (400) returns 400 above it. `_parse_mcp_config_ids` in `routers/skill.py`, the router-to-router import and the inline parsing in `compose_mcp_config_filter` are deleted.
1. The filter combines with the other list filters and with search; paging and the total count are consistent with the filtered set.

**Delete**
1. Deleting an MCP config with any enabled link returns 409 with the counts per type in `details` (one lookup). On any error nothing is deleted (fails closed).
1. The guard and the delete run **atomically**: the check and the delete happen in one transaction with the link rows protected, so a link added between the check and the delete cannot be orphaned (the FK is RESTRICT as the last line of defence, and an FK violation is returned as 409, not 500).
1. On delete, in the same transaction: non-link rows that reference the config (disabled entries) are deleted, and custom copies (`use_custom_config=true`) lose only `mcp_config_id`. No new assistant version is created, and `assistant_configurations` is not modified.

**Sort**
1. For admins and maintainers the list is sorted by the sum of the available counts (assistants + skills) across all configs before pagination (bulk `GROUP BY`); the workflow ticket adds workflows to the sum. For all other users the list is sorted by name regardless of the requested sort.
1. Ties are broken by name ascending, so paging is stable (many configs share the same sum, e.g. unused ones with 0). The requested sort direction applies to the sum only; the tie-break is always name ascending. The workflow ticket keeps this rule when it adds workflows to the sum.
1. If the counts cannot be computed (the failure case above, where the fields are `null`), the list falls back to name order instead of failing or sorting by a partial sum, and the error is logged.

**usage_count**
1. `_track_mcp_usage_on_create / _on_delete / _changes`, the `preconfigured_assistants.py` updates, the Python sort key and the delete check no longer use the `usage_count` column. The column is dropped by the migration. The API field `usage_count` stays for now, computed from the new counts and marked deprecated; EPMCDME-16640 removes it together with the UI release (EPMCDME-16492). The copies of the link rule in JSONB form are not added to main.

**Quality**
1. OpenAPI baseline is regenerated; its test is enterprise-gated and runs in CI. Tests cover: each write path, backfill with dirty data (non-array JSON, missing `enabled`, custom config, deleted config ids, duplicates), the upgrade / downgrade round trip, counts per type, enabled / disabled / custom links, null on failure, permission gating, filters and the normaliser, delete 409 and fail-closed, atomic guard and delete, cleanup on delete, deleted ids on every write path, version snapshots on JSON (see the criterion above), sort across pages including ties and the fallback. Postgres-gated tests run with `PG_URL` and the output is attached to the MR.

## Implementation notes (backend branch `EPMCDME-15629_mcp-assets-count`, MR codemie!4439; checked 2026-11-03)
`main` has none of the MCP filter work. The branch stays untouched until B and C are merged and is the source for the plumbing below; it is **not** merged. Take the structure, drop the JSONB queries.

**Reuse and change:**
1. `service/filter/mcp_config_ids.py` (`normalize_mcp_config_ids`) and `tests/codemie/service/filter/test_mcp_config_ids.py`. The branch version was written for workflows: it rejects a bare string and turns an all-blank list into no filter. Change it to the rules in the Filters criteria (blank list matches nothing, single string accepted, length cap 400).
1. The `mcp_config_ids` parameter on the Assistants list (`routers/assistant/catalog.py`, commit 8a48dd59) and the Skills list (`routers/skill.py`, commit 29d4128c): keep the parameters, delete `_parse_mcp_config_ids` in `routers/skill.py` and the router-to-router import, call the shared normaliser.
1. Filter composition: `compose_mcp_config_filter` in `service/filter/compose_filter_functions.py` and its registration in `filter_services.py`. Keep the composition and the registration; replace the JSONB body (it uses `mcp_server_link_columns`) with an `EXISTS` semi-join on `assistant_mcp_servers` / `skill_mcp_servers`; delete `mcp_server_link_columns` and the inline parsing.
1. Response fields `linked_assistants_count`, `linked_skills_count`, `linked_workflows_count` in `rest_api/models/mcp_config.py` (commit 688cb925): keep, make sure they are nullable, and add the deprecation of `usage_count`. OpenAPI baseline changes of the same commit.

**Do not copy (replaced by the tables):** the JSONB queries in `service/assistant/assistant_repository.py`, `repository/skill_repository.py` and `service/mcp_config_service.py` (counts).

**Tests to take as a starting point** (adapt to the new tables, Postgres-gated tests need `PG_URL`): `tests/codemie/service/filter/test_filter_services.py`, the MCP cases in `tests/codemie/service/assistant/test_assistant_repository.py` and `tests/codemie/repository/test_skill_repository.py`, `tests/codemie/service/test_mcp_config_linked_counts_postgres.py` (structure), `tests/codemie/service/test_mcp_config_service_linked_counts.py`, `tests/codemie/rest_api/models/test_mcp_config_response_counts.py`.

## Out of Scope
- Workflows (projection table, counts, filter and guard) (next ticket).
- Removing the computed API field `usage_count` (done in EPMCDME-16640, released together with the UI).
- Link predicate and save / restore validation (EPMCDME-16489).
- Any UI change (EPMCDME-16492).
- Per-tab `project` / `marketplace` counts, `include_linked_counts`, statement timeout.
- Moving `assistant_configurations.mcp_servers` into rows, and making the live-row save and the snapshot save one transaction (they are separate commits today).
