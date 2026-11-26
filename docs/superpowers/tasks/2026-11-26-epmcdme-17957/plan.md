# EPMCDME-17957 Scheduler PATCH unknown id -> 404 Implementation Plan

**Goal:** `PATCH /v1/schedulers/{id}` answers 404 "Scheduler not found" when no row has the id, instead of a 500 from the unhandled `KeyError`.

**Architecture:** One service method (`SchedulerSettingsService.patch_is_enabled`) switches from the raising `Settings.get_by_id` to the None-returning `Settings.find_by_id`, which makes the existing `is None` -> `raise_not_found` branch reachable. `Settings.get_by_id` and its ~35 callers are untouched.

**Conventions:** Commit per task using the repository's existing convention. No code comments. Mock-based tests matching `tests/codemie/rest_api/routers/test_schedulers.py`. No docs added.

## Task 1: Look up the scheduler with `find_by_id` and cover the real missing-row behavior

**Files:**
- Modify: `src/codemie/service/settings/scheduler_settings_service.py:723`
- Test: `tests/codemie/rest_api/routers/test_schedulers.py:246-281`, `:585-595`, plus one new HTTP-level test after `:650`

**Test-first:** yes — an unknown id where `Settings.get_by_id` raises `KeyError` (as the real SQL lookup does) and `find_by_id` returns None must give `ExtendedHTTPException` code 404 at service level and an HTTP 404 through `_make_patch_client`; both fail before the fix (KeyError escapes / HTTP 500).

- [ ] **Step 1: Realistic mocks and failing tests.**
  - In `_patch_enabled` (:246) and `_patch_through_service` (:585), replace `mock_settings.get_by_id.return_value = row` with `mock_settings.find_by_id.return_value = row` and `mock_settings.get_by_id.side_effect = KeyError("No settings found with id sched-1")`, so a regression to `get_by_id` fails the 200/403/404 tests.
  - Rewrite `test_patch_is_enabled_raises_not_found` (:274): configure `get_by_id.side_effect = KeyError(...)` and `find_by_id.return_value = None`; assert `pytest.raises(ExtendedHTTPException)` and `exc_info.value.code == 404`.
  - Add `test_patch_scheduler_returns_404_for_unknown_id` next to the other HTTP tests: same mock configuration, `_patch_through_service`-style call via `_make_patch_client(_caller("u1"))`; assert status 404, body `{"error": "Scheduler not found"}`, and no `update` call. Reuse `_patch_through_service` by letting it accept a `None` row (the helper sets `find_by_id.return_value = row`).
  - Run the new/rewritten tests and confirm they fail (500 / `KeyError`).

- [ ] **Step 2: Fix.** In `patch_is_enabled` (scheduler_settings_service.py:723) change `Settings.get_by_id(scheduler_id)` to `Settings.find_by_id(scheduler_id)`. Leave the `is None` branch (:724-725), the type check, `_ensure_can_write` and the mutation untouched. Do not catch any exception.

- [ ] **Step 3: Verify.** Run `tests/codemie/rest_api/routers/test_schedulers.py` and `tests/codemie/service/settings/test_scheduler_settings_service_class.py`; all PATCH 200/403/404 cases pass.

## Negative-constraint pass

- NG1 (other endpoints/services, incl. `scheduler_run_service.py:202`, `cron_project_guard.py:33`): honored — only `patch_is_enabled` changes.
- NG2 (access rules): honored — type check and `_ensure_can_write` order and logic unchanged; 403 and non-scheduler 404 paths covered by existing tests.
- NG3 / no shared contract change / no broad exception catch: honored — no global handler, `Settings.get_by_id` unchanged, no `except` added, so DB errors still surface as 500.
- AC4: honored — tests simulate real `get_by_id` `KeyError` and go through the HTTP layer.
- No code comments, no feature docs: honored.
