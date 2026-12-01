# Technical Research

**Task**: assistant skill mcp alembic
**Generated**: 2026-11-06
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-16490 — Assistant and skill MCP servers as rows: tables `assistant_mcp_servers` and `skill_mcp_servers` with FK to the MCP catalog, lossless Alembic backfill, drop of `assistants.mcp_servers`, `skills.mcp_servers`, `mcp_configs.usage_count`; counts, `mcp_config_ids` filters, delete guard and sort read the tables; no dual-write. Full requirements (30 acceptance criteria) are in docs/superpowers/tasks/2026-11-05-EPMCDME-16490-mcp-tables/ticket-description-draft.md; the previous-session handoff with decisions, open risks and known code locations is docs/superpowers/tasks/2026-11-05-EPMCDME-16490-mcp-tables/handoff.md; schema diagrams in db-schema-before.md / db-schema-after.md. Read these first. Open items to resolve in research: repository-wide readers/writers of `mcp_servers` and `usage_count`; how `mcp_servers` can exist on AssistantBase/Skill models (shared by request/response/VirtualAssistant) once the column is gone; candidate sync mechanisms; PK/id types.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: store and read an asset's MCP servers.
- Column `assistants.mcp_servers`: `AssistantBase.mcp_servers` = `SQLField(default_factory=list, sa_column=Column(PydanticListType(MCPServerDetails)))`, `rest_api/models/assistant.py:752`. Table class `Assistant(BaseModelWithSQLSupport, AssistantBase, table=True)` at `:1179`. `AssistantBase` (`:667`) is also the base of non-table `VirtualAssistant` (`:1580`), `VirtualIdeAssistant` (`:1587`), `PrebuiltAssistant` (`prebuilt_assistants.py:241`); the `sa_column` is ignored for them.
- Column `skills.mcp_servers`: `SkillBase`-level field at `rest_api/models/skill.py:599` (NOT NULL, server_default `[]`); table class `Skill` `:661`; `Skill.to_detail_response` reads it at `:744`. Skill request/response fields at `skill.py:249, 316, 547`.
- Other `mcp_servers` fields that stay JSON/pydantic: `AssistantRequest` `assistant.py:498` (Optional) and `:356`, `:650`; `AssistantConfiguration` snapshot `:1467` (class `:1433`); `:1685` (VirtualAssistantChatRequest area); `WorkflowAssistant` `core/workflow_models/workflow_models.py:64`.
- `MCPServerDetails` (`assistant.py:174`) has more fields than the handoff lists: `name, description, enabled, mcp_config_id, config, use_custom_config, allow_user_context, mcp_connect_url, tools_tokens_size_limit, command, arguments, settings (SettingsBase), integration_alias, mcp_connect_auth_token (SettingsBase), resolve_dynamic_values_in_arguments, tools`. A `before` validator turns an empty `config` dict into None (`:182`). `command` validated against an allow-list (`:214`).
- Storage type: `PydanticListType` in `rest_api/models/base.py:296`, with `MutableList.associate_with(PydanticListType)` at `:368`.
- PK/id types: all of `assistants`, `skills`, `mcp_configs` have `id` as varchar (`CommonBaseModel.id: Optional[str]`, `base.py:39`; migrations use `sqlmodel.sql.sqltypes.AutoString()`: `07418664fdcf` assistants, `2a6ae7125bd7` skills, `9ad50751a56a` mcp_configs). Newer tables use `sa.String(36)` (`299a10eb05a0`). `BaseModelWithSQLSupport.save` assigns `uuid4()` string ids (`base.py:514`).
- No SQLAlchemy `Relationship(...)`, ORM `before_flush`/`after_flush` hooks or eager-load options exist in `src/codemie` (grep: only `event.listens_for` on engine connect, `clients/postgres.py:86`, and a cursor hook, `configs/otel_config.py:178`).

Purpose B: write the MCP list (all write paths found; each writes the column through the ORM, none through raw SQL):
- Base CRUD, `base.py:514 save` (`session.add(self)`), `:532 update` (`session.get` then `session.merge(self)` full-row, `:545`), `:553 delete` (`session.delete`). `Assistant.update_assistant` `assistant.py:1223` -> `_map_assistant_request` `:970` (reflective `setattr` for every request field set) -> `self.update()`.
- Create: `routers/assistant/management.py:132 _build_assistant_from_create_request` builds `Assistant(**request.model_dump(...))`, `:169 _save_new_assistant` calls `assistant.save` then `create_initial_version`. Update: `management.py:397-445`. Delete: `:520` -> `Assistant.delete_assistant` `assistant.py:1259` (`assistant.delete()` then side cleanups). Sanitisation before save: `MCPAccessControlService.sanitize_for_save` at `management.py:263,397`, `execution.py:98`, `_sub_assistants.py:138`, `skill_service.py:573,725`.
- Version rollback: `assistant_version_service.py:316` `update_assistant_config_fields` sets `assistant.mcp_servers = config.mcp_servers` (`:388`), then `assistant.update()` (`:323`). The same function is used by `apply_version_to_assistant` (`:399-433`), which builds `Assistant(**assistant.model_dump())` (`:425`) and never saves. A second transient copy is built at `routers/assistant/_ask.py:111`. Callers of `apply_version_to_assistant`: `_ask.py:80`, `service/tools/assistant_factory.py:151`.
- Sub-assistant publish: `routers/assistant/_sub_assistants.py:100,137-138,318-319` (assigns `sub_assistant.mcp_servers`, validated by `validate_on_save`).
- Skills: `repository/skill_repository.py:349 create(dict)` (`Skill(**skill_data)`, `session.add`), `:396 update(skill_id, dict)` (`setattr` loop, `session.add`), `:414 delete` (`session.delete`). Callers pass `mcp_servers` via `service/skill_service.py:563, 667-668, 724-725`.
- Writers that touch other columns of the same entity and would also pass through any save hook: `repository/skill_repository.py:700-713` (detach skill from assistants; `session.add(assistant)`), `service/assistant/datasource_cleanup.py:46-65` (`session.add(assistant)`), `repository/skill_repository.py:676-685`, `assistant_repository.py:395-416` (core `update(Assistant)` clone_count).
- Preconfigured assistants (deployment script): `src/external/deployment_scripts/preconfigured_assistants.py:157-216, 254-292` builds/updates assistants with `mcp_servers` and calls `adjust_usage` bookkeeping (`:205-216, 291-292`). Bedrock imports build `Assistant(**assistant_data)`: `service/aws_bedrock/bedrock_agent_service.py:821`, `agentcore/bedrock_agentcore_endpoint_service.py:464` (no `mcp_servers` mention).
- Templates: `AssistantService._load_assistant_templates_from_dir` (`service/assistant/assistant_service.py:89`) loads `Assistant` objects from YAML (in-memory only).

Purpose C: read the MCP list (every reader of `.mcp_servers` on an Assistant/Skill object found by grep; all take an entity loaded by `get_by_id`, `get_by_ids`, `select(Assistant)` or `session.get`):
- Runtime: `service/tools/toolkit_service.py:442-464 _merge_skill_mcp_servers` (assistant + skill servers, dedup by name) and `:1056`; `service/assistant_service.py:404-406`; `service/mcp/toolkit_service.py` and `access_control.py:370 filter_for_runtime` take lists.
- API mapping / response: `AssistantListResponse` (`assistant.py:593`), `assistant_repository.py:222` `response_wrapper(**entry.model_dump())`, `skill.py:744`, `routers/assistant/_shared.py:105-133`, `rest_api/handlers/assistant_handlers.py:379-403`.
- Versions: `assistant_version_service.py:71 (create_initial_version), :130 (create_new_version versioned('mcp_servers'))`, `assistant_version_compare_service.py:110` (compares request with snapshot).
- Credentials: `service/assistant/inline_credentials.py:39`, `service/inline_credentials_collector.py:99`.
- Monitoring/analysis: `service/monitoring/agent_monitoring_service.py:136`, `service/conversation_analysis/conversation_analysis_service.py:464`.
- Skills: `service/skills/skill_contributions.py:145` (`getattr(skill, "mcp_servers")`).
- Marketplace: `marketplace_management/entity_adapter.py:154` (via `_extract_mcp_ids`), `llm_assessment_service.py:304`, `routers/marketplace_management.py:2246`, `validator/{gates,engine,similarity}.py` (use the adapter record).
- Virtual assistants: `service/assistant/virtual_assistant_service.py:60,135,162` (`VirtualAssistant(... mcp_servers=...)`).
- Raw SQL on the column: `marketplace_management/audit_read_repository.py:197` (EXISTS over `jsonb_array_elements(a.mcp_servers)`, `_MCP_ID` fragment) and `:434` (`FROM assistants a, jsonb_array_elements(...)`); `service/leaderboard/collector.py:580` (`jsonb_array_length(a.mcp_servers)`, `assistants_with_mcps`).
- Dead code: `service/assistant/assistant_version_migration_service.py:80,116,145` (callers: only `tests/codemie/service/assistant/test_assistant_version_migration_service.py`).
- Not readers of the column (ES/other): `service/analytics/handlers/mcp_handler.py`, `cli_analytics/postgres/rollups.py`, `workflows/**` (workflow YAML paths), `configs/*`.

Purpose D: count / track MCP usage today.
- `mcp_configs.usage_count` field `rest_api/models/mcp_config.py:253`; `MCPConfigResponse.usage_count` `:379`. Set to 0 at create in `service/mcp_config_service.py:317, 415`. Read by delete guard `:714-720` (409, text "used by N assistant(s)") and by list sort `:783` (in-Python `(-usage_count, name)` over all configs, then page slice at `:785-789`). Mutated by `increment_usage`/`decrement_usage` (`:801-827`) and `adjust_usage` (`:830-855`, SELECT FOR UPDATE).
- Callers of the bookkeeping: `routers/assistant/management.py:188, 401-445, 520, 578-593 (_track_mcp_usage_on_create/_on_delete/_changes)`; `preconfigured_assistants.py:205-216, 291-292`. Skills and workflows never call it.
- Other `usage_count` hits (assistant/kata/skill user-interaction tables, CLI analytics, leaderboard `aui.usage_count`) are different columns, unrelated.
- Link predicate: `service/mcp/access_control.py:98 is_link` (used at `:232, 255, 286, 347, 351`, `preconfigured_assistants.py:161`).

Purpose E: filter lists by MCP config id; per-type linked counts.
- None found on `main`: grep for `mcp_config_ids`, `linked_assistants_count`, `compose_mcp_config_filter`, `mcp_server_link_columns` in `src` returns nothing. The plumbing described in the ticket lives only on the on-hold branch `EPMCDME-15629_mcp-assets-count` (not read in this research; not on disk in this checkout).
- Existing filter machinery referenced by the ticket (`service/filter/compose_filter_functions.py`, `filter_services.py`) was not opened in this run.

Other touched code: `src/external/alembic/env.py:82-119` (model imports; `MCPConfig` imported at `:113`, `Assistant/AssistantConfiguration` `:82`, `Skill` `:83`); `clients/postgres.py:280` `alembic_upgrade_postgres`; `rest_api/main.py` startup migration.

### Decisions Already in the Code

- Entity classes use a flat table + JSON columns for nested lists (`PydanticListType`, `PydanticType`, `JSONB`) — convention for list-of-model fields (`assistant.py:680, 750, 752`). No child-row-table-from-list precedent was found for Assistant/Skill; guardrails use a separate assignment table synced by explicit service calls (`GuardrailService.sync_guardrail_assignments_for_entity`, `management.py:180`; `remove_guardrail_assignments_for_entity` after delete, `assistant.py:1293`) — none found with a recorded reason.
- Cleanup of side data on assistant delete is explicit Python after `assistant.delete()`, no DB cascade for several tables (`_purge_marketplace_moderation_data`, `assistant.py:1298-1339`: "a deliberate decision, not a cascade"; swallow-and-log failures). `mm_audit_verdict.assistant_id` has no FK to `assistants`.
- Save/update flow: live row and version snapshot are separate sessions/commits (`save` then `create_initial_version`, `management.py:174-177`; `update_assistant` then `create_new_version`, `assistant.py:1250-1256`).
- `BaseModelWithSQLSupport.update` is a full-row `session.merge` over a detached instance (`base.py:540-545`); entities are routinely loaded in one session, closed, mutated, then merged in another. `Assistant.refresh_marketplace_columns_from_db` (`assistant.py:1207`) is the precedent for compensating stale-merge overwrites.
- Data stored per-asset as an ordered JSON list; the task needs per-config lookup (reverse direction: config -> assets) and per-entry ordering.
- IDs are varchar strings generated in Python (`uuid4()`), not integer serials or DB `uuid` type.
- Migrations run at pod start under `LOCK TABLE alembic_version` (ticket, handoff section 2); head is `b7e2d4f6a8c1` (`down_revision = '79ab1c5725cc'`), re-check before commit.
- Encoding of "link": `is_link` = enabled AND mcp_config_id AND NOT use_custom_config (`access_control.py:98`).
- Note on the dict path: `SkillRepository.update` filters keys with `hasattr(skill, key)` (`:404`) — a non-column attribute named `mcp_servers` would pass or fail this test depending on how it is defined.

### Task Statements Checked Against the Code

- "`assistants.mcp_servers` ... `AssistantBase` (assistant.py:752)": holds (`:752`). Shared with `VirtualAssistant`, `VirtualIdeAssistant`, `PrebuiltAssistant`; constructors receive `mcp_servers=` (`virtual_assistant_service.py:60,162`, `Assistant(**request.model_dump())` at `management.py:134`, `Assistant(**assistant.model_dump())` at `assistant_version_service.py:425` and `_ask.py:111`) — the attribute is both constructor input and `model_dump` output today.
- "Snapshot JSON is still read in three places": holds — `AssistantVersionService.get_version`/history/compare, `assistant_version_compare_service.py:110` vs latest snapshot, `apply_version_to_assistant:425-429`. Note `update_assistant_config_fields` (`:388`) is shared between rollback (live) and pinned-version chat (transient).
- "`AssistantVersionMigrationService` is dead code": holds — only its own test imports it (`tests/codemie/service/assistant/test_assistant_version_migration_service.py`).
- "`skill_repository` (expansion near line 370)": partly contradicted — `skill_repository.py:370` is `get_by_name_author_project`; no `mcp_servers` text in the file. MCP data reaches skills through `Skill` rows only.
- "`agent_monitoring_service`, skill contributions, `inline_credentials_collector`": hold (`agent_monitoring_service.py:136`, `skill_contributions.py:145`, `inline_credentials_collector.py:99`).
- "`compose_filter_functions`/`filter_services` readers of `mcp_servers`": not found on `main` — no `mcp_servers` or `mcp_config_ids` text in them (see Purpose E).
- "`usage_count` maintained for assistants only": holds (`management.py:578-593`, `preconfigured_assistants.py:205-216`); skills never.
- "Skills not protected from delete": holds — `mcp_config_service.py:714` checks only `usage_count`.
- "`mcp_config_service` sorts by usage": holds (`:783`, in Python over the whole list, before pagination).
- "Migration/startup per pod; `env.py` imports models": holds for `env.py` (`:82-119`); startup chain not re-read here.
- "Records of the leaderboard/audit use `a.mcp_servers`": holds (`collector.py:580`, `audit_read_repository.py:197,434`).
- "Production audit numbers, rollout facts, Jira comments": unverified (outside repository).
- "The branch `EPMCDME-15629_mcp-assets-count` provides filter plumbing": unverified here (not on `main`; would be settled by `git show` of that branch).
- "Sync mechanism must not fire for the transient copy in `apply_version_to_assistant`": holds as a constraint — `update_assistant_config_fields` is called on both the transient copy (`:428`) and live rollback (`:316`), and `Assistant(**assistant.model_dump())` produces an object with no DB session (`:425`, also `_ask.py:111`).

### Consumers of Changed Contracts

Attribute `Assistant.mcp_servers` / `Skill.mcp_servers` (list of `MCPServerDetails`) and the columns: all file:line consumers are listed under Purposes B and C above. Additional notes:
- Constructors/kwargs: `Assistant(**…)` (`management.py:134`, `bedrock_agent_service.py:821`, `bedrock_agentcore_endpoint_service.py:464`, `assistant_version_service.py:425`, `_ask.py:111`), `Skill(**skill_data)` (`skill_repository.py:351`), `VirtualAssistant(...)` (`virtual_assistant_service.py:153`), `PrebuiltAssistant(...)` (≈40 sites, `prebuilt_assistants.py`).
- `model_dump()` consumers that rely on the key: `assistant_repository.py:222`, `assistant_version_service.py:425`, `_ask.py:111`.
- Column-level filtering: `BaseModelWithSQLSupport._get_list_condition`/`get_field_expression` (`base.py:434-570`) accept any field path; no caller passing `mcp_servers` was found.
- `select(Assistant)` readers (all return rows without joins): `assistant_repository.py:180, 641, 650, 659`, `user_preferences_service.py:98`, `datasource_cleanup.py:47`, `skill_repository.py:650-703`, `conversation_service.py:1128,1190,1298,1936`, `routers/user.py:313`, `external_entities_collector.py:69`, `guardrail_service.py:651`, `scheduler_settings_service.py:625`, `routers/assistant/catalog.py:172`, `assistant_factory.py:130`, `assistant_engine_builder.py:231,276`, `workflows/**/resources.py:366,589`, `analytics/handlers/assistant_handler.py:372`.
- Tests that mention `mcp_servers` (56 files, 424 hits). Heaviest: `tests/codemie/service/tools/test_toolkit_service.py` (49), `tests/codemie/workflows/validation/test_transformers.py` (43; workflow, unaffected), `tests/codemie/service/analytics/handlers/test_mcp_handler.py` (36; ES, unaffected), `tests/external/deployment_scripts/test_preconfigured_assistants.py` (25), `tests/unit/service/mcp/test_workflow_yaml_editor.py` (17), `tests/codemie/service/assistant/test_assistant_version_service.py` (15), `tests/codemie/service/test_skill_service.py` (16), `tests/codemie/service/test_assistant_service_methods.py` (8), `tests/codemie/service/assistant/test_assistant_version_service_critical.py` (8), `tests/codemie/rest_api/routers/test_sub_assistant_mcp_validation.py` (9), `tests/codemie/service/assistant/test_inline_credentials.py` (7), `tests/codemie/service/assistant/test_assistant_version_compare_service.py` (7), `tests/codemie/service/marketplace_management/test_similarity.py` (4).
- `usage_count` of `MCPConfig`: `mcp_config_service.py:317, 415, 714-718, 783, 811-852`; `mcp_config.py:253, 379`; seeding migrations (`b8e7f4d19c3a`, `d5e9f2a3b1c7` insert `usage_count`; irrelevant after drop because they run before).
- API contract: `MCPConfigResponse.usage_count` consumed by the UI (out of scope). OpenAPI baseline test is enterprise-gated (ticket).

### Architecture and Layers Affected

- Models (SQLModel, `rest_api/models`), Alembic (`src/external/alembic`), repositories (`repository/skill_repository.py`, `service/assistant/assistant_repository.py`), services (`assistant_version_service`, `skill_service`, `mcp_config_service`, `marketplace_management`, `leaderboard`, `tools/toolkit_service`), routers (`routers/assistant/*`, `routers/skill.py`, `routers/mcp_config`), deployment scripts (`preconfigured_assistants.py`).

### Integration Points

- Catalog FK target: `mcp_configs` (`mcp_config.py`), varchar id.
- `MCPAccessControlService` (`access_control.py`): `sanitize_for_save`, `validate_on_save`, `validate_on_restore`, `restore_mcp_servers`, `filter_for_runtime`.
- Guardrail assignment table as the nearest "side table synced with an asset".
- Marketplace moderation purge on delete (`assistant.py:1298`).

### Patterns and Conventions

- `BaseModelWithSQLSupport` CRUD (`base.py:371`); models listed in `alembic/env.py`; Alembic revisions are plain files (204 under `src/external/alembic/versions`), data migrations use `sa.text` SQL (`b8e7f4d19c3a`, `s9t0u1v2w3x4_migrate_use_custom_config_field.py` is an earlier `mcp_servers` data migration).
- `table=True` + inherited `SQLField(sa_column=…)` on a shared base; non-table subclasses reuse the same base.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/data/{database-patterns,repository-patterns,database-optimization}.md`, `architecture/layered-architecture.md`, `testing/testing-patterns.md` exist; not read in this run. Ticket, handoff, db-schema docs in the task folder were read.

### Architectural Decisions
Recorded in the ticket: no dual-write, snapshots stay JSON, rolling-update rollout, downgrade rebuilds columns. In code: `assistant.py:1298` docstring on explicit (non-cascade) cleanup.

### Derived Conventions
Side effects after an entity write are explicit calls in the router/service; failures there are sometimes swallowed (moderation purge) and sometimes fail the request (guardrail sync).

---

## 4. Testing Landscape

### Existing Coverage
See "Consumers" for per-file counts. Version service tests: `tests/codemie/service/assistant/test_assistant_version_service*.py`; compare: `test_assistant_version_compare_service.py`, `..._metadata.py`; skills: `tests/codemie/service/test_skill_service.py`; sub-assistants: `tests/codemie/rest_api/routers/test_sub_assistant_mcp_validation.py`; access control: `tests/unit/service/mcp/test_access_control.py`; preconfigured: `tests/external/deployment_scripts/test_preconfigured_assistants.py`; marketplace: `test_entity_adapter_mcp_unchanged.py`, `test_similarity.py`.
No test file for `mcp_config_service` usage_count / filters was opened; `tests/codemie/service/test_mcp_config_linked_counts_postgres.py` and the other files named by the ticket do not exist on this branch (not found in the grep of `tests`).

### Testing Framework and Patterns
pytest; `PG_URL`-gated live Postgres tests exist (`tests/codemie/repository/cli_analytics/postgres/test_live_*.py`, `tests/codemie/service/project/test_live_registration_lifecycle.py`) — structural precedent for the ticket's Postgres-gated tests. Run through WSL/docker with `--skip-enterprise` (user memory).

### Coverage Gaps
No test found for: raw SQL in `audit_read_repository.py`/`leaderboard/collector.py` against the `mcp_servers` column; Alembic upgrade/downgrade round trip; `SkillRepository.update` with `mcp_servers`.

---

## 5. Configuration and Environment

### Environment Variables
`PG_URL` (live tests). Rest not opened.

### Configuration Files
`src/external/alembic/env.py` (model imports, `LOCK TABLE alembic_version`); customer config flags used by access control: `mcpCustomServersDisabled` (`access_control.py:242`).

### Feature Flags and Deployment Concerns
Migrations at app start in each pod; rolling update/blue-green (ticket). `configs/marketplace_management.py:123` weights `mcp_servers` for similarity (field name in the adapter record, not the column).

---

## 6. Risk Indicators

- Shared base: `mcp_servers` is a constructor arg, `model_dump` key and attribute on `AssistantBase`, used by 5 classes and by ≥5 `Assistant(**…)` call sites; no `Relationship` or ORM-hook precedent exists in the repo.
- Detached-instance pattern: entities are loaded in a closed session, mutated, then merged elsewhere (`base.py:532-546`); 15+ `select(Assistant)` readers and the `session.get(Skill)` path load without any join, so each returns an entity unless the read path is changed.
- Writers that rewrite the entity for other reasons (`skill_repository.py:700-713`, `datasource_cleanup.py:46-65`, `skill_repository.py:676`, `assistant_repository.py:416`) — see the sync-mechanism justification which must classify each.
- Two transient copies exist (`assistant_version_service.py:425`, `_ask.py:111`); only the first is named in the ticket.
- `MCPServerDetails` has fields (`settings`, `mcp_connect_auth_token` as `SettingsBase`, `tools`, `integration_alias`, `resolve_dynamic_values_in_arguments`, `allow_user_context`) that the handoff's option/config split does not name; lossless backfill/downgrade depends on where they land. Ticket column list has only `options`/`config`.
- Raw SQL readers (`audit_read_repository.py:197,434`, `collector.py:580`) break at migration time, not at import time; no tests found for them.
- Ticket/handoff references that do not match `main`: `skill_repository` "near line 370" has no MCP code; `compose_filter_functions`/`filter_services` and `mcp_config_ids` do not exist on `main`, so the filter and count read layer is new code plus reuse from an unmerged branch.
- Task statement "plumbing reused from `EPMCDME-15629_mcp-assets-count`" keeps a not-yet-merged external mechanism in the dependency chain (unverified).
- Delete flow: `MCPConfigService.delete` loads then deletes in separate steps (`mcp_config_service.py:709-723`); the atomic guard is new behavior.
- `mcp_config_service.list_configs` sorts and paginates in Python over all configs (`:764-789`); sort-by-sum before pagination changes this.
- Existing mechanism kept in place by a task statement: none (the ticket removes `usage_count` bookkeeping entirely).
- Speculative: the downgrade, the sync mechanism and the per-config ordering/`position` handling each add behavior with no existing test harness; Postgres-only tests (`PG_URL`) are the only way to test the migration.
- Speculative: the 56 test files referencing `mcp_servers` (mostly mocks) may need updates wherever they build `Assistant`/`Skill` objects with `mcp_servers=`.

---

## 7. Summary for Complexity Assessment

The change spans models (new SQLModel tables, `Assistant`/`Skill`/`AssistantBase`), one Alembic revision (create, set-based backfill with dirty-data handling, drop of three columns, tested downgrade), repositories and the base CRUD (`save`/`update`/`delete`, `SkillRepository.create/update/delete`), about 20 service/router readers of `.mcp_servers`, three raw-SQL consumers, the preconfigured-assistants script, and the `MCPConfigService` count/filter/delete/sort layer, which does not exist on `main` (no `mcp_config_ids`, no linked counts). Entry points of writes: assistant create/update/delete/rollback/sub-assistant publish, skill create/update (dict path), preconfigured script. All of them currently write the column through the ORM.

Technically new for this repo: assistants and skills have no child-row tables, no SQLAlchemy relationships, and no ORM event hooks; `mcp_servers` is simultaneously a column, a constructor kwarg and a `model_dump` key on a base class shared by five classes, and entities are routinely detached and merged. Two transient copies must not write rows. The lossless backfill must cover `MCPServerDetails` fields that include nested `SettingsBase` objects, and ids are varchar.

Coverage: heavy mock-based coverage exists for version service, skill service, toolkit service and preconfigured script; no coverage found for raw SQL readers or migrations; a `PG_URL`-gated test pattern exists. Main risk factors: sync-mechanism choice across ≥10 write paths, correctness of hydration on every load path, lossless split of `MCPServerDetails`, downgrade/rollback during a rolling update, and a read layer that is mostly new code.

---

## 8. External References

- `ticket-description-draft.md`, `handoff.md`: resolved and read (task folder). Facts used: 30 acceptance criteria; tables `assistant_mcp_servers` / `skill_mcp_servers` with columns id, asset id (FK CASCADE), `position`, `mcp_config_id` (FK RESTRICT, nullable), `enabled`, `use_custom_config`, `name`, `options` jsonb, `config` jsonb; indexes on `mcp_config_id` and (asset id, position); snapshots `assistant_configurations` stay JSON; link rule `enabled AND mcp_config_id AND NOT use_custom_config`; delete rule on every sync write (custom copy loses the missing id, non-link with missing config not stored, logged); rollout and downgrade decisions; Alembic head `b7e2d4f6a8c1`.
- `db-schema-before.md`, `db-schema-after.md`: named by the task, not opened in this run.
- Jira EPMCDME-16490, MR notes 2502118/2502419/2503314, MR codemie!4439, branch `EPMCDME-15629_mcp-assets-count`: outside the repo checkout; unverified.
