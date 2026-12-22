# Technical Research

**Task**: schedulers scope visibility list (EPMCDME-18276)
**Generated**: 2026-12-08
**Research path**: filesystem

---

## 1. Original Context

Ticket EPMCDME-18276, child of EPMCDME-18147; backend only.

# Schedulers List: Scope and Visibility on the Backend

## Context
- The scheduler list is served by its own list service, separate from the one the unified Integrations list uses. It accepts a User or Project owner type, or none.
- A scheduler row in the list carries no scope. The row stored for it does (User or Project), but the list item and the response of the enable/disable action omit it.
- With no owner type, platform admins and maintainers receive every user's User schedulers. With the User owner type, everyone, admins included, receives only their own. Project schedulers are returned to every member of the project, not only to its admins.
- The Project and Resource filter options are built from every scheduler in the user's projects, with no scope or owner condition, and are cached per set of projects.
- The Python SDK reads the same list and sends the owner type; callers with no owner type exist.

## Story
As a user of the Schedulers page, I want the scheduler list to say which scope each scheduler belongs to and to offer an All view that contains only what I am permitted to see, so that the page can show User and Project schedulers together without exposing anyone else's.

## Background
The unified Schedulers page needs three things from the backend: a scope on every scheduler, an All view that is safe for admins, and filter options that do not reveal other people's personal schedulers. Existing callers, such as the SDK, must keep working unchanged.

## Acceptance Criteria
- AC1: Given any scheduler returned by the list, when the response is read, then it states whether the scheduler is a User or a Project scheduler.
- AC2: Given a user enables or disables a scheduler, when the response comes back, then it carries the same scope statement as the list does.
- AC3: Given a user who administers at least one project, or a platform admin, when they request the All view, then they receive their own User schedulers plus the Project schedulers of the projects they administer (platform admin: all projects) and nothing else.
- AC4: Given any user, including an admin or maintainer, when they request the User view, then they receive only their own User schedulers.
- AC5: Given a user who administers at least one project, or a platform admin, when they request the Project view, then they receive only the Project schedulers of the projects they administer (platform admin: all projects).
- AC6: Given a user who administers no project, when they request All, User or Project, then All and User return only their own User schedulers and Project returns none.
- AC7: Given the user chose a scope, when the Project and Resource filter options are requested for that scope, then an option is returned only if a scheduler the user can see in that scope uses it, and no option reveals another user's User scheduler.
- AC8: Given a client that makes no scope request, such as the Python SDK, when it lists schedulers, then it receives the same schedulers as before this change.
- AC9: Given a user asks to enable, disable or delete a scheduler whose scope they are not permitted to change, when the request is made, then it is refused and the scheduler is unchanged.

## Out of Scope
- NG1: Changing who may create, edit, delete or run a scheduler, or the permission rules of either scope. Only list and filter-option visibility changes.
- NG2: Moving the scheduler list onto the shared settings list used by Integrations.
- NG3: Any change to scheduler run history, the schedule definition, or what a scheduler executes.
- NG4: The Schedulers page itself (UI child).

## Decisions
- D1: Which projects feed All and Project? -> Administered projects only (platform admin: all); users who administer no project see only their own User schedulers.
- D2: What does All contain? -> The user's own User schedulers plus the Project schedulers of administered projects; never other users' User schedulers, even for admins.
- D3: Do clients that send no scope see a change? -> No; their results stay as they are today. All is a separate, explicit request.
- D4: Are filter options limited to the selected scope? -> Yes (AC7).

## Open Questions
- None

## Constraints
- This child lands before the UI child, which depends on the scope on each row and on the All view.
- To confirm: whether deleting a Project scheduler is permitted through the Project setting rules in the backend today (the page currently deletes through the User setting path only). AC9 depends on it.
- The Python SDK model gets an additional optional scope on the list item; no SDK change is required here.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: list schedulers, with a scope per row, filtered by who may see them**
- `src/codemie/rest_api/routers/schedulers.py:56-80` `GET /v1/schedulers`: query params `page`, `pageSize`, `search`, `resourceType`, `projectId[]`, `resourceId[]`, `status`, `lastRunStatus`, `ownerType` (free string, no enum or whitelist); passes straight to the service with `user`. No logic in the router.
- `src/codemie/service/settings/scheduler_settings_service.py:644` `list_schedulers`: raw SQL on `codemie.settings s` (plus lateral join to last run in `scheduler_runs`), count + page query ordered by `s.id`, then loads `Settings` rows by id and maps through `_build_scheduler_item` (`:507`).
- `_build_list_filters` `:591-641`. For a non-admin/maintainer it adds `s.project_name = ANY(user.project_names)` (or `1=0` if none). Admin/maintainer get no project condition. Then optional projectId/resourceType/resourceId/search/status/lastRunStatus conditions, then `_apply_owner_filter`.
- `_apply_owner_filter` `:578-588`:
  - no `owner_type`: non-admin gets `(setting_type='PROJECT' OR user_id=caller)`; admin/maintainer get no condition, so every user's USER rows in all projects (matches the Context).
  - `owner_type`: `setting_type = upper(owner_type)`; when it equals `USER` and a user is given, also `user_id = caller` (admins included). A `PROJECT` value applies only the project-membership condition above, so any project member sees all PROJECT rows (matches the Context).
- `_build_scheduler_item` `:507-562` builds `SchedulerListItem` (`rest_api/models/scheduler_run.py:87`: `id, name, resource, project, schedule, isEnabled, lastRun`). No scope field. `setting.setting_type` is available on the `Settings` row but not read.
- Stored scope: `Settings.setting_type` (`SettingType.USER|PROJECT`, `rest_api/models/settings.py`); `None` is treated as USER elsewhere (`scheduler_settings_service.py:838`, `project_settings.py:248,256`). PROJECT rows store the creator's `user_id`, so `user_id` does not separate scopes. Datasource schedules choose the type by `datasource_schedule_type` (`scheduler_settings_service.py:48`).
- Callers of the list path: only `routers/schedulers.py` (grep of `list_schedulers`, `_build_scheduler_item`, `_build_list_filters`); tests in `tests/codemie/rest_api/routers/test_schedulers.py` and `tests/codemie/service/settings/test_scheduler_settings_service_class.py` (also `..._stagger.py`).

**Purpose B: enable/disable response carries the scope**
- `routers/schedulers.py:83-85` `PATCH /v1/schedulers/{id}` (`response_model=SchedulerListItem`) -> `SchedulerSettingsService.patch_is_enabled` `:843-865`, which returns `_build_scheduler_item(setting)` (no `last_run`). The same builder serves list and patch, so both omit scope today.

**Purpose C: filter options**
- `GET /v1/schedulers/filter-options` `routers/schedulers.py:51-53` (takes no query params) -> `get_filter_options(user)` `scheduler_settings_service.py:789-828`.
- Source rows: `_fetch_all_scheduler_settings` `:723-734`: every SCHEDULER row; non-admin limited to `project_name IN user.project_names`; no `setting_type` or owner condition. Admin/maintainer: all rows of all projects.
- Cache: class-level dict `_filter_options_cache` `:719`, TTL 60 s `:720`, per process. Key is the string `"admin"` for admin/maintainer/None user, else `frozenset(user.project_names)` (`:796`). The key has no user id, scope or admin-project set, and is shared by all users with the same projects.
- Resource names: `_build_resource_name_map` `:768` batch-resolves names via `IndexInfo.get_by_ids`, `Assistant.get_by_ids(user, ...)` (permission-checked) and `WorkflowConfig.get_by_ids`. It takes the settings list as input.
- Only consumer: the router; tests in `test_schedulers.py`, `test_scheduler_settings_service_class.py`.

**Purpose D: who may change or delete a scheduler**
- Enable/disable: `_ensure_can_write` `:831-840`. `is_admin_or_maintainer` returns immediately (any scope, any owner). Otherwise `ProjectSetting` for PROJECT rows (WRITE roles: owner by `user_id`, `is_managed_by` = `project_name in user.admin_project_names`, ADMIN) or `UserSetting` for others (WRITE: owner only), checked through `Ability` (`core/ability.py:173-182`). Refusal: `raise_forbidden("update")`. The check runs before any change.
- Delete via User path: `DELETE /v1/settings/user/{id}` `routers/user_settings.py:270-301`. `get_setting_ability(..., SettingType.USER)` (`service/settings/settings.py:313`) always wraps the row as `UserSetting`, whatever its stored type. DELETE is `OWNED_BY` only, so only the row's `user_id` can delete, including a PROJECT scheduler they created; a project admin who did not create it is refused (`raise_access_denied("delete")`); the User path has no admin/maintainer bypass.
- Delete via Project path: `DELETE /v1/settings/project/{id}` `routers/project_settings.py:210-244`: `_check_permission(user, setting.project_name)` (`:310`: admin/maintainer, or `user.is_application_admin(project)`), then `_ensure_personal_setting_deletable` `:253`: admin/maintainer pass; otherwise a USER-typed row is refused unless `user_id == user.id`. A PROJECT row is deletable by a project admin or platform admin. The route does not check the stored `setting_type` is PROJECT. This answers the ticket's "To confirm": the Project path does permit deleting a Project scheduler for project admins and platform admins.
- Create/update validation for SCHEDULER on both paths: `validate_scheduler_request` (`user_settings.py:171,214`, `project_settings.py:100,263`).

**Purpose E: who is a project admin / platform admin / maintainer**
- `User` (`rest_api/security/user.py`): `project_names`, `admin_project_names` (`:114`), `is_admin`, `is_maintainer`; `is_admin_or_maintainer` -> `permissions.is_admin_or_maintainer` (`rest_api/security/permissions.py:20`, requires real bool `is_admin`/`is_maintainer`); `is_applications_admin` = any admin project or admin/maintainer (`:163`); `is_application_admin(name)` (`:166`). The existing scheduler code uses `is_admin_or_maintainer` as "platform admin", so it treats the maintainer like the admin. The ticket's AC3/AC5 text says "platform admin"; the code has one combined check and `is_admin` alone.
- The existing list code reads `project_names` only; `admin_project_names` is not used anywhere in `scheduler_settings_service.py`.

**Other touched code**
- `rest_api/models/scheduler_run.py:69,87,97,223` model classes (`ProjectRef`, `SchedulerListItem`, `SchedulersPaginatedResponse`, `SchedulerFilterOptions`). `SchedulerRunListItem` (`routers/schedulers.py:91-115`) has no scope and is run history (NG3).
- `triggers/bindings/cron.py` and `cron_project_guard.py` run schedulers; not on the list path.

### Decisions Already in the Code
- Convention: scope = `Settings.setting_type`, `None` read as USER. Visible in `scheduler_settings_service.py:838`, `project_settings.py:248,256`.
- Convention: list filtering is raw SQL in `_build_list_filters`/`_apply_owner_filter`, while filter options use an ORM select; the two apply different visibility rules and do not share code.
- Decision: `ownerType` is an unvalidated string (`routers/schedulers.py:66`); an unknown value matches no rows (`setting_type = 'X'`). No recorded reason.
- Decision: "no owner type" for admins = everything, and for non-admins = PROJECT rows plus own USER rows. Prior task docs: `docs/superpowers/tasks/2026-11-23-epmcdme-17688-scheduler-list-personal-rows/` (ticket text on non-admin personal rows), `2026-09-15-epmcdme-14805-scheduler-owner-type-filter/`, `2026-11-24-epmcdme-17681-scheduler-patch-authz/` (the origin of `_ensure_can_write`). Note the 17688 analysis describes non-admins seeing other members' USER rows; the current `_apply_owner_filter` already restricts them, so that part appears implemented, while the admin branch still returns everyone's USER rows.
- Stored in one direction: project admin set is `user.admin_project_names` (a list on the request user), while the list SQL takes `project_names`. The All view needs `(setting_type='USER' AND user_id=caller) OR (setting_type='PROJECT' AND project_name IN admin set)`; no such predicate exists today.
- Filter-options cache key omits anything beyond the project set; today that is safe only because the result does not depend on the user.

### Task Statements Checked Against the Code
- "list service separate from Integrations list": holds (`SchedulerSettingsService.list_schedulers`, raw SQL); NG2 keeps this mechanism in place (consumer: `routers/schedulers.py` only).
- "accepts User or Project owner type, or none": holds, but any string is accepted (`routers/schedulers.py:66`).
- "list item and enable/disable response omit scope": holds (`SchedulerListItem` has no scope; `_build_scheduler_item` serves both).
- "no owner type: admins and maintainers receive every user's User schedulers": holds (`:578-583`).
- "User owner type: everyone, admins included, own only": holds (`:586-588`).
- "Project schedulers returned to every member": holds (project membership condition `:597-603`; no admin-project condition).
- "filter options built from every scheduler in the user's projects, no scope or owner condition, cached per set of projects": holds (`:723-734`, `:796`). For admin/maintainer, it is all projects under key `"admin"`.
- "Python SDK reads the same list and sends owner type": unverified (SDK is outside this repo; not in reach). Settle by reading the SDK source.
- "callers with no owner type exist": no caller in this repo besides the router; in-repo tests cover the no-owner path.
- "page currently deletes through the User setting path only": unverified (UI outside this repo). The backend facts for it are in Purpose D.
- "Whether Project-setting rules permit deleting a Project scheduler": holds, see Purpose D.
- D3/AC8 (no-scope callers unchanged): keeps the current no-owner-type behaviour in place (admin: all rows; non-admin: PROJECT rows in own projects plus own USER rows) with its test coverage.
- AC9 vs NG1: the existing rules differ per path. Patch lets any admin/maintainer change any row; User-path delete lets only the row's creator delete (admin bypass absent); Project-path delete lets project admins and admin/maintainer delete a PROJECT row. NG1 keeps these rules in place.
- AC3/AC5 "platform admin": code has `is_admin` and `is_maintainer` separately but all scheduler checks use the combined `is_admin_or_maintainer`.

### Consumers of Changed Contracts
- `SchedulerListItem` (new scope field): `routers/schedulers.py:83` (PATCH response model), `SchedulersPaginatedResponse.items`, `_build_scheduler_item` (2 callers in the service: list and patch), tests (`test_schedulers.py`, `test_scheduler_settings_service_class.py`, `..._stagger.py:4 hits`). The Python SDK model and the UI read the JSON (out of repo).
- `ownerType` query parameter: only `routers/schedulers.py:66`; passed to `_apply_owner_filter`; tests assert on it (21 hits in `test_schedulers.py`, 26 in the service class test across `owner_type`/`filter_options`).
- `get_filter_options(user)` signature and cache `_filter_options_cache`: only the router and the service tests. `_fetch_all_scheduler_settings` and `_build_resource_name_map` are used only inside `get_filter_options`.
- `_build_list_filters` signature (positional args incl. `owner_type`, `user`): list service and tests.

### Architecture and Layers Affected
- Router (`rest_api/routers/schedulers.py`) -> service (`SchedulerSettingsService`, static methods; raw SQL via `Settings.get_engine()`) -> model (`rest_api/models/scheduler_run.py` Pydantic response models; `Settings` SQLModel). No separate repository layer for the list; `scheduler_run_repository.py` serves run history only.

### Integration Points
- `User` (auth dependency `authenticate`), `Ability`/`ProjectSetting`/`UserSetting`, `Assistant.get_by_ids(user, ...)`, `IndexInfo`, `WorkflowConfig`, PostgreSQL `codemie.settings` and `codemie.scheduler_runs`.

### Patterns and Conventions
- Camel-case response fields in the scheduler models (`isEnabled`, `nextRunAt`), camel-case query aliases (`ownerType`, `pageSize`).
- `raise_forbidden(action)` / `raise_not_found` from `rest_api/routers/utils.py` for refusals.
- Static-method service with lazy in-function imports; class-level in-process TTL cache.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/` exists (AGENTS.md index); relevant: `api/rest-api-patterns.md`, `api/endpoint-conventions.md`, `architecture/service-layer-patterns.md`, `development/security-patterns.md`, `testing/testing-patterns.md`. None is scheduler-specific. Not read in depth (the task is covered by the source above).

### Architectural Decisions
- Prior task folders under `docs/superpowers/tasks/` for schedulers (2026-09-09 epmcdme-10682, 2026-09-15 owner-type filter and cross-project visibility, 2026-10-21 multi-project filter, 2026-10-22 ownership, 2026-11-23 personal rows, 2026-11-24 patch authz) record the history of the current rules.

### Derived Conventions
- See Section 2, Patterns and Conventions.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/rest_api/routers/test_schedulers.py` (router; 21 hits for owner_type/filter options).
- `tests/codemie/service/settings/test_scheduler_settings_service_class.py` (list filters, owner filter incl. admin with User type, filter options, patch authz; 26 hits).
- `tests/codemie/service/settings/test_scheduler_settings_service_stagger.py` (item builder).
- Delete routes: not in the scheduler test files; settings router tests were not enumerated.

### Testing Framework and Patterns
- pytest; service tests construct `Settings` objects and mocked users (`is_admin_or_maintainer`, `project_names`); the list SQL is asserted through the built conditions/params.

### Coverage Gaps
- No test of admin-project-based visibility (`admin_project_names` is not used by the list).
- No test of filter-option cache isolation by user/scope, and none that exercises the SQL against a real database.
- Scheduler delete via `/settings/user` and `/settings/project` has no scheduler-specific test here.

---

## 5. Configuration and Environment

### Environment Variables
- None specific to the list. `config.TIMEZONE` is used for datasource schedules.

### Configuration Files
- None found governing the list or filter options.

### Feature Flags and Deployment Concerns
- None found. The filter-options cache is per process (class dict, 60 s TTL), so with several pods each keeps its own copy.

---

## 6. Risk Indicators

- Speculative: the All view needs a per-user predicate (own USER rows OR PROJECT rows in `admin_project_names`), a new shape next to the existing `project_names` condition at `scheduler_settings_service.py:597-603`; admin/maintainer need an unconditional PROJECT part but a caller-restricted USER part.
- Speculative: filter options become scope- and user-dependent, so the cache key `frozenset(project_names)` / `"admin"` (`:796`) would no longer identify a result; the same key is shared by users with equal projects.
- Existing mechanism kept in place: the no-scope list behaviour for SDK callers (admin sees every user's USER rows) and the single `is_admin_or_maintainer` check; see Task Statements.
- `ownerType` is an unvalidated free string; how "All" is requested is not defined in the ticket (new value, new parameter or enum) and the router, service, and tests all pass the string through.
- AC9 vs current rules: `_ensure_can_write` lets any admin/maintainer toggle any scheduler (including another user's USER row); User-path delete has no admin bypass but allows a project creator to delete a PROJECT row they no longer administer; Project-path delete does not verify the row is PROJECT-typed. NG1 forbids changing the rules; what AC9 refuses beyond today is not stated.
- Maintainer vs platform admin: ticket says "platform admin"; code groups maintainer with admin.
- `setting_type` may be `None` on stored rows (treated as USER elsewhere); the SQL `setting_type = 'USER'` condition would not match a NULL.
- SDK/UI behaviour is outside the repo (unverified).

---

## 7. Summary for Complexity Assessment

The change sits in three files of one slice: the Pydantic response models (`rest_api/models/scheduler_run.py`), `SchedulerSettingsService` (item builder, owner/visibility SQL, filter options and cache), and the router for the `ownerType` input; no new tables, repository or migration were found necessary in what exists (scope is already stored in `Settings.setting_type`). Layers: router -> static service with raw SQL -> models; one purpose-built area with a single in-repo consumer for each changed contract.

Novelty is moderate: the list currently knows only `project_names`, and the project-admin set (`User.admin_project_names`) and the `setting_type`-by-caller predicate are new to this service. The filter-options path is a separate ORM query with its own per-process cache, so the visibility rule exists in two places. Permission rules for patch and delete already exist on three paths with different outcomes, which AC9 must be reconciled with under NG1.

Test posture: dedicated scheduler router and service tests exist (about 47 owner-type/filter-option references), all mocking the user and asserting conditions rather than running SQL; nothing covers admin-project visibility, cache isolation, or scheduler delete. Key risks: the cache key, the All request shape, null `setting_type`, and the AC9 interpretation.

---

## 8. External References

None named by the task. The Python SDK and the Schedulers UI are mentioned but no path was given; neither is in this repository, so their behaviour is unverified.
