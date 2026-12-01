# EPMCDME-16490 handoff: start of implementation

Written 2026-11-05 at the end of the analysis session. Nothing is implemented yet: no code, no migration, no tests.
Start a fresh session in `C:\Epam\codemie-dev\codemie` and tell it to read this file first.

## 1. Goal

Ticket: https://jiraeu.epam.com/browse/EPMCDME-16490 (Sub-task B, In Progress, assignee Michael Emelyanov).
Title: Assistant and skill MCP servers as rows: tables, backfill, drop of JSON columns, counts, filters and delete guard.

- Move `mcp_servers` of Assistants and Skills out of JSON columns into two tables with an FK to the MCP catalog: `assistant_mcp_servers`, `skill_mcp_servers`.
- One Alembic revision creates the tables, backfills them losslessly and drops `assistants.mcp_servers`, `skills.mcp_servers`, `mcp_configs.usage_count`. Downgrade rebuilds the columns. No dual-write.
- Counts, filters (`mcp_config_ids`), delete guard and sort for these two types read the tables. `usage_count` bookkeeping is removed (the API field stays, computed, deprecated).
- Blocked by EPMCDME-16489 (Ready for Review). Blocks EPMCDME-16640 (workflow projection table, extends the read layer built here).

Read the full ticket first. `ticket-description-draft.md` in this folder is the text currently in Jira (30 acceptance criteria). To re-read it from Jira use the Jira MCP (`mcp__jira__jira_get_issue`, fields `summary,description,issuelinks,status`); the Jira assistant truncates long text.
Comment 16065666 on the ticket holds the generic downgrade procedure.

## 2. Repository state

- Branch `EPMCDME-16490_assistant-skill-mcp`, 16 commits ahead of `main`. These are the EPMCDME-16489 commits (the branch is stacked on 16489, which is not merged yet). Last commits: `58f3af44c`, `c160a6f25`, `8adc1c742`.
- Working tree: `.codemie/codemie-cli.config.json` modified (not part of this work, leave it); this docs folder is untracked.
- 16489 planning docs: `docs/superpowers/tasks/2026-11-03-mcp-link-predicate-restore/` (spec, plan, technical analysis). The code it added lives in `src/codemie/service/mcp/access_control.py` (`MCPAccessControlService`: `validate_on_save`, `validate_on_restore`, `restore_mcp_servers`), `src/codemie/service/mcp/workflow_yaml_editor.py` and `src/codemie/rest_api/models/mcp_restore.py`.
- Alembic: single head is `b7e2d4f6a8c1` (`b7e2d4f6a8c1_add_repository_project_registrations.py`), 204 revision files in `src/external/alembic/versions/`. The new revision's `down_revision` must be the head at the time you write it; re-check before committing, `main` may have moved.

## 3. Project rules to follow (from AGENTS.md and the user's memory)

- Load the P0 guide for the task type before broad code search: database work is `.ai-run/guides/data/database-patterns.md`, then `repository-patterns.md`; architecture is `.ai-run/guides/architecture/layered-architecture.md`. Exact commands come from `.ai-run/guides/quality-gates.md`.
- Tests and git operations only when the user asks. This ticket's acceptance criteria require tests, so expect the user to ask; commits need the `EPMCDME-16490` work item (see `.ai-run/guides/standards/git-workflow.md`).
- Run tests in WSL for iteration, docker as the final gate; always pass `--skip-enterprise`; deselect the 3 `test_filesystem_policy` thread-guard tests that fail only on the user's WSL.
- Shell commands use bash syntax. The MR description must ask a reviewer to post `/sanity` if the MR touches dependencies, the Dockerfile or security-relevant code.
- Jira: read full tickets through the Jira MCP; writes go through the `codemie-jira-assistant` skill first (it mangles `<...>` placeholders, unquoted underscores, and long text; it posts under its own account).

## 4. Current code facts (checked on disk; line numbers may drift)

| What | Where |
|---|---|
| `MCPServerDetails` (name, description, enabled, mcp_config_id, config, use_custom_config, allow_user_context, mcp_connect_url, tools_tokens_size_limit, command, arguments) | `src/codemie/rest_api/models/assistant.py:174` |
| `assistants.mcp_servers` column (`PydanticListType(MCPServerDetails)`, on `AssistantBase`) | `assistant.py:752`; table class `Assistant` at `:1179` |
| `assistant_configurations.mcp_servers` (version snapshot, stays JSON) | `assistant.py:1467`; class `AssistantConfiguration` at `:1433` |
| `skills.mcp_servers` (NOT NULL, server_default `[]`) | `src/codemie/rest_api/models/skill.py:599`; table class near `:664` |
| `mcp_configs.usage_count`, `MCPConfigResponse.usage_count` | `src/codemie/rest_api/models/mcp_config.py:253`, `:379` |
| Alembic `env.py` model imports (new models must be added) | `src/external/alembic/env.py:82-119` |
| Migrations run at startup | `rest_api/main.py` `_initialize_database_and_defaults()` -> `alembic_upgrade_postgres()` (`clients/postgres.py:280`) |

Version logic (`src/codemie/service/assistant/assistant_version_service.py`, `assistant.py:1223 update_assistant`):
- Snapshots are written by `create_initial_version`, `create_new_version` (only if `has_configuration_changes` against the latest snapshot) and `rollback_to_version`. The live row and the snapshot are separate commits.
- `rollback_to_version` calls `MCPAccessControlService.validate_on_restore` and `restore_mcp_servers`, writes a new snapshot, then `update_assistant_config_fields(assistant, ...)` and `assistant.update()`.
- `apply_version_to_assistant` (used by `routers/assistant/_ask.py:80` and `service/tools/assistant_factory.py:151`) builds an in-memory `Assistant(**assistant.model_dump())` and assigns snapshot `mcp_servers` via `update_assistant_config_fields`. Nothing is saved. The sync mechanism must not write rows for this copy.
- `create_new_version` reads `assistant.mcp_servers` for fields the request omitted.
- `AssistantVersionMigrationService` (`service/assistant/assistant_version_migration_service.py`) reads `assistant.mcp_servers` and is dead code: no callers anywhere except its own unit test. Plan: remove it with its test file (or port it); record the choice in the MR.

## 5. Decisions already made

- Snapshots in `assistant_configurations` stay JSON (history must not depend on the catalog). The migration does not touch that table.
- Link rule (from 16489): `enabled` AND `mcp_config_id` AND NOT `use_custom_config`. Counts, filters, delete guard use it on the rows only.
- Delete rule, enforced inside the sync mechanism on every write (not only backfill and delete): custom copy with a missing config id is stored without the id; a non-link entry with a missing config is not stored; each case is logged.
- Rollout: rolling update, a few minutes of errors on old pods accepted. Rollback of release 1 is `alembic downgrade` with the NEW image, then the old image.
- Reuse plumbing from the on-hold branch `EPMCDME-15629_mcp-assets-count` (MR codemie!4439): `service/filter/mcp_config_ids.py`, `compose_mcp_config_filter`, the `mcp_config_ids` router params, response count fields. Take the structure, drop the JSONB queries. That branch is not merged.

## 6. Open decisions and risks (not resolved)

1. **Sync mechanism.** Must be chosen and justified in the MR before code. Covers create, update, clone, import, delete (cascade), rollback, marketplace sub-assistant publish, skill create/update (including `SkillRepository.create`/`update` with a dict), preconfigured assistants and skills, templates, and any other writer found by a repository-wide search. Rows in the same transaction as the asset. Must not fire for the transient copy in `apply_version_to_assistant`.
2. **How `mcp_servers` exists on the models once the columns are gone.** Today it is a real SQL column on `AssistantBase` / `Skill`. After the drop it has to be a non-column attribute assembled from the rows (and the API `mcp_servers` list stays). I have not investigated how `AssistantBase` is shared by request/response/VirtualAssistant models; do this first.
3. **Column split of `options` vs `config`.** Ticket says columns `name`, `options` jsonb, `config` jsonb. My reading: `config` holds `MCPServerDetails.config`, `options` holds the remaining `MCPServerDetails` fields. Not confirmed; the backfill must be lossless either way (all `MCPServerDetails` fields round-trip).
4. **Readers of the dropped columns.** Run a repository-wide search (`mcp_servers`, `usage_count`). Known from the ticket: runtime resolution, API mapping, clone, export, versions, `skill_repository` (near line 370), `compose_filter_functions`/`filter_services`, `inline_credentials_collector`, `agent_monitoring_service`, skill contributions, raw SQL in `marketplace_management/audit_read_repository.py` (near lines 197, 434) and `service/leaderboard/collector.py` (near line 535, `assistants_with_mcps`). The list goes into the MR.
5. **Downgrade is untested.** Needs upgrade, downgrade, upgrade on a production-sized snapshot, with times recorded in the MR.
6. Not verified by me: PK/id type for the new tables, behavior of a failed migration at startup (expected: pod restarts), whether `env.py` imports matter only for autogenerate.

## 7. Suggested order

1. Read the ticket and the P0 guides (section 3).
2. Repository-wide search for readers and writers of `mcp_servers` and `usage_count`; write the list.
3. Investigate open item 2 and write the sync-mechanism justification (open item 1).
4. New models, `env.py` import, Alembic revision (create, set-based idempotent backfill with dirty-data handling and logging, drop columns, downgrade).
5. Sync mechanism and repositories, then move all readers.
6. `MCPConfigService` read layer: grouped counts, semi-join filter, delete guard (atomic, 409), sort; routers; `MCPConfigResponse`; OpenAPI baseline.
7. Remove `_track_mcp_usage_*` and `usage_count` use in `preconfigured_assistants.py`; remove `AssistantVersionMigrationService`.
8. Tests per acceptance criteria (Postgres-gated ones need `PG_URL`).

## 8. Dev environment

- Docker compose lives one level up: `C:\Epam\codemie-dev\docker-compose.yaml`. One shared `postgres` database (user/password `postgres`/`password`) is used by codemie, litellm and langfuse; app tables are in schema `codemie`. Dev DB revision at the time of writing: `b7e2d4f6a8c1`.
- Backup/restore script: `C:\Epam\codemie-dev\pg-backup.ps1`, documented in `pg-backup.md` next to it. Commands: `backup -Label ...`, `list`, `restore -Latest|-File ... [-TargetDb name]`.
- A dump of the dev DB at revision `b7e2d4f6a8c1`, taken before any 16490 work, is in `C:\Epam\codemie-dev\db-backups\` (`pg_20261105-181236_rev-b7e2d4f6a8c1_script-test.dump`). It is a usable pre-16490 baseline; take a fresh one with `-Label before-16490` if the DB changes.
- To test the migration on dev: rebuild/restart the `codemie` container; it runs `alembic upgrade head` at startup. To go back to an older build, downgrade first with the new code (see Jira comment 16065666).
- A restore into the live database was never run (only into a scratch database).

## 9. Files in this folder

- `ticket-description-draft.md`: text currently in the Jira description.
- `db-schema-before.md`, `db-schema-after.md`: mermaid ER diagrams plus the `assistant_configurations` / snapshot analysis (not rendered or reviewed in a viewer).
- `handoff.md`: this file.
