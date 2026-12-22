# Schedulers Scope and Visibility Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Expose scope on scheduler list/PATCH items, add an `all` view, and scope-limit filter options (EPMCDME-18276), backend only.

**Architecture:** Add `scope` to `SchedulerListItem` (built in `_build_scheduler_item`). Extend the `ownerType` string with `all`; one shared SQL visibility predicate (in `SchedulerSettingsService`) serves the list and the scoped filter options. No-`ownerType` paths stay byte-identical.

**Tech Stack:** FastAPI, Pydantic, SQLModel/raw SQL (`codemie.settings`), pytest.

**Spec:** none (inline requirements, ticket EPMCDME-18276, `technical-analysis.md` alongside). Commit per task using the repository's existing convention.

## Acceptance criteria

- Every list item has `scope` (user or project); PATCH response has the same `scope`.
- `ownerType=all`: own User schedulers + Project schedulers of administered projects (admin/maintainer: all projects); never others' User rows.
- `ownerType=USER`: only own User schedulers, for everyone. `ownerType=PROJECT`: only Project schedulers of administered projects (admin/maintainer: all).
- Caller administering no project: all and USER give own User rows; PROJECT gives none.
- Filter options accept `ownerType`; scoped options come only from schedulers visible in that scope; cache key includes scope, user id and admin-project set.
- No `ownerType`: results unchanged (SDK).
- Enable/disable/delete a scheduler the caller may not change is refused and the row is unchanged.

## Assumptions (explicit)

- A1: AC9 is met by existing rules (PATCH `_ensure_can_write`; `DELETE /settings/project/{id}` for project admin/admin; `DELETE /settings/user/{id}` for creator). Only locking tests are added; no permission change (NG1).
- A2: "Platform admin" = existing `user.is_admin_or_maintainer` (no admin-only check used by scheduler code).
- A3: NULL `setting_type` is USER in filtering and serialization.
- A4: `scope` field type is `SettingType` (`rest_api/models/settings.py:279`), serialized as its values `"user"` / `"project"`. `ownerType` stays an unvalidated string; `all` is matched case-insensitively.
- A5: Explicit `ownerType=PROJECT` now returns administered-project rows only (AC5), narrower than the old "every member" result. Only the no-`ownerType` path is promised unchanged (AC8/D3).

## Negative-constraint pass

- NG1 (no permission changes): Task 4 adds tests only; no task edits `_ensure_can_write` or settings routers.
- NG2 (stay off shared settings list): Tasks 2-3 extend the existing raw SQL in `scheduler_settings_service.py`.
- NG3 (run history/schedule untouched): `SchedulerRunListItem` and cron code not touched.
- NG4 (no UI): none.
- D2/AC4 (no other users' User rows, admins included): Task 2 USER and all predicates always bind `user_id = caller`.
- D3: no-`ownerType` branch of `_apply_owner_filter` and `get_filter_options` cache key untouched.

## Review Focus

- Admin/maintainer with `ownerType=all`: must not see others' User rows (Task 2 test).
- Row with NULL `setting_type` owned by caller: appears in USER/all with `scope="user"` (Tasks 1-2).
- Two users with identical `project_names` but different user ids/admin sets must not share a scoped filter-options cache entry (Task 3).
- `all` with `user=None` or unknown `ownerType` value: returns nothing, not everything (Task 2).
- Admin of a project missing from `project_names`: the project-membership condition must not hide their Project rows in all/PROJECT views (Task 2).

---

### Task 1: Scope on list item and PATCH response

**Files:**
- Modify: `src/codemie/rest_api/models/scheduler_run.py:87-94`, `src/codemie/service/settings/scheduler_settings_service.py:554-562`
- Test: `tests/codemie/service/settings/test_scheduler_settings_service_class.py`, `tests/codemie/rest_api/routers/test_schedulers.py`

**Interfaces:**
- Produces: `SchedulerListItem.scope: SettingType` (required field, serialized `"user"`/`"project"`); `_build_scheduler_item` sets it from `setting.setting_type or SettingType.USER`.

Test-first: yes - `test_build_scheduler_item_scope_project`, `..._scope_defaults_user_when_null`, and a router PATCH test asserting `scope` in the JSON, all fail until the field exists.

- [ ] Write the tests above (PROJECT row -> `"project"`; `setting_type=None` -> `"user"`; PATCH response of a PROJECT row carries `"project"`).
- [ ] Run `pytest tests/codemie/service/settings/test_scheduler_settings_service_class.py tests/codemie/rest_api/routers/test_schedulers.py -k scope -v`; expect FAIL.
- [ ] Add the field to `SchedulerListItem` and pass `scope=` in the `SchedulerListItem(...)` call. Fix existing tests/fixtures that build `SchedulerListItem` directly (also `test_scheduler_settings_service_stagger.py`).
- [ ] Re-run the same command plus the stagger test file; expect PASS.

### Task 2: `all` view and scope-correct User/Project views in the list

**Files:**
- Modify: `scheduler_settings_service.py:577-641` (`_apply_owner_filter`, `_build_list_filters`), `src/codemie/rest_api/routers/schedulers.py:66` (document `all` in the query description only)
- Test: `tests/codemie/service/settings/test_scheduler_settings_service_class.py`

**Interfaces:**
- Produces: `SchedulerSettingsService._scope_predicate(owner_type: str, user) -> tuple[str, dict]` returning a SQL fragment on alias `s` and its params, for `owner_type` in `all|user|project` (case-insensitive). Also used by Task 3.
- Behavior: `user` -> `COALESCE(s.setting_type,'USER')='USER' AND s.user_id=:caller_id`. `project` -> `s.setting_type='PROJECT'` plus `s.project_name = ANY(:admin_projects)` unless `is_admin_or_maintainer`; empty admin set -> `1=0`. `all` -> OR of the two (parenthesized). `user is None` or unknown value -> `1=0`.
- `_build_list_filters` skips the `project_names` membership condition when owner_type is `all`/`project` (the admin set is the constraint); all other paths, including no `ownerType`, keep today's conditions exactly. Admin set = `list(user.admin_project_names)`.

Test-first: yes - `test_owner_all_admin_excludes_other_users_user_rows`, `test_owner_all_project_admin_scopes_to_admin_projects`, `test_owner_project_non_admin_no_admin_projects_matches_nothing`, `test_owner_user_includes_null_setting_type`, `test_owner_all_without_user_matches_nothing`, `test_no_owner_type_conditions_unchanged` (asserts today's exact conditions/params for admin and non-admin). Assert on built conditions/params as existing tests do.

- [ ] Write the tests; run `pytest tests/codemie/service/settings/test_scheduler_settings_service_class.py -k "owner" -v`; expect new tests FAIL.
- [ ] Implement `_scope_predicate`; call it from `_apply_owner_filter` when `owner_type` is set (leave the empty-`owner_type` branch untouched); adjust the membership condition in `_build_list_filters`.
- [ ] Update any existing owner-type tests that assumed explicit `PROJECT` = all members (A5). Re-run; expect PASS.

### Task 3: Scope-limited filter options and cache key

**Files:**
- Modify: `scheduler_settings_service.py:723-734, 789-828` (`_fetch_all_scheduler_settings`, `get_filter_options`), `routers/schedulers.py:51-53`
- Test: `tests/codemie/service/settings/test_scheduler_settings_service_class.py`, `tests/codemie/rest_api/routers/test_schedulers.py`

**Interfaces:**
- Consumes: `_scope_predicate` (Task 2).
- Produces: `get_filter_options(user=None, owner_type: str | None = None)`; router accepts `ownerType` query (alias) and forwards it. With `owner_type` falsy the existing code path and cache key (`"admin"` / `frozenset(project_names)`) are unchanged. With `owner_type` set: `_fetch_all_scheduler_settings(user, owner_type)` selects SCHEDULER ids with the predicate (raw SQL on `codemie.settings s`, then load `Settings` by id), and the cache key is `(owner_type.lower(), str(user.id), is_admin_or_maintainer, frozenset(admin_project_names))`.

Test-first: yes - `test_filter_options_scoped_excludes_other_users_user_schedulers`, `test_filter_options_scoped_cache_isolated_per_user_and_scope`, `test_filter_options_no_owner_type_unchanged`, and a router test that `ownerType=all` reaches the service call.

- [ ] Write tests (cache test: same project set, two user ids, same scope, then same user, two scopes -> separate entries, service fetch called each time); run with `-k filter_options`; expect FAIL.
- [ ] Implement the signature, fetch branch, cache key, and router param.
- [ ] Re-run; expect PASS.

### Task 4: Lock AC9 refusal behavior (no rule changes)

**Files:**
- Test: `tests/codemie/service/settings/test_scheduler_settings_service_class.py` (PATCH), plus the existing router test modules for `DELETE /v1/settings/user/{id}` and `/v1/settings/project/{id}` (locate with Glob under `tests/codemie/rest_api/routers/`).

Test-first: no - characterization tests of existing rules; they pass today and must not require source edits.

- [ ] Add tests: PATCH of another user's USER scheduler by a non-admin -> forbidden and `update` not called; PATCH of a PROJECT scheduler by a non-admin member of the project -> forbidden; `DELETE /settings/user/{id}` by a non-creator -> access denied, row remains; `DELETE /settings/project/{id}` of a PROJECT scheduler by a project admin -> allowed, and by a plain member -> refused. Run each file with `pytest <file> -k scheduler -v`; expect PASS. If one fails, report it instead of changing permission rules (NG1).
