# Technical Research

**Task**: datasource scheduler integration project sharing
**Generated**: 2026-10-22
**Research path**: filesystem (codegraph tool not available; research done directly with Bash/Read, no Explore subagents)

---

## 1. Original Context

Ticket EPMCDME-16243, Story: "Fix scheduler integration ownership logic to respect datasource project-sharing settings. Scheduler integrations created for a datasource are always created as a user integration, regardless of whether the datasource is shared with a project. Derive the scheduler's integration type (user vs project) from the datasource's sharing state. Scenarios: (1) create shared datasource with scheduler -> project integration under that project; (2) create non-shared datasource with scheduler -> user integration under the current project; (3) update non-shared -> shared: delete existing scheduler and re-create as project integration; (4) update shared -> non-shared: delete and re-create as user integration; (5) change datasource project: delete and re-create scheduler under new project applying same shared/non-shared logic. Acceptance: project members see scheduler on datasource page when datasource is shared with their project; no duplicate/orphaned scheduler integrations after sharing-state or project change; existing scheduler functionality (reindexing trigger, cron execution) not regressed. Affected areas: datasource creation flow, update flow (sharing toggle), project-change flow, scheduler integration creation/deletion backend logic."

---

## 2. Codebase Findings

### Existing Implementations
- `src/codemie/service/settings/scheduler_settings_service.py` - `SchedulerSettingsService` (core):
  - `handle_schedule(user_id, project_name, resource_id, resource_name, cron_expression, resource_type, timezone)`: non-empty cron -> `create_or_update_schedule`; empty/None -> `delete_schedule`. No sharing param.
  - `create_or_update_schedule` -> `_find_schedule_by_resource_id(user_id, project_name, resource_id)` -> update in place, else `_create_new_schedule`.
  - `_create_new_schedule` (the bug): hardcodes `setting_type=SettingType.USER, is_global=False`, alias `Schedule_<resource_name>`, credential_values: schedule, resource_type, resource_id, is_enabled, optional timezone.
  - `_find_schedule_by_resource_id` and `delete_schedule(resource_id, user_id)` filter by `user_id` (+ project_name for find) + `CredentialTypes.SCHEDULER` + alias prefix `Schedule_` + credential `resource_id`. `delete_schedule` does NOT filter by project and returns only the first match. `Settings.get_all_by_fields` scan then Python filter.
  - `get_scheduler_settings_for_datasources(user_id, datasource_ids)`: filters by `user_id` only, so schedules owned by another user (e.g. project-type created by someone else) are not shown to project members. Called from `src/codemie/service/index/index_service.py:~326-329` (datasource page cron display). Likely the acceptance-criteria visibility gap.
  - `delete_integrations_by_resource(resource_id, project_name, credential_type)` uses `Settings.find_by_resource_id` (JSONB containment, project-scoped, no user/type filter); used on datasource delete (`rest_api/models/index.py:~1325`), assistant delete (`models/assistant.py:~1131`), workflow delete (`service/workflow_service.py:~97`). Reusable for "delete all schedulers for this datasource in old project" (but deletes all matching including non-`Schedule_` alias).
  - List/filter side (`list_schedulers`, `_apply_owner_filter`, `get_filter_options`, `_build_scheduler_item`) already knows owner_type user/project (EPMCDME-14805 plan in `docs/superpowers/tasks/2026-09-15-epmcdme-14805-scheduler-owner-type-filter/`).
- `src/codemie/rest_api/models/settings.py`: `Settings` (SQLModel), `SettingType` {USER, PROJECT}, `setting_type`, `is_global`, `user_id`, `project_name`, `find_by_resource_id`, `check_alias_unique` (project-type uniqueness is per project+alias; user-type per project+user+alias - alias collision risk when recreating).
- `src/codemie/rest_api/routers/index/_common.py:59-84` - `_update_datasource_scheduler(user_id, index_info, cron_expression, timezone)`: router-side wrapper calling `handle_schedule` with `index_info.project_name`; has `index_info` so `project_space_visible` is accessible here. Also `_validate_project_change` (line ~165).
- `src/codemie/datasource/base_datasource_processor.py:340-390` - `_create_or_update_scheduler(cron_expression, timezone)`: processor-side wrapper (create flow and reindex); uses `self.user.id`, `self.index.project_name`; returns early if cron is None (preserves existing). Called at line ~195 (base), `file/file_datasource_update_processor.py:250`, `code/code_datasource_processor.py:201,236`, `svn/svn_index_service.py:97`, `routers/index/code_repositories.py:214,297`. `sharepoint/sharepoint_datasource_processor.py:306` overrides it with signature lacking `timezone` (existing inconsistency).
- Update routers calling `_update_datasource_scheduler` only when `cron_expression_provided`: `code_repositories.py:277,385`, `_repository_support.py:220`, `kb_azure_devops.py:129,239`, `kb_git_faq.py:208`, plus kb_atlassian, kb_google, kb_xwiki, kb_sharepoint, kb_files (all in `src/codemie/rest_api/routers/index/`).
- `src/codemie/rest_api/models/index.py`: `IndexInfo.project_space_visible` (default True at lines 215/312; the sharing flag); `update_index(...)` (line ~888) applies `project_space_visible` and `project_name` change (calls `_reindex_to_new_project` for knowledge_base/llm_routing) but has NO scheduler handling; `delete()` (~1325) removes scheduler/webhook via `delete_integrations_by_resource`. Sharing semantics: `is_shared_with`/visibility at lines ~1039, 1352 (`project_name in user.project_names and project_space_visible`).
- Execution side (must not regress): `src/codemie/triggers/bindings/cron.py`, `triggers/actors/assistant.py`, `triggers/node_controller.py`, `service/scheduler_run_service.py`, `rest_api/routers/schedulers.py` (reads credential_values; check whether cron loader filters on setting_type/user_id).

### Architecture and Layers Affected
- API/router: `rest_api/routers/index/*` (create/update handlers, `_common.py` helper, project-change validation).
- Service: `SchedulerSettingsService`.
- Domain/model: `IndexInfo.update_index`, `Settings`.
- Datasource processors: `BaseDatasourceProcessor._create_or_update_scheduler` and overrides.
- DB-Persistence: `settings` table (Postgres, JSONB credential_values). No schema change expected (setting_type already exists).

### Integration Points
- Scheduler cron trigger engine reads SCHEDULER settings (triggers/bindings/cron.py) - ownership/user_id determines run identity; verify project-type settings are handled.
- Datasource list/detail response (`index_service.py`) merges cron from scheduler settings.
- Scheduler list UI endpoints (`/schedulers`) with owner_type filter.
- Datasource/assistant/workflow delete cleanup.

### Patterns and Conventions
- Static-method service class, `Settings.save()/update()/delete()` active-record style, `flag_modified` for JSONB, wrappers swallow errors in processor but not in router helper.
- `cron_expression_provided` via `model_fields_set` distinguishes omitted vs empty (delete).
- Project-type settings: `setting_type=PROJECT`, uniqueness by project+alias (see `Settings.check_alias_unique`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- No scheduler-specific guide in `.ai-run/guides/`. Relevant: `architecture/service-layer-patterns.md`, `data/repository-patterns.md`, `development/error-handling.md`, `testing/testing-service-patterns.md`. Prior scheduler work docs: `docs/superpowers/tasks/2026-09-15-epmcdme-14805-scheduler-owner-type-filter/plan.md`, `docs/stories/2026-09-28-scheduler-list-timestamp-timezone-consistency.md`.

### Architectural Decisions
- Index-router schedules are distinguished from other SCHEDULER settings only by alias prefix `Schedule_` (comment in service docstrings).

### Derived Conventions
- Sharing state = `IndexInfo.project_space_visible`; ownership type derived from it must be computed at every scheduler write site.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/settings/test_scheduler_settings_service.py`, `test_scheduler_settings_service_class.py`
- `tests/codemie/datasource/test_base_datasource_processor.py`, `tests/codemie/datasource/file/test_file_datasource_update_processor.py`
- `tests/codemie/rest_api/routers/test_index.py`, `test_index_idempotency.py`, `test_contract_baseline.py` (these reference `handle_schedule` / `_update_datasource_scheduler` / `_create_or_update_scheduler`; signature changes will break mock assertions).

### Testing Framework and Patterns
- pytest, unittest.mock patching of `SchedulerSettingsService`/`Settings`; per guides `.ai-run/guides/testing/`.

### Coverage Gaps
- No tests for project-type scheduler creation, sharing toggle transitions, or project change scheduler migration (new). `update_index` has no scheduler logic tests.

---

## 5. Configuration and Environment

### Environment Variables
- `config.TIMEZONE` default for schedules (used in `get_scheduler_settings_for_datasources`). No new env vars expected.

### Configuration Files
- None specific.

### Feature Flags and Deployment Concerns
- No flags. No migration needed for new schedules, but existing user-type schedules on already-shared datasources remain wrong (consider backfill/lazy fix; out of stated scope).

---

## 6. Risk Indicators

- No codegraph available; analysis based on grep/reading; call-site list may be incomplete (check kb_atlassian, kb_google, kb_xwiki, kb_sharepoint, kb_files for scheduler wrapper use).
- Scheduler wiring is duplicated: router helper `_update_datasource_scheduler` AND processor `_create_or_update_scheduler` both call `handle_schedule`; both must derive sharing type, plus SharePoint override has a diverging signature.
- Sharing toggle (`project_space_visible`) and project change are applied in `IndexInfo.update_index`, which has no scheduler hook; schedule re-creation must also happen when cron is NOT provided in the request (current code only touches scheduler if `cron_expression_provided`), so the existing cron must be read from the existing schedule before delete and re-created. Timezone/is_enabled must be preserved.
- Project change leaves old-project scheduler orphaned today: lookups key on (user_id, project_name); `delete_schedule` ignores project and returns first match; must delete in OLD project before/with `project_name` mutation.
- `delete_schedule` and `get_scheduler_settings_for_datasources` are user_id-scoped: project-type schedules created by another user would not be found/deleted/displayed for other members - needs project-aware lookup (acceptance criterion: members see scheduler).
- Cron execution engine (`triggers/bindings/cron.py`, `triggers/actors/assistant.py`) may assume user-owned settings (user_id for run identity/permissions); project-type scheduler must still execute reindex - verify.
- Alias uniqueness (`Settings.check_alias_unique`) for project-type per project+alias: recreating can collide if delete does not precede create; `knowledge_base` reindex-to-new-project with name collision.
- Non-atomic delete-then-create (no transaction across Settings ops) can leave missing scheduler on failure; processor path swallows errors.
- Security-sensitive: ownership/permissions of project-level settings (who may edit/delete project integrations).
- Many call sites and existing mock-based tests asserting `handle_schedule` kwargs.

---

## 7. Summary for Complexity Assessment

The change spans API/router helpers (`_common.py` and about 10 index routers), datasource processors (`BaseDatasourceProcessor._create_or_update_scheduler` plus SharePoint override and code/svn/file callers), the `SchedulerSettingsService` service (create, find, delete, and lookup for display), and `IndexInfo.update_index` (sharing toggle and project change). No DB schema change is needed, because `Settings.setting_type` already supports USER/PROJECT. The likely file change surface is 5-10 source files, with most edits concentrated in `scheduler_settings_service.py`, `_common.py`, `base_datasource_processor.py` and `index.py`. Test updates touch 4-5 existing test files plus new tests.

Novelty is moderate. It follows existing patterns (static service methods, Settings active record), but introduces lifecycle transitions (delete and re-create on sharing or project change). It also requires making lookups and deletes project-aware rather than user-scoped. The main hazard is that transitions are triggered in `update_index`, which currently ignores schedulers and is invoked from many routers, so the trigger point must be centralized to avoid inconsistent behavior across datasource types. The cron execution path must be verified for project-type settings to avoid regressing reindex triggering.

Test coverage is mixed. The scheduler service and base processor have unit tests, but the sharing and project-change transitions have none. The existing router tests mock `handle_schedule` and will need updating if its signature changes. Risk factors for scoring are: multiple entry points, user-scoped lookup assumptions, non-atomic delete and re-create, a permissions-adjacent concern (project-level integrations), and the absence of a scheduler guide. Overall this is moderate complexity, with medium risk.
