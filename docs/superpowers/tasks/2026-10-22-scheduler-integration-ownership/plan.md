# Datasource Scheduler Ownership Implementation Plan

> **For agentic workers:** Executed inline with superpowers:test-driven-development in the current session (sdlc-standard). Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A datasource's index-router schedule is a PROJECT setting when the datasource is shared and a USER setting when it is private, always in the datasource's project. It is kept in sync on sharing toggle or project change, with no duplicates or orphans.

**Architecture:** `SchedulerSettingsService` gets a project- and user-agnostic lookup by datasource id. Writes take an explicit `setting_type`. A mismatched schedule is replaced through an atomic single-session swap. A new `sync_datasource_schedule(index_info)` runs at the end of `IndexInfo.update_index`, so every update router gets the toggle and project-change handling.

**Tech Stack:** Python, FastAPI, SQLModel/PostgreSQL (JSONB), pytest + unittest.mock.

**Spec:** `docs/superpowers/tasks/2026-10-22-scheduler-integration-ownership/spec.md`

## Global Constraints

- Index-router schedules are identified by `credential_type=SCHEDULER`, alias prefix `Schedule_` (`DATASOURCE_SCHEDULE_ALIAS_PREFIX`), and credential `resource_id == datasource id`.
- Shared means `project_space_visible` is truthy, which gives `SettingType.PROJECT`. Anything else gives `SettingType.USER`. `is_global=False` always. `project_name = index_info.project_name`.
- A replace carries over `schedule`, `timezone` and `is_enabled`, plus `user_id` from the replaced row. With duplicates, the source row is the most recently updated one.
- A replace is delete-then-insert in one `Session(Settings.get_engine())` transaction.
- `sync_datasource_schedule` logs at error level and re-raises. The processor wrapper keeps its log-and-swallow behaviour.
- No schema change, no backfill. Don't touch `/schedulers` list endpoints, assistant/workflow schedulers, or non-`Schedule_` schedulers.
- Commit format: `EPMCDME-16243: <Capital sentence>`. Test command: `poetry run pytest <path> -v`.

## Review Focus

1. **Disabled schedule plus a sharing toggle.** The replacement must stay `is_enabled=False`. Test in Task 4.
2. **Rename and toggle in the same request.** The replacement alias must use the *current* `index_info.repo_name`. Test in Task 4.
3. **`project_space_visible is None`** (legacy rows). The helper maps it to USER and must not crash. Test in Task 1.
4. **Empty cron on a shared datasource whose schedule was created by another member.** It must still be deleted, because the delete is no longer user-scoped. Test in Task 3.
5. **Pre-existing duplicate schedules.** The sync must collapse them to exactly one, sourced from the newest row. Test in Task 4.

---

### Task 1: Project-agnostic schedule lookup and type helper

Test-first: yes — `test_find_datasource_schedules_filters_prefix_and_sorts_newest_first` fails because `_find_datasource_schedules` does not exist.

**Files:**
- Modify: `src/codemie/rest_api/models/settings.py` (add a classmethod next to `find_by_resource_id`, ~line 472)
- Modify: `src/codemie/service/settings/scheduler_settings_service.py`
- Test: `tests/codemie/service/settings/test_scheduler_settings_service_class.py`

**Interfaces:**
- Produces:
  - `Settings.find_all_by_resource_id(credential_type: CredentialTypes, resource_id: str) -> list[Settings]`. Same query as `find_by_resource_id`, without the project filter.
  - Module function `datasource_schedule_type(project_space_visible: bool | None) -> SettingType`.
  - `SchedulerSettingsService._find_datasource_schedules(resource_id: str) -> list[Settings]`. Returns only `Schedule_`-prefixed rows, sorted by `update_date` descending (`None` last).

- [ ] Step 1: Write the tests:
  - `test_find_datasource_schedules_filters_prefix_and_sorts_newest_first`: patch `Settings.find_all_by_resource_id` to return three mocks:
    - alias `Schedule_a`, `update_date` 2026-01-01
    - alias `Other`
    - alias `Schedule_b`, `update_date` 2026-02-01

    Assert the result is `[b, a]` and that the patch was called with `(CredentialTypes.SCHEDULER, "res1")`.
  - `test_datasource_schedule_type`: parametrized over `(True, PROJECT)`, `(False, USER)` and `(None, USER)`.
- [ ] Step 2: Run `poetry run pytest tests/codemie/service/settings/test_scheduler_settings_service_class.py -k "find_datasource_schedules or datasource_schedule_type" -v`. Expect FAIL with ImportError or AttributeError.
- [ ] Step 3: Implement the three items from Interfaces.
- [ ] Step 4: Re-run the command from Step 2. Expect PASS.
- [ ] Step 5: Commit `EPMCDME-16243: Add project-agnostic datasource schedule lookup`.

### Task 2: Typed create/update with atomic replace

Test-first: yes — `test_create_or_update_creates_project_schedule_when_shared` fails because `handle_schedule` and `create_or_update_schedule` take no `setting_type`.

**Files:**
- Modify: `src/codemie/service/settings/scheduler_settings_service.py` (`handle_schedule`, `create_or_update_schedule`, `_create_new_schedule`, new `_replace_schedules`)
- Test: `tests/codemie/service/settings/test_scheduler_settings_service_class.py`

**Interfaces:**
- Consumes: `_find_datasource_schedules` (Task 1).
- Produces:
  - `handle_schedule(..., timezone: Optional[str] = None, setting_type: SettingType = SettingType.USER)`, forwarded to `create_or_update_schedule(..., setting_type=...)`.
  - `_create_new_schedule(..., setting_type: SettingType = SettingType.USER)`.
  - `_replace_schedules(old: list[Settings], new: Settings) -> Settings`. Deletes every row in `old`, adds `new` and commits, all in one session, then returns `new`.

**Logic of `create_or_update_schedule`:**
- `existing = _find_datasource_schedules(resource_id)`.
- If there is exactly one row and it has `project_name == project_name` and `setting_type == setting_type`, update it in place as today. Its `user_id` is unchanged.
- Otherwise, if `existing` is non-empty, build a new row with `user_id=existing[0].user_id` and replace through `_replace_schedules`.
- Otherwise, create and `save()` a new row with the given `user_id`.

- [ ] Step 1: Write the tests, replacing the old `_find_schedule_by_resource_id` mocks in `test_create_or_update_schedule_*` with `_find_datasource_schedules`:
  - `test_create_or_update_creates_project_schedule_when_shared`: no existing row. The saved row has `setting_type == SettingType.PROJECT`, `project_name == "p1"` and `is_global is False`.
  - `test_create_or_update_updates_in_place_when_matching`: one existing row in `p1` of type USER, called with type USER. `existing.update()` is called and `_replace_schedules` is not.
  - `test_create_or_update_replaces_when_type_differs`: existing row is USER in `p1` with `user_id="owner"`, called with PROJECT by `user_id="editor"`. `_replace_schedules` is called with `([existing], new)`, and `new.user_id == "owner"`, `new.setting_type == PROJECT`.
  - `test_create_or_update_replaces_when_project_differs`: existing row is in `old-p`, called with `new-p`. The replace happens with `new.project_name == "new-p"`.
  - `test_handle_schedule_forwards_setting_type`: `create_or_update_schedule` is called with `setting_type=SettingType.PROJECT`.
- [ ] Step 2: Run `poetry run pytest tests/codemie/service/settings/test_scheduler_settings_service_class.py -v`. Expect the new tests to FAIL.
- [ ] Step 3: Implement. `_find_schedule_by_resource_id` is removed once no caller is left.
- [ ] Step 4: Re-run the command from Step 2. Expect PASS.
- [ ] Step 5: Commit `EPMCDME-16243: Create datasource schedules with ownership type from sharing state`.

### Task 3: Owner-agnostic delete and datasource-page lookup

Test-first: yes — `test_delete_schedule_deletes_all_matches_regardless_of_owner` fails because `delete_schedule` still requires `user_id` and stops at the first match.

**Files:**
- Modify: `src/codemie/service/settings/scheduler_settings_service.py` (`delete_schedule`, `get_scheduler_settings_for_datasources`, and the `handle_schedule` delete branch)
- Modify: `src/codemie/service/index/index_service.py:329`, which calls `get_scheduler_settings_for_datasources([str(index.id)])`
- Test: `tests/codemie/service/settings/test_scheduler_settings_service_class.py`, `tests/codemie/service/index/test_index_service.py`

**Interfaces:**
- Produces:
  - `delete_schedule(resource_id: str) -> bool`. Deletes every row from `_find_datasource_schedules` and returns `True` if any were deleted.
  - `get_scheduler_settings_for_datasources(datasource_ids: List[str]) -> Dict[str, dict]`. Uses `_find_datasource_schedules` per id, takes the newest enabled row, and returns the same `{cron_expression, timezone}` shape as today.

- [ ] Step 1: Update the existing `delete_schedule` and `get_scheduler_settings_*` tests to the new signatures. Add:
  - `test_delete_schedule_deletes_all_matches_regardless_of_owner`: two rows with different `user_id`s and setting types. Both have `.delete()` called and the result is `True`.
  - `test_get_scheduler_settings_returns_schedule_owned_by_other_user`: a PROJECT row with `user_id="creator"`. The result contains its cron.
- [ ] Step 2: Run `poetry run pytest tests/codemie/service/settings/test_scheduler_settings_service_class.py tests/codemie/service/index/test_index_service.py -v`. Expect FAIL.
- [ ] Step 3: Implement both methods and update the caller in `index_service.py`. The `handle_schedule` delete branch becomes `delete_schedule(resource_id=resource_id)`.
- [ ] Step 4: Re-run the command from Step 2. Expect PASS.
- [ ] Step 5: Commit `EPMCDME-16243: Look up and delete datasource schedules regardless of owner`.

### Task 4: `sync_datasource_schedule`

Test-first: yes — `test_sync_replaces_user_schedule_with_project_when_shared` fails because the method does not exist.

**Files:**
- Modify: `src/codemie/service/settings/scheduler_settings_service.py`
- Test: `tests/codemie/service/settings/test_scheduler_settings_service_sync.py` (new)

**Interfaces:**
- Consumes: `_find_datasource_schedules`, `datasource_schedule_type`, `_create_new_schedule` and `_replace_schedules`.
- Produces: `SchedulerSettingsService.sync_datasource_schedule(index_info) -> Settings | None`. It reads `index_info.id`, `.project_name`, `.repo_name` and `.project_space_visible`. It returns the replacement row, or `None` on a no-op.

**Behaviour of `sync_datasource_schedule`:**
- No rows: return `None`.
- Exactly one row, already in the desired project and of the desired type: return `None`, with no writes.
- Otherwise, source the replacement from `rows[0]`:
  - copy `schedule`, `timezone` (may be absent) and `is_enabled`
  - keep `user_id`
  - set alias to `Schedule_<index_info.repo_name>`
  - `_replace_schedules(rows, new)`
- Any exception is logged with `logger.error(..., exc_info=True)` and re-raised.

- [ ] Step 1: Write tests, using `Mock` for `index_info` and patching `_find_datasource_schedules` and `_replace_schedules`:
  - `test_sync_noop_without_schedule`
  - `test_sync_noop_when_already_matching`: `_replace_schedules` is not called.
  - `test_sync_replaces_user_schedule_with_project_when_shared`: the new row is PROJECT with the same cron, timezone and `user_id`.
  - `test_sync_replaces_project_schedule_with_user_when_unshared`
  - `test_sync_moves_schedule_to_new_project`: the old row is in `old-p` and `index_info.project_name == "new-p"`. The new row's project is `new-p`, and the old row is in the replaced list.
  - `test_sync_preserves_disabled_state`: `is_enabled=False` is carried over.
  - `test_sync_uses_current_repo_name_for_alias`: alias is `Schedule_renamed`.
  - `test_sync_collapses_duplicates_from_newest`: two rows, both passed to `_replace_schedules`, with the cron taken from `rows[0]`.
  - `test_sync_reraises_on_failure`: `_replace_schedules` raises `RuntimeError`, and `pytest.raises(RuntimeError)`.
- [ ] Step 2: Run `poetry run pytest tests/codemie/service/settings/test_scheduler_settings_service_sync.py -v`. Expect FAIL.
- [ ] Step 3: Implement.
- [ ] Step 4: Re-run the command from Step 2. Expect PASS.
- [ ] Step 5: Commit `EPMCDME-16243: Sync datasource schedule on sharing or project change`.

### Task 5: Wire call sites

Test-first: yes — `test_update_datasource_scheduler_passes_project_type_for_shared_index` fails because the helper passes no `setting_type`.

**Files:**
- Modify: `src/codemie/rest_api/routers/index/_common.py:59-84` (`_update_datasource_scheduler`)
- Modify: `src/codemie/datasource/base_datasource_processor.py:340-390` (`_create_or_update_scheduler`)
- Modify: `src/codemie/rest_api/models/index.py:~947` (`update_index`). Call `SchedulerSettingsService.sync_datasource_schedule(self)` right after `self.update()`, with a local import as `delete()` does.
- Test:
  - `tests/codemie/rest_api/routers/test_index.py` (or the existing `_common` helper test location)
  - `tests/codemie/datasource/test_base_datasource_processor.py`
  - the existing `update_index` tests under `tests/codemie/rest_api/models/`

**Interfaces:**
- Consumes: `handle_schedule(..., setting_type=...)` (Task 2), `datasource_schedule_type` (Task 1) and `sync_datasource_schedule` (Task 4).

- [ ] Step 1: Write tests:
  - `test_update_datasource_scheduler_passes_project_type_for_shared_index`: `project_space_visible=True` gives `setting_type=SettingType.PROJECT`.
  - `test_update_datasource_scheduler_passes_user_type_for_private_index`
  - `test_create_or_update_scheduler_passes_setting_type_from_index` (processor)
  - `test_update_index_syncs_schedule_after_persist`: patch `IndexInfo.update`, `GuardrailService` and `SchedulerSettingsService.sync_datasource_schedule`. After `update_index(user, project_space_visible=False, project_name="new-p")`, sync is called once with the instance, and `instance.project_name == "new-p"` at that point.
- [ ] Step 2: Run `poetry run pytest tests/codemie/rest_api/routers/test_index.py tests/codemie/datasource/test_base_datasource_processor.py -v`, plus the `update_index` test file. Expect FAIL.
- [ ] Step 3: Implement. Fix any existing tests that assert exact `handle_schedule` kwargs by adding `setting_type`.
- [ ] Step 4: Re-run the commands from Step 2. Expect PASS.
- [ ] Step 5: Commit `EPMCDME-16243: Derive scheduler ownership at all datasource write sites`.

### Task 6: Regression sweep

Test-first: no — this is a verification-only task.

- [ ] Run `poetry run pytest tests/codemie/service/settings tests/codemie/service/index tests/codemie/datasource tests/codemie/rest_api tests/codemie/triggers -q`. Expect all tests to pass.
- [ ] Run `make ruff`. Expect it to be clean.
- [ ] Commit any formatting fixes with `EPMCDME-16243: Apply ruff formatting`, but only if ruff changed files.
