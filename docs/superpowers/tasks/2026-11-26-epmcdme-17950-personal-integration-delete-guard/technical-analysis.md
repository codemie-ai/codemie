# Technical Research

**Task**: project settings integrations delete authorization personal USER setting owner check Project Admin litellm credentials cache
**Generated**: 2026-11-26
**Research path**: codegraph

---

## 1. Original Context

Fix a validated authorization gap in the CodeMie backend (repo codemie). DELETE /v1/settings/project/{setting_id} (delete_project_setting in src/codemie/rest_api/routers/project_settings.py) loads the Settings row by id with no setting_type filter and authorizes only with _check_permission(user, setting.project_name), i.e. platform admin/maintainer or Project Admin of the row's project. It has no owner check, so a Project Admin of project A can delete another user's personal (setting_type=USER) integration stored under project A, if they know its id. Validated locally on 2026-11-26: as Project Admin of A, DELETE of a member's personal integration under A returned 200 and the integration disappeared from the owner's list. Same Project Admin got 403 on PUT of that row, 403 on DELETE of a personal row under project B, 401 on DELETE via /v1/settings/user/{id}; project list endpoints (GET /v1/settings/project, /v1/settings, /v1/settings/user/available, UI Integrations page) do not show personal rows to the Project Admin. update_project_setting already guards this via _ensure_personal_setting_owner (added in EPMCDME-17686, personal-to-project conversion). Secondary defect: SettingsService.delete_setting calls _clear_litellm_user_credentials_cache_if_needed with user_id=caller's id (user_id or setting.user_id), so deleting someone else's personal LiteLLM integration leaves the owner's credentials cache stale. Desired: only the owner may delete a personal row via the project route (match update behavior); project-type rows in the admin's own project keep working; other projects stay 403. New Task to be created under Jira Story EPMCDME-17676 ([G0] Repairs of the legacy defects before the T6 checks, parent Epic EPMCDME-17675), sibling of EPMCDME-17686.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: only the owner may remove a personal (USER) integration reached through the project route**
- `src/codemie/rest_api/routers/project_settings.py:216` `delete_project_setting` (DELETE `/v1/settings/project/{setting_id}`). Order today: `Settings.get_by_id` (220) -> `_check_permission(user, setting.project_name)` (221) -> `SettingsService.is_budget_integration_hidden_from` (222) -> `BedrockOrchestratorService.delete_all_entities` (226) -> `SettingsService.delete_setting(credential_id, user_id=user.id)` (229). No `Ability` check, no setting_type check, no owner check. `KeyError` mapped to 404; other exceptions are not wrapped. Logs `project_setting_deleted` at 239.
- `project_settings.py:301` `_check_permission`: platform admin/maintainer returns True; otherwise `user.is_application_admin(project_name)` else 403 "Access denied". Same helper gates create (99) and the project-change leg of update (170).
- `project_settings.py:246` `_ensure_personal_setting_owner(setting, user, project_changed)`: `stored_type = setting.setting_type or SettingType.USER`; if USER and (`user_id` empty or != caller) -> `raise_forbidden("convert" if project_changed else "update")`. Null type is treated as USER; empty/missing owner is denied; there is no admin/maintainer bypass. Only caller: `update_project_setting:161`. The action string is the only caller-specific part (`raise_forbidden("delete")` already exists at line 223 for the budget-hidden check).
- `update_project_setting:147-207` (reference behaviour to match): `get_setting_ability(PROJECT)` + `Ability(user).can(WRITE)` -> `Settings.get_by_id` -> `_ensure_personal_setting_owner` -> budget-hidden check -> validation -> project-change `_check_permission`.
- `src/codemie/rest_api/models/settings.py:449` `ProjectSetting` ability: `is_owned_by` = `user_id == user.id`; `is_managed_by` = project in `user.admin_project_names`; `is_shared_with` = project in `user.project_names`. This is why a Project Admin passes the WRITE ability check on a personal row under their project and the owner guard is what stops them (test at `tests/.../test_project_settings.py:309`).
- `models/settings.py:432` `UserSetting` ability: owner-only (`user_id` non-empty and equal). Used by the user route.
- `src/codemie/rest_api/routers/user_settings.py:276` `delete_user_setting` (DELETE `/v1/settings/user/{setting_id}`): `get_setting_ability(USER)` + `Ability.can(DELETE)` -> `delete_all_entities` -> `SettingsService.delete_setting(credential_id, user_id=user.id)`. Owner-only by ability; observed 401 for the Project Admin per the task.
- Storage: `Settings` (`models/settings.py:466`) has `user_id`, `project_name`, `setting_type` (USER/PROJECT). `Settings.get_by_project_names` (494) filters `setting_type == PROJECT`, `Settings.get_by_user_id` (485) filters `setting_type == USER`; this is why list endpoints do not show personal rows to the admin.

**Purpose B: removing a personal LiteLLM integration clears the owner's cached credentials**
- `src/codemie/service/settings/settings.py:575` `SettingsService.delete_setting(credential_id, user_id=None)`: loads row, Google OAuth revoke, per-provider OAuth token cleanup (gitlab/jira/confluence), `Settings.delete_setting`, then `_clear_litellm_user_credentials_cache_if_needed(credential_type, settings_type=setting.setting_type, user_id=user_id or setting.user_id)` (600-604). The explicit `user_id` argument wins over the stored owner.
- `settings.py:607` `_clear_litellm_user_credentials_cache_if_needed`: no-op unless credential_type is LITE_LLM AND settings_type is USER AND user_id truthy (a null stored `setting_type` therefore never clears); calls `clear_litellm_user_credentials_cache(user_id)`.
- `src/codemie/enterprise/litellm/credentials.py:49` `clear_litellm_user_credentials_cache(user_id=None)`: `None` clears the whole `TTLCache` (line 37, ttl `config.LITELLM_USER_CREDENTIALS_CACHE_TTL`); otherwise pops keys whose first tuple element equals user_id (`_build_cache_key`, 40-46, keys are `(user_id, project, model, integration_id)`).
- Same `user_id or <row owner>` idiom appears in `update_settings:538-542` (and `user_id or user_setting.user_id` at 489, 504) and `create_setting:456`.

**Callers of `SettingsService.delete_setting` (every place that passes or omits `user_id`)**
- `project_settings.py:229` passes caller id (project route; the defect).
- `user_settings.py:290` passes caller id (caller is the owner there by ability check, so id equals `setting.user_id`).
- `src/codemie/service/project/project_service.py:840` project deletion: `SettingsService.delete_setting(setting.id)` with no user_id, over `Settings.get_by_project_names` (PROJECT-type only), so the fallback to `setting.user_id` applies and the clear is skipped for non-USER rows.
- `tests/codemie/service/settings/test_delete_google_oauth_integration.py:43,65,88` pass `user_id="user-456"` and do not check the cache.
- `settings.py:1214` `delete_project_litellm_creds_by_alias` calls `Settings.delete_setting` directly (PROJECT-scoped only; not via the service).

**Other touched code**
- `src/codemie/service/settings/settings_transfer_service.py:414,478` clear the whole LiteLLM user cache (`None`) on transfer; shows an existing "clear everything" alternative to per-user clearing.
- `project_settings.py:50` `_ACCESS_DENIED_MESSAGE`; `raise_forbidden` / `raise_access_denied` helpers (imported there; source not shown by the index in this run).

### Decisions Already in the Code
- Personal-row ownership on the project route is enforced after the ability check in the router, not in `SettingsService` or the ability class: `project_settings.py:161,246` (EPMCDME-17686). Alternative: put it in `ProjectSetting.is_managed_by`/service; reason: none found recorded.
- `setting_type` null is treated as USER for ownership (`project_settings.py:247`), but as non-USER for the cache clear (`settings.py:613`). Decision recorded only in tests (`test_update_project_setting_rejects_non_owner_when_stored_type_is_null_or_owner_missing`, line 278). Reason for the cache divergence: none found.
- Platform admin/maintainer has no bypass in `_ensure_personal_setting_owner` (tested: `_admin_user()` is rejected on a row owned by another user, line 278-299); the same helper gates only `update`.
- Cache identity is the caller-supplied `user_id` winning over the row owner (`user_id or setting.user_id`, settings.py:603 and 541); "none found" for a recorded reason.
- Convention: router-level tests for this module patch `codemie.rest_api.routers.project_settings.Settings`, `...Ability`, `SettingsService.*`, `SettingsTransferService`, and `LocalIdp.authenticate`; they assert `ExtendedHTTPException` via `_assert_forbidden_for(excinfo, action)` and that the mutation mock `assert_not_called`. Mock-based, no real DB.

### Task Statements Checked Against the Code
- "delete_project_setting loads the row by id with no setting_type filter and authorizes only with _check_permission(user, setting.project_name)": holds (`project_settings.py:220-221`; plus an unrelated budget-hidden check at 222 for PROJECT/LITE_LLM budget aliases).
- "It has no owner check": holds.
- "update_project_setting already guards this via _ensure_personal_setting_owner": holds (`project_settings.py:161`, defined 246).
- "SettingsService.delete_setting ... user_id=user_id or setting.user_id": holds (`settings.py:603`); with the project route passing `user.id` (`project_settings.py:229`), a successful non-owner delete clears the caller's key set, not the owner's.
- "Same Project Admin got 401 on DELETE via /v1/settings/user/{id}": unverified by code reading in this run (the user route's ability check raises `raise_access_denied("delete")`; status code of that helper not confirmed here; the task reports the observed status).
- "project list endpoints do not show personal rows": holds for the repository query (`Settings.get_by_project_names` filters PROJECT, `models/settings.py:498`); `/v1/settings` and `/v1/settings/user/available` handlers were not read.
- "Desired: only the owner may delete a personal row via the project route (match update behavior)": keeps in place `_ensure_personal_setting_owner` semantic (null type = USER, no admin bypass) used by update; its sole consumer today is `update_project_setting`.
- "project-type rows in the admin's own project keep working; other projects stay 403": holds today via `_check_permission` (221).

### Consumers of Changed Contracts
- `_ensure_personal_setting_owner` (signature includes `project_changed`, message action is `"convert"`/`"update"`): consumer `update_project_setting:161` only; tests `test_project_settings.py:246,278,309,333,354` exercise it via PUT.
- `delete_project_setting` HTTP contract (200 / 403 / 404): only consumer in repo is the route itself; tests `test_project_settings.py:403` (admin deletes with mocked `Settings`; `get_by_id` returns a MagicMock, so `setting.setting_type`/`user_id` are MagicMocks there and an added owner check would see a truthy non-`SettingType.USER` value).
- `SettingsService.delete_setting` `user_id` semantics (`settings.py:575-604`): callers listed in Purpose B above; tests for the clear helper patch it out (`test_settings_service.py:281,304,327,649` are update/create tests) and `tests/enterprise/litellm/test_credentials.py:493,525` patch `clear_litellm_user_credentials_cache`. No test found that asserts which `user_id` `delete_setting` hands to the cache clear.
- `clear_litellm_user_credentials_cache(user_id)`: consumers `settings.py:618`, `settings_transfer_service.py:416,478`; patched in `tests/codemie/service/settings/test_settings_transfer_service.py:787,903,1060,1079` and `tests/codemie/rest_api/routers/test_idempotent_write.py:524`.

### Architecture and Layers Affected
- Router layer: `src/codemie/rest_api/routers/project_settings.py` (authorization), `user_settings.py` (sibling delete path).
- Service layer: `src/codemie/service/settings/settings.py` (`SettingsService.delete_setting`, cache-clear helper).
- Model/ability layer: `src/codemie/rest_api/models/settings.py` (`Settings`, `ProjectSetting`, `UserSetting`).
- Enterprise integration: `src/codemie/enterprise/litellm/credentials.py` (in-process TTL cache).

### Integration Points
- `BedrockOrchestratorService.delete_all_entities(setting_id)` runs before `SettingsService.delete_setting` in both delete routes (`project_settings.py:226`, `user_settings.py:289`): it deletes Bedrock entities tied to the setting before the owner could be rejected if a check were placed after it.
- Per-user OAuth cleanup via `ToolOAuthTokenPort.invalidate_by_integration` (enterprise TMS) for GitLab/Jira/Confluence rows, and Google OAuth token revoke, inside `SettingsService.delete_setting`.

### Patterns and Conventions
- Authorization failures: `ExtendedHTTPException(code=403, message="Access denied", ...)` through `raise_forbidden(action)` / `raise_access_denied(action)`.
- Log lines use `key=value` format with `domain=project_management`.
- No code comments in changes (project memory); SDLC runs write tests (project memory); mock-based tests like neighbours.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists (security-patterns.md, rest-api-patterns.md, endpoint-conventions.md, service-layer-patterns.md, testing guides, integration/budget-attribution.md). Not opened in this run beyond the listing; none is specific to project settings authorization.

### Architectural Decisions
None found in code comments for the owner guard beyond the Jira reference EPMCDME-17686 in the task text.

### Derived Conventions
Owner checks for personal rows live in the router after loading the row; ability objects (`UserSetting`, `ProjectSetting`) express ownership/management.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/rest_api/routers/test_project_settings.py`: update-owner cases (246 non-owner convert/update parametrized by project; 278 null type / missing owner; 309 real `ProjectSetting` ability with a project admin; 333 owner allowed; 354 PROJECT-type row of other user allowed); one delete test only (200 + success log: `test_delete_project_setting_logs_on_success`, admin with mocked `Settings`). No delete test for a non-owner on a personal row, nor for a project admin on a project-type row.
- `tests/codemie/service/settings/test_delete_google_oauth_integration.py`: `SettingsService.delete_setting` OAuth revoke paths.
- `tests/codemie/service/settings/test_settings_service.py`: update/create paths with the cache helper patched.
- `tests/enterprise/litellm/test_credentials.py`: cache and clear function (lines 426-454, 493, 525).

### Testing Framework and Patterns
pytest with `anyio` (`@pytest.mark.anyio`), `httpx.AsyncClient` over `ASGITransport` against a `FastAPI` app including the router; helpers `_stored_setting(type, owner)`, `_admin_user()`, `_project_admin_user()`, `_put_project_setting`, `_assert_forbidden_for`, `caller_factory`/`target_project` fixtures (`test_project_settings.py`); `patch.object(SettingsService, ...)`.

### Coverage Gaps
- DELETE on a personal row by non-owner (Project Admin, platform admin) and by owner: not tested.
- `SettingsService.delete_setting` clearing the LiteLLM cache with the right `user_id` (owner vs caller): not tested.
- `_clear_litellm_user_credentials_cache_if_needed` itself: only patched, no direct test found.

---

## 5. Configuration and Environment

### Environment Variables
- `LITELLM_USER_CREDENTIALS_CACHE_TTL` (`config`, used at `enterprise/litellm/credentials.py:37`): TTL of the per-user credentials cache.

### Configuration Files
None specific.

### Feature Flags and Deployment Concerns
- The cache is in-process (`TTLCache`, maxsize 4096), so a clear affects only the worker that handles the request.
- LiteLLM enterprise module imported lazily inside the clear helper (`settings.py:616`).

---

## 6. Risk Indicators

- `delete_project_setting` is a destructive side-effect sequence: `BedrockOrchestratorService.delete_all_entities` (226) runs before `SettingsService.delete_setting`; the position of any owner check relative to it is a fact the spec must handle (the update route performs its check before any mutation).
- Existing delete test (`test_project_settings.py:403`) relies on `mock_settings.get_by_id.return_value` being a MagicMock; the `setting_type`/`user_id` attributes of that mock are not explicit.
- `_ensure_personal_setting_owner` semantics are fixed for update (null type = USER, no admin bypass, `project_changed` argument and action label); reusing it for delete would apply the same rules to platform admins/maintainers, who today can delete such rows. See Consumers of Changed Contracts.
- Existing mechanism for the same purpose kept in place by the task ("match update behavior"): `_ensure_personal_setting_owner` (sole consumer `update_project_setting:161`).
- Cache-clear identity: `user_id or setting.user_id` at `settings.py:603` is also the idiom in `update_settings:541`; the helper treats null `setting_type` as non-USER (613) while the router guard treats it as USER (247).
- The user route passes `user.id` as `user_id` (`user_settings.py:290`) and project deletion passes none (`project_service.py:840`); any change to the argument semantics touches all three callers.
- No existing test asserts the `user_id` given to the cache clear on delete.
- Speculative: the 401 vs 403 difference between user and project routes (task text) may mean different failure modes in the ability helpers; not verified.
- No guide specific to project-settings authorization found.

---

## 7. Summary for Complexity Assessment

The change surface is small: one router function (`delete_project_setting`, `src/codemie/rest_api/routers/project_settings.py`), its sibling guard `_ensure_personal_setting_owner` (same file), and one service method (`SettingsService.delete_setting` and its cache-clear helper in `src/codemie/service/settings/settings.py`). Layers touched: REST router and service, with an in-process enterprise LiteLLM cache read only through `clear_litellm_user_credentials_cache`. An established pattern (the owner guard on the update route from EPMCDME-17686) already exists in the same file, so no new pattern is introduced.

Test posture: the router test module has rich mock-based coverage of the update owner guard and a single delete test (admin, success log). There are no delete tests for personal rows and no test of which `user_id` reaches the LiteLLM cache clear on delete. Adding tests follows existing helper and patch conventions in `test_project_settings.py` and `test_settings_service.py`.

Key risks: sequencing relative to `BedrockOrchestratorService.delete_all_entities`, the semantics shared with the update guard (null type, no admin bypass), and the three callers of `SettingsService.delete_setting` that supply the `user_id` argument differently (project route, user route, project deletion).

---

## 8. External References

None named by the task (Jira keys EPMCDME-17676, EPMCDME-17675, EPMCDME-17686 are mentioned; not fetched, per project rule that Jira is read only via the codemie-jira assistant).
