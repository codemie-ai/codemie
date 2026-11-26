# EPMCDME-17950 Personal integration delete guard — Implementation Plan

**Goal:** `DELETE /v1/settings/project/{id}` refuses a Project Admin (not admin/maintainer, not owner) deleting another user's personal integration, before any related data is removed.

**Approach:** One new router-level guard in `src/codemie/rest_api/routers/project_settings.py`, next to `_ensure_personal_setting_owner` (line 246), which stays untouched so update behavior is unchanged. Tests extend `tests/codemie/rest_api/routers/test_project_settings.py` using its existing helpers (`_stored_setting`, `_admin_user`, `_project_admin_user`, `_assert_forbidden_for`) and the mock-based style of its update-owner tests. Commit per task using the repository's existing convention.

## Acceptance criteria

Not repeated here; the story at `story.md` (AC1-AC9, D1-D5) is the acceptance record.

## Task 1 — Delete guard for personal integrations

Test-first: yes — a Project Admin (not admin/maintainer) deleting a personal row owned by someone else currently returns 200 and calls `BedrockOrchestratorService.delete_all_entities` and `SettingsService.delete_setting`; the test expects 403 and neither called.

**Files:** modify `src/codemie/rest_api/routers/project_settings.py`; modify `tests/codemie/rest_api/routers/test_project_settings.py`.

- [ ] Add refusal tests after `test_delete_project_setting_logs_on_success` (line ~403), patching `Settings` (router module), `BedrockOrchestratorService.delete_all_entities` and `SettingsService.delete_setting`, with `LocalIdp.authenticate` returning `_project_admin_user()`. Assert via `pytest.raises(ExtendedHTTPException)` + `_assert_forbidden_for(excinfo, "delete")`, and `assert_not_called()` on both mutation mocks.
  - Personal row owned by another user (`_stored_setting(SettingType.USER, "owner-a")`) — AC4/AC7/AC8; also assert `"owner-a"` is not in `excinfo.value.details` and `excinfo.value.message == "Access denied"`.
  - Parametrized null-type / missing owner, same cases as the update test at line 271 (`(None, "owner-a")`, `("user", None)`, `("user", "")`) — AC5.
- [ ] Add a guard `_ensure_personal_setting_deletable(setting, user)` below `_ensure_personal_setting_owner`: return immediately when `user.is_admin_or_maintainer`; otherwise compute `stored_type = setting.setting_type or SettingType.USER` and, when it is `SettingType.USER` and `setting.user_id` is empty or differs from `user.id`, call `raise_forbidden("delete")`.
- [ ] In `delete_project_setting` (line 216), call the guard directly after `_check_permission(user, setting.project_name)` (line 221), so it runs before the budget-hidden check, `delete_all_entities` (226) and `SettingsService.delete_setting` (229) (D5). Do not touch `user_id=user.id` on line 229 (NG1) or `_ensure_personal_setting_owner`.
- [ ] Run `tests/codemie/rest_api/routers/test_project_settings.py`; the new tests fail before the guard and pass after, and the existing delete and update tests stay green.

## Task 2 — Pin the delete paths that must keep working

Test-first: no — characterization of existing behavior (AC1, AC2, AC3, AC6); these pass both before and after Task 1, so they guard against the guard being over-broad.

**Files:** modify `tests/codemie/rest_api/routers/test_project_settings.py`.

- [ ] Add DELETE tests in the same style, each asserting status/exception and the mutation mocks:
  - Owner who is also Project Admin of the project deletes own personal row: 200, `delete_all_entities` and `SettingsService.delete_setting` each called once (AC1).
  - Platform admin (`_admin_user()`) and a maintainer (`_admin_user()` with `is_maintainer = True`) delete a personal row owned by another user: 200, both mocks called (AC2).
  - Project Admin deletes a `SettingType.PROJECT` row of another owner in own project: 200 (AC3).
  - Project Admin of `test_project` deletes a personal row whose `project_name` is a project they do not administer (set `stored.project_name = "other_project"`): 403 from `_check_permission`, mutation mocks not called (AC6).

## Negative-constraint pass

- NG1 (cache identity on non-owner delete untouched): Task 1 leaves `SettingsService.delete_setting(..., user_id=user.id)` as is.
- NG2 / update unchanged: `_ensure_personal_setting_owner` and `update_project_setting` are not edited; only the delete route and a new helper change.
- NG3 (no visibility or new Project Admin removal path): no list, ability or model changes.
- NG4: no ACS code.
- D1 (no admin/maintainer block): guard bypasses admin/maintainer; Task 2 pins it. D4: null type/owner handled in Task 1. D5: guard precedes all mutations.
- No constraint is violated by any task.
