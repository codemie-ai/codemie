# SharePoint stuck-in-Fetching recovery (backend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a plain Save recover a SharePoint datasource stuck in Fetching. A persisted run token invalidates older jobs, Fetching gets a time limit, and SharePoint failures carry typed, actionable messages.

**Architecture:** Two nullable `IndexInfo` columns, `run_token` and `fetch_started_at`. Every request path rotates the token before it schedules work. Each job binds the token it was handed, and all state writes are guarded UPDATEs `WHERE run_token IS NOT DISTINCT FROM :job_token`. A stale job hits `StaleRunException` and stops quietly. A watchdog sweep moves over-limit Fetching SharePoint rows to Error.

**Tech Stack:** Python 3.12, FastAPI, SQLModel/PostgreSQL, alembic, pytest + mocker.

**Spec:** `docs/superpowers/tasks/2026-11-18-sharepoint-stuck-fetching/spec.md`, Backend section, EPMCDME-17334. The analysis is `technical-analysis.md` in the same directory.

**Scope:** Backend only. The UI section (EPMCDME-17335) and the UI-only AC11 and AC12 are out of scope and get their own run in `codemie-ui`. For AC2 and AC10 this plan covers only the backend side: the message and the 422.

Each task ends with a commit step that has a concrete subject in the repository's convention, `EPMCDME-13219: <Capital imperative sentence>`. Tests run with `poetry run pytest <path> -v`.

## Global Constraints

- **Columns and schema (AC9).** The columns are nullable and written only by targeted UPDATEs. They stay out of `IndexInfo.update()`, the API response and the OpenAPI schema. `tests/codemie/rest_api/routers/test_contract_baseline.py` and `tests/codemie/rest_api/router_guards/test_openapi_snapshot.py` (with the enterprise extra) must stay green.
- **Other types (NG1).** Non-SharePoint types never get a token, and NULL = NULL keeps their behaviour.
- **NOT NULL text.** `index_info.text` is NOT NULL (migration `9da788e4907f`). Clear it to `""`, never to NULL.
- **Restart message.** `SHAREPOINT_FETCH_RESTARTED = "Saved. Fetching restarted with the updated details."`
- **Time limit.** `sharepoint_loader.fetch_timeout_seconds` defaults to `1800`.
- **Error text.** Error codes go to logs only. User text names the cause in user terms (client ID/secret, tenant ID, site URL, access, Microsoft sign-in) and includes non-secret values such as the site URL. It also says where to fix it and to use "Save & Reindex".
- **Out of bounds.** Don't change `loader_timeout`, `max_retries` or the retry waits (NG6). Don't free a hung job's slot (NG8). Don't re-read the row in `reindex_sharepoint` (NG10). Don't change create-time validation logic (NG2).

## Review Focus

1. An old job finishes late after a recovery save. Its `complete_progress`, `set_error`, `_on_process_end` and ES bulk writes and deletes must all be dropped (Task 2).
2. A recovery save happens while the new job is Queued. The old job is already invalid, and a stale queued job that later gets the slot never runs (Tasks 2 and 6).
3. A row deleted mid-job still raises `IndexDeletedException`, never `StaleRunException`, and the reverse holds too (Task 1).
4. Legacy rows have a NULL `fetch_started_at`. The sweep expires them, and the integration check treats NULL as changed (Tasks 6 and 7).
5. A watchdog resume races a recovery save. Rotation happens only after `try_claim_for_resume` succeeds, and terminal resume errors still land (Task 5).

---

### Task 1: Run-token columns and guarded `IndexInfo` writers

**Files:**
- Create: `src/external/alembic/versions/<rev>_add_run_token_to_index_info.py`. Set `down_revision` from `poetry run alembic -c src/external/alembic/alembic.ini heads`.
- Modify: `src/codemie/rest_api/models/index.py`:
  - columns near `:334`
  - `IndexDeletedException` at `:108`
  - the writers at `:494-690`
  - `update_progress` at `:1151`, including its except block at `:1168-1177`
  - `update()`
  - the response/JSON schema
- Test: `tests/codemie/rest_api/models/test_index_info.py`

**Interfaces — Produces:**
- Columns `run_token: str | None` and `fetch_started_at: datetime | None`.
- `class StaleRunException(Exception)`, defined next to `IndexDeletedException`.
- `IndexInfo.bind_job_token(token: str | None) -> None`:
  - It sets the token with `object.__setattr__(self, "_job_token", token)`.
  - Guarded writers read it with `getattr(self, "_job_token", None)`.
  - It is not a `PrivateAttr` default, because that raises on instances loaded from the DB.
- **Unbound instances.** An instance that was never bound guards with `None`. That is NULL-safe for tokenless rows, but a write to a row that has a token is dropped as stale. Callers that write to an existing SharePoint row outside a job must bind the row's current token first (Task 5).
- `IndexInfo.ensure_current_run() -> None` is a no-op when the bound token is `None`. The name must not start with `assert`: `MagicMock` rejects such attributes, and existing tests pass a bare `MagicMock()` index to shared paths (for example `test_datasource_concurrency_manager.py:114-123`). Otherwise it raises `IndexDeletedException` if the row is gone and `StaleRunException` if the token differs.
- `IndexInfo.rotate_run_token(index_id: str, *, set_fetch_start: bool = False, error_text: str | None = None) -> str` is a classmethod that runs one UPDATE writing `uuid4().hex` and returns the new token. The mode is chosen with `error_text is not None`. Columns written in each mode:
  - plain: `run_token` only, and `update_date` is untouched
  - `set_fetch_start=True`: `run_token`, `fetch_started_at=now`, `is_fetching=True`, `is_queued=False`, `error=False`, `text=""`
  - `error_text=...`: `run_token`, `error=True`, `text`, `is_fetching=False`, `is_queued=False`

**How it's done:**
- **Keeping the columns out of `update()`.** `session.get` and `session.merge` live in `BaseModelWithSQLSupport.update` (`base.py:532-546`); `IndexInfo.update` (`index.py:488-492`) only calls `super()`. Override the full body in `IndexInfo.update` and leave `base.py` untouched: open the session, `existing = session.get(...)`, copy `existing.run_token` and `existing.fetch_started_at` onto `self`, then `session.merge` and commit. Keep the existing `StaleDataError` to `IndexDeletedException` mapping so `test_update_index_not_found` stays green. Run `test_index_info.py` in full.
- **Keeping them out of the schema.** Mark both fields `exclude=True` so they stay out of `model_dump` and the JSON/OpenAPI schema.
- **SQL tests with a mocked engine.** Compile each captured statement with `postgresql.dialect()`. Assert the SQL contains `run_token IS NOT DISTINCT FROM` and that a bound `None` renders as the NULL comparison. Mock `rowcount` as 0 or 1 to drive the guard and existence branches.

- [ ] **Step 1: Write failing tests.**
  - `test_guarded_write_dropped_on_token_mismatch`: bind "a" with rowcount 0 and the existence check returning the row. `set_error("x")` must raise exactly `StaleRunException`.
  - `test_guarded_write_deleted_row_raises_index_deleted`: assert the exact type.
  - `test_update_progress_stale_not_converted_to_index_deleted`.
  - `test_guarded_sql_uses_is_not_distinct_from`: compiled SQL, NULL rule.
  - `test_null_token_lifecycle`: `tests/conftest.py:143-149` mocks `get_engine`, so a real DB load is impossible. Simulate it the way the ORM builds instances: `IndexInfo.__new__(IndexInfo)` plus `object.__setattr__` for each field, with no `__pydantic_private__`, and patch `codemie.rest_api.models.index.Session` as at `test_index_info.py:646`. On that unbound instance and a tokenless row, run `start_fetching -> set_queued -> clear_queued -> start_progress -> move_progress -> complete_progress`. All succeed, and `set_queued`/`clear_queued` still bump `update_date`.
  - `test_rotate_plain_writes_token_only`.
  - `test_rotate_set_fetch_start_columns`: asserts `text == ''`.
  - `test_rotate_error_text_columns`.
  - `test_start_fetching_sets_fetch_started_at`.
  - `test_token_rotated_after_load_survives_update`.
  - `test_guarded_columns_not_in_model_dump_or_schema`.
  - `test_ensure_current_run_noop_when_unbound`.
- [ ] **Step 2:** Run `poetry run pytest tests/codemie/rest_api/models/test_index_info.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - Make `start_fetching`, `start_progress`, `move_progress`, `decrease_progress`, `update_progress`, `complete_progress` and `set_error` targeted guarded UPDATEs. Convert `set_queued` and `clear_queued` from `update()` the same way, keeping their `update_date` bump.
  - On 0 rows, call the shared `_raise_for_missed_write()`, which checks whether the row exists and raises the matching exception.
  - In `update_progress`, replace the substring `"deleted"` match with `except IndexDeletedException` / `except StaleRunException: raise`.
  - `start_fetching` also sets `fetch_started_at=now()`.
  - Write the migration: add both columns, and drop them on downgrade.
- [ ] **Step 4:** Re-run the tests and expect PASS. Then run `make check-alembic` and `poetry run pytest tests/codemie/rest_api/routers/test_contract_baseline.py -v`. Expected: PASS.
- [ ] **Step 5:** Commit: `EPMCDME-13219: Add run-token columns and guarded writes to IndexInfo`

`Test-first: yes — test_guarded_write_dropped_on_token_mismatch fails because set_error writes regardless of token`

### Task 2: Thread the token through processor and concurrency manager; stale handling

**Files:**
- Modify: `src/codemie/datasource/base_datasource_processor.py`:
  - `__init__`
  - `schedule` at `:120-144`
  - `process` at `~:190-275`, including the guardrail handler
  - `reprocess`, `resume`, `incremental_reindex`
  - `_cleanup_data` at `:462-471`
  - `_process_batch` at `:766`, including the per-future handler around `:814`
  - `_try_commit_stats` at `:860`
  - `_process_document` / `_store_document_chunks` at `:949-956` and `:1054`, including the tenacity retry
- Modify: `src/codemie/datasource/datasource_concurrency_manager.py:96-150`
- Modify: `src/codemie/triggers/bindings/cron.py` `__run_resume`
- Test: `tests/codemie/triggers/bindings/test_cron.py`
- Modify: `src/codemie/datasource/sharepoint/sharepoint_datasource_processor.py`: `__init__`, `_on_process_end` at `:321`, `_cleanup_data_for_incremental_reindex`
- Test: `tests/codemie/datasource/test_base_datasource_processor.py`
- Test: `tests/codemie/datasource/sharepoint/test_sharepoint_datasource_processor.py`. Rewrite the existing `_on_process_end` tests at `~:667-700`, which mock `update()`, against the guarded UPDATE.
- Modify (add tests, keep the existing ones): `tests/codemie/datasource/test_datasource_concurrency_manager.py`

**Interfaces:**
- Consumes the Task 1 API.
- Produces `BaseDatasourceProcessor(..., run_token: str | None = None)` and the same kwarg on `SharePointDatasourceProcessor.__init__`. The processor calls `index.bind_job_token(run_token)` once, and nothing re-reads the token afterwards.
- Defines the helper `_stale(self) -> bool`. It calls `ensure_current_run()`, returns `True` and logs on `StaleRunException`, and returns `False` when unbound.

- [ ] **Step 1: Write failing tests.**
  - `test_old_job_finishing_late_leaves_new_index_intact`: the processor is bound to "old" and the row has been rotated to "new". Expect no ES bulk write, no `_cleanup_data`, no `set_error`, no `_on_process_end` and no error callback. `process` returns without raising.
  - `test_loader_runtime_error_after_rotation_returns_quietly`: the loader raises `RuntimeError` after rotation. `process` returns normally with no `set_error`, no `_on_process_end` and no callback.
  - `test_rotation_between_batches_stops_before_next_batch`: no `_cleanup_data_for_incremental_reindex` and no executor submit for the second batch.
  - `test_rotation_mid_batch_stops_before_next_add_documents`: the token rotates between two sources of the same batch. There is no second `store.add_documents` call, the tenacity retry doesn't retry `StaleRunException`, and the per-future handler re-raises it.
  - `test_stale_entry_returns_normally_with_limit_disabled`: with `DATASOURCE_CONCURRENCY_LIMIT_ENABLED=False` (the default, `config.py:223`), a stale `reprocess`, `resume` and `incremental_reindex` each log and return without raising. The same holds for `_resume_sharepoint` called from cron `__run_resume`, which logs no "failed to resume".
  - `test_stale_guardrail_blocked_does_not_delete_index`.
  - `test_reprocess_resume_incremental_stale_skip_es_delete`: covers `indices.delete` and `delete_by_query`, including SharePoint `_cleanup_data_for_incremental_reindex`.
  - In `test_datasource_concurrency_manager.py`:
    - `test_stale_queued_job_after_slot_runs_nothing`: neither `indices.delete` nor `process_func` is called.
    - `test_run_with_limit_on_and_index_info_none`: `process_func` runs and there's no guard call.
  - `test_stale_run_reraised_through_process_batch_and_commit_stats`.
  - `test_non_sharepoint_lifecycle_unchanged_with_null_token`.
  - `test_on_process_end_clears_only_access_token_and_expires_at_when_token_matches`: the other `sharepoint` keys are untouched.
- [ ] **Step 2:** Run the three test files. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - At the start of `reprocess`, `resume` and `incremental_reindex`, run `if self._stale(): return`. Each check sits outside `_cleanup_data`'s own `try` and before any `indices.delete` or `delete_by_query`. It logs and returns rather than raising, because with the concurrency limit off (the default) `run()` calls `process_func` directly and these entries sit outside `process()`'s `try`.
  - Call `ensure_current_run()` at the top of `_process_batch`, before `_cleanup_data_for_incremental_reindex` and the executor submit.
  - Also call it right before each `store.add_documents` in `_store_document_chunks` / `_process_document` (`:949-956`, `:1054`), because batch sources run in a `ThreadPoolExecutor` (`:814`) and a rotation can land mid-batch. Exclude `StaleRunException` from the `_process_document` tenacity retry (`retry=retry_if_not_exception_type(StaleRunException)` or equivalent), and re-raise it from the per-future result handler.
  - `DatasourceConcurrencyManager.run`, after acquiring the slot:
    - It calls `if index_info is not None: index_info.ensure_current_run()`, because code and git call `run()` without `index_info` (`code_datasource_processor.py:175`).
    - On `StaleRunException` it logs, skips `process_func`, releases the slot in `finally` and returns.
    - `IndexDeletedException` propagates as today.
    - `set_queued` and `clear_queued` go through the bound index.
  - In `process`, put `except StaleRunException: log; return` before the other handlers.
  - Wrap the call to `process_func` in `DatasourceConcurrencyManager.run` with `except StaleRunException: log; return` in both limit modes, and do the same in cron `__run_resume`, so a stale job raised from anywhere stops quietly.
  - The broad handler checks `if self._stale(): return` right after its `self.index is None` branch. The `GuardrailBlockedException` handler starts with the same check, before `indices.delete`.
  - `_process_batch` and `_try_commit_stats` re-raise `StaleRunException` from their broad handlers.
  - `_on_process_end` becomes one guarded UPDATE. It uses a JSONB key update (`jsonb_set` or `||`) that writes only `sharepoint.access_token` and `sharepoint.expires_at`.
- [ ] **Step 4:** Re-run. Expected: PASS.
- [ ] **Step 5:** Commit: `EPMCDME-13219: Drop state and index writes from stale datasource jobs`

`Test-first: yes — test_old_job_finishing_late_leaves_new_index_intact fails because the old job's complete_progress overwrites the row`

### Task 3: Typed SharePoint errors

**Files:**
- Modify: `src/codemie/datasource/exceptions.py:40-47`
- Modify: `src/codemie/datasource/loader/sharepoint_loader.py`:
  - `_validate_creds`
  - `_get_oauth_access_token`
  - `_get_app_access_token` at `:324`
  - `_get_site_id` at `:360`
  - `_make_graph_request` at `:411-453`
  - `_get_all_drives` and the root-folder calls
  - `_download_and_extract_file` at `:1042-1074`, with failure counting at `:989`
  - `fetch_remote_stats` and `lazy_load` broad handlers
- Modify: `src/codemie/datasource/sharepoint/sharepoint_datasource_processor.py` to override `_validate_indexing_result`
- Test: `tests/codemie/datasource/loader/test_sharepoint_loader.py`. Update the `MissingIntegrationException` assertions at `:435-440`.
- Test: `tests/codemie/datasource/sharepoint/test_sharepoint_loader.py`. Update the `MissingIntegrationException` assertions at `:1336-1346`.
- Test: `tests/codemie/datasource/sharepoint/test_sharepoint_datasource_processor.py`

**Interfaces:**
- Produces `SharePointAuthException(UnauthorizedException)` and `SharePointAccessException(UnauthorizedException)`. Each overrides `__init__(self, message: str)` and calls `Exception.__init__(self, message)`, so `str(ex) == message`. Tasks 6 and 7 use that text as both `details` and `IndexInfo.text`.
- Produces `_make_graph_request(url, retry_count=0, *, raise_on_access_error: bool = False)`. Only `_get_all_drives` and root-folder calls (`folder_path == 'root'`) pass `True`. `_resolve_folder_start` and subfolder calls never do.
- `_get_site_id` keeps its direct `requests.get` and maps 401/403/404 to the typed errors in place. Timeouts, connection errors and other statuses keep today's `UnauthorizedException`.
- The recursive retries inside `_make_graph_request` (`:429`, `:436`, `:452`) pass `raise_on_access_error` through, so a 429 followed by a 403 still raises.
- Existing test fakes that stand in for `_make_graph_request`, `fake_graph(url)` and `mock_request_side_effect(url)` in both loader test files, accept `**kwargs` so the new keyword doesn't cause a `TypeError`.

- [ ] **Step 1: Write failing tests.**
  - Parametrized typed-error tests:
    - a final 401
    - `invalid_client`
    - `invalid_tenant`
    - an expired OAuth token
    - a missing OAuth token from `_validate_creds` or `_get_oauth_access_token`, which raises `SharePointAuthException`
    - a site 401/403/404
    - a 403/404 from `_get_all_drives` or the root folder

    Each expects the typed class, `str(ex) == message`, a message containing the site URL and "Save & Reindex", and no AADSTS or HTTP code in the message.
  - `test_site_lookup_timeout_not_typed_auth_error`: a timeout or a 500 still raises `UnauthorizedException`.
  - `test_429_then_403_on_drive_list_raises_typed_access_error`: the flag survives the retry.
  - `test_subfolder_and_resolve_folder_start_404_still_skipped`.
  - `test_page_and_list_403_404_still_skipped`.
  - `test_single_file_403_still_skipped`: one file 403 and others succeed. The run completes and the 403 counts as failed.
  - `test_all_403_zero_chunks_reports_permission_error`: the rule is 0 chunks AND `forbidden_file_count > 0` AND `forbidden_file_count == _total_files_failed`. The SharePoint `_validate_indexing_result` raises `SharePointAccessException`.
  - `test_zero_files_zero_chunks_keeps_existing_result`.
  - `test_typed_errors_reraised_from_fetch_remote_stats_and_lazy_load`.
  - `test_typed_errors_reraised_from_download`: raised inside the `try`.
- [ ] **Step 2:** Run both `test_sharepoint_loader.py` files and `test_sharepoint_datasource_processor.py`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - Map responses to the typed errors and log the codes.
  - Update the `fake_graph` / `mock_request_side_effect` fakes to accept `**kwargs`.
  - `_download_and_extract_file` catches the 403 `HTTPError` explicitly and increments `forbidden_file_count` on the loader. It keeps counting the file as failed. Put `except (SharePointAuthException, SharePointAccessException): raise` before `except Exception`.
  - The SharePoint `_validate_indexing_result` override applies the all-403 rule, and otherwise defers to `super()`.
  - Re-raise the typed errors from the broad handlers in `fetch_remote_stats` and `lazy_load`.
- [ ] **Step 4:** Re-run the same files. Expected: PASS.
- [ ] **Step 5:** Commit: `EPMCDME-13219: Raise typed SharePoint auth and access errors`

`Test-first: yes — test for invalid_client fails because the message is the generic "Cannot retrieve data from SharePoint"`

### Task 4: Loader stops a stale job before each Graph/token request

**Files:**
- Modify: `src/codemie/datasource/loader/sharepoint_loader.py`:
  - `_get_access_token` at `:303`, `_get_app_access_token`, `_get_site_id`
  - `_make_graph_request`, including its retry loop
  - `_download_and_extract_file` at `:1042-1074`
  - `lazy_load` at `:1330`, `fetch_remote_stats` at `:1542-1597`
- Modify: `sharepoint_datasource_processor.py` `_init_loader`, which passes the guard
- Test: `tests/codemie/datasource/loader/test_sharepoint_loader.py`. This is the copy that holds the `_make_graph_request`/download tests.

**Interfaces:**
- Consumes `StaleRunException` (Task 1) and the typed errors (Task 3).
- Produces `SharePointLoader(..., run_guard: Callable[[], None] | None = None)`. The processor passes `index.ensure_current_run`.

- [ ] **Step 1: Write failing tests.**
  - `test_run_guard_called_before_every_request_and_between_retries`: `requests` is mocked to fail twice and the guard raises on its second call, so exactly one HTTP call is made.
  - `test_run_guard_checked_before_file_download`: the guard raises from inside the `try`. The download is not requested, and `StaleRunException` propagates.
  - `test_stale_run_reraised_from_fetch_remote_stats_and_lazy_load`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - Call `self._run_guard()`, when it is set, before each `requests` call, before each retry and before each file download.
  - Extend the Task 3 re-raise clauses to `except (StaleRunException, SharePointAuthException, SharePointAccessException): raise` in `_download_and_extract_file`, `fetch_remote_stats` and `lazy_load`.
  - Don't re-read credentials (NG3).
- [ ] **Step 4:** Re-run. Expected: PASS.
- [ ] **Step 5:** Commit: `EPMCDME-13219: Stop stale SharePoint loaders before each Graph request`

`Test-first: yes — test_run_guard_called_before_every_request_and_between_retries fails because no guard exists`

### Task 5: Rotate the token on create, full reindex, cron and watchdog resume

**Files:**
- Modify: `IndexInfo.new` at `index.py:717`, adding the optional `run_token: str | None = None` kwarg
- Modify: `sharepoint_datasource_processor.py:207` `_init_index`
- Modify: `rest_api/routers/index/kb_sharepoint.py`, the create and `full_reindex=True` branches
- Modify: `triggers/actors/datasource.py`: `reindex_sharepoint` at `:641`, `_resume_sharepoint` at `:935`, and the inactive-owner `set_error` in `resume_stale_datasource` at `:1155-1161`
- Test: `tests/codemie/triggers/actors/test_actor_datasource.py`, `tests/codemie/triggers/bindings/test_cron.py`, `tests/codemie/datasource/sharepoint/test_sharepoint_datasource_processor.py`

**Interfaces:** Consumes `rotate_run_token`, `bind_job_token` and `run_token=`.

- [ ] **Step 1: Write failing tests.**
  - `test_create_sets_run_token`: `_init_index` generates the token and passes it to `IndexInfo.new`, and the processor is bound to it before queueing. The job then reaches `start_fetching` without `StaleRunException`.
  - `test_non_sharepoint_create_leaves_run_token_null`.
  - `test_full_reindex_rotates_before_schedule_after_checks`: a 422 or `ValueError` path writes no token.
  - `test_reindex_sharepoint_rotates_before_concurrency_run`: the processor gets the returned token, the row is not re-read, and the token is written before `DatasourceConcurrencyManager.run`.
  - `test_resume_sharepoint_rotates_only_token_after_claim`: credential early returns write no token.
  - `test_failed_claim_writes_nothing`, in `test_cron.py`.
  - `test_inactive_owner_sharepoint_row_with_token_reaches_error`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - Create: generate the token in `SharePointDatasourceProcessor._init_index`, pass it to `IndexInfo.new`, and bind it on the processor there. Binding in `__init__` would bind `None` on create.
  - Full reindex: call `rotate_run_token(id)` right before `schedule()`, after the 422 and `ValueError` checks.
  - Cron: call `rotate_run_token(id)` before the concurrency queue.
  - Pass the token to the processor constructor on both paths.
  - `_resume_sharepoint`: rotate after the credential early returns (`:942-958`).
  - `resume_stale_datasource`: after the claim, bind the row's current `run_token` before the inactive-owner `set_error`. SharePoint isn't in `UNSUPPORTED_RESUME_TYPES`, so `:1142` is untouched.
  - Create validation logic stays unchanged.
- [ ] **Step 4:** Re-run. Expected: PASS.
- [ ] **Step 5:** Commit: `EPMCDME-13219: Rotate the SharePoint run token on every job request`

`Test-first: yes — test_reindex_sharepoint_rotates_before_concurrency_run fails because no token is written`

### Task 6: Recovery save in `update_knowledge_base_sharepoint`

**Files:**
- Modify: `src/codemie/rest_api/routers/index/kb_sharepoint.py:~190-306`. The OAuth empty-token 422 is at `:155-161` and the `cron_expression` scheduler update at `:279-289`.
- Modify: `rest_api/routers/index/_common.py:49-50`, adding `SHAREPOINT_FETCH_RESTARTED`
- Create test: `tests/codemie/rest_api/routers/test_kb_sharepoint_update.py`
- Test: `tests/codemie/rest_api/routers/test_contract_baseline.py`, run only

**Interfaces:**
- Consumes Tasks 1, 3 and 5.
- Produces `_is_recovery_save(index: IndexInfo, request, setting) -> bool`.

**When a save is a recovery save.** It needs `full_reindex=False` and `index.is_fetching is True`, and one of these must hold:
- A fetch-relevant field changed: site URL, `setting_id`, auth type or OAuth fields, a new non-empty `access_token`, include pages/documents/lists, files filter, or max file size.
- For integration auth only, the integration's `update_date` is later than `fetch_started_at`, with NULL counting as changed. The integration is resolved through `SettingsService.retrieve_setting` with the job's fallback.

`_kb_index_mock` in `test_contract_baseline.py` is a bare `MagicMock`, so its `is_fetching` is a truthy mock, not `True`. The `is True` check keeps it on the plain edit path, which is why the check must be an identity check.

**Order:** load and snapshot, compare, check the integration, pre-check, `update_index`, rotate, schedule `reprocess`.

**Pre-check.** It is `check_sharepoint_connection`. For OAuth, it first checks that a token is present, then `_validate_creds` (`sharepoint_loader.py:391-409`) does the same site lookup through `_get_site_id` with that token, so a 401 there is a failed pre-check with the typed auth text. A `ValueError` from `get_sharepoint_creds` counts as a failed pre-check.

**On failure (recovery branch only).** Call `rotate_run_token(id, error_text=text)` and skip `update_index`:
- `text` is the typed message, or `ex.details` for an `ExtendedHTTPException`, whose `str(ex)` is empty.
- The OAuth empty-token 422 in the recovery branch carries the typed Microsoft sign-in message (sign in with Microsoft again on the edit page, then use "Save & Reindex") in both `details` and `error_text`. It does not reuse the `auth_type` developer string from `kb_sharepoint.py:155-161`; that string stays unchanged outside the recovery branch. The row ends with `error=True`, `is_fetching=False` and `text == details`, and the config is unchanged.

**On success.** Call `update_index`, then `rotate_run_token(id, set_fetch_start=True)`, then schedule. The recovery branch keeps the existing `cron_expression` scheduler update. Add no new state values and keep the response shape.

- [ ] **Step 1: Write failing tests.**
  - `test_recovery_save_passing_precheck_saves_rotates_and_schedules`: the message is `SHAREPOINT_FETCH_RESTARTED`, the `set_fetch_start` rotation is applied, and `reprocess` is scheduled with the new token. The `cron_expression` scheduler update still runs.
  - `test_recovery_save_failing_precheck_returns_422_sets_error_and_keeps_config`: `message=INCORRECT_DATASOURCE_SETUP_MESSAGE`, and `details` equals the typed text, which also equals `IndexInfo.text`. `is_fetching=False` and `update_index` is not called.
  - `test_get_sharepoint_creds_value_error_is_failed_precheck`.
  - `test_oauth_recovery_without_token_is_422_and_row_in_error`: `row.text == details`, `is_fetching is False`, and the text contains "Microsoft" and "Save & Reindex" and contains neither `auth_type` nor `oauth_codemie`.
  - `test_oauth_recovery_site_lookup_401_is_422_with_typed_text`: a token is present but the site lookup returns 401. Expect a 422 with the typed auth text, the row in Error, and no `update_index` call.
  - `test_recovery_triggered_by_integration_update_date_and_null_fetch_start`: integration auth.
  - `test_oauth_ignores_integration_update_date`.
  - `test_full_reindex_true_never_takes_recovery_branch`.
  - `test_non_fetching_or_irrelevant_edit_keeps_edit_successful`: no schedule and no rotation, including on a failed check outside the recovery branch.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3: Implement** as described above.
- [ ] **Step 4:** Re-run, together with `poetry run pytest tests/codemie/rest_api/routers/test_contract_baseline.py -v`. Expected: PASS.
- [ ] **Step 5:** Commit: `EPMCDME-13219: Restart SharePoint fetch on a recovery save`

`Test-first: yes — test_recovery_save_passing_precheck_saves_rotates_and_schedules fails because a plain Save returns EDIT_SUCCESSFUL and schedules nothing`

### Task 7: Fetching time-limit sweep

**Files:**
- Modify: `config/datasources/datasources-config.yaml:162-170`, adding `fetch_timeout_seconds: 1800`
- Modify: `src/codemie/datasource/datasources_config.py:120-130`, declaring `fetch_timeout_seconds: int = 1800` on `SharePointConfig` so config files without the key, such as the mock-graph override, still load
- Modify: `index.py`, adding the claim query next to `try_claim_for_resume` at `:1102`
- Modify: `triggers/bindings/cron.py:498` `__watch_stale_indexing`
- Test: `tests/codemie/rest_api/models/test_index_info.py`, `tests/codemie/triggers/bindings/test_cron.py`

**Interfaces:**
- Produces `IndexInfo.get_expired_sharepoint_fetching(timeout_seconds: int, limit: int) -> list[IndexInfo]`.
- Produces `IndexInfo.try_expire_fetch(index_id: str, timeout_seconds: int, message: str) -> bool`. It is one conditional UPDATE: `index_type = knowledge_base_sharepoint AND is_fetching AND (fetch_started_at IS NULL OR fetch_started_at < now - limit)`. It rotates the token to a new non-null value and sets Error, using the `error_text` column set from Task 1. The SQL is tested the same way as Task 1: compiled with `postgresql.dialect()`, with `rowcount` mocked.

- [ ] **Step 1: Write failing tests.**
  - `test_expires_sharepoint_fetching_over_limit_and_null_fetch_start`.
  - `test_try_expire_fetch_sql_filters_sharepoint_type`.
  - `test_does_not_touch_non_sharepoint_fetching`.
  - `test_message_integration_vs_oauth_variant`: both variants contain "did not finish within 30 minutes" and "Save & Reindex". The integration variant points to the integration details; the OAuth variant names Microsoft sign-in on the edit page.
  - `test_second_claim_returns_false`.
  - `test_sharepoint_config_loads_without_fetch_timeout_key`.
  - `test_failing_sweep_still_runs_resume`.
  - `test_raising_get_stale_in_progress_still_runs_sweep`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - Call the sweep from inside the existing `__watch_stale_indexing`, after the resume loop. Wrap the sweep in its own `try/except` that logs, and isolate the resume part the same way so either can fail without blocking the other. Both run under the same enable gates (NG9).
  - Build the message from the limit in minutes: "The fetch did not finish within {limit_minutes} minutes." followed by the remedy (check the integration details, or sign in with Microsoft again on the edit page for OAuth) and "then use Save & Reindex" (17334 AC4).
  - Leave `get_stale_in_progress` unchanged.
- [ ] **Step 4:** Re-run. Expected: PASS.
- [ ] **Step 5:** Commit: `EPMCDME-13219: Move SharePoint fetches past the time limit to Error`

`Test-first: yes — test_expires_sharepoint_fetching_over_limit_and_null_fetch_start fails because no sweep exists`

### Task 8: End-to-end verification and quality gates (API/CLI only)

Requested explicitly by the user, against the spec's Verification section. This task uses Bash and `curl` only, with no browser. It runs against the local backend (`:8080`) and the mock Graph service from the ticket's repro notes, run 2. That service is the workspace-root mock-graph compose override: site names pick the behaviour, and the login mock answers `login.microsoftonline.com`. Record `is_fetching`, `is_queued`, `error`, `text` and the document count after each step, read via `GET /v1/index/<id>`.

- [ ] **Step 0: Set up.**
  - From the workspace root, run `docker compose -f docker-compose.yaml -f docker-compose.mock-graph.yaml up -d --build mock-graph mock-login codemie postgres elasticsearch`. The rebuild applies the Task 1 migration on startup; confirm with `docker compose logs codemie | grep -i alembic`.
  - `export CODEMIE_TOKEN=<bearer token for admin@codemie.ai from the local login>`, and send `-H "Authorization: Bearer $CODEMIE_TOKEN" -H "Content-Type: application/json"` on every call.
  - Create an integration: `POST /v1/settings/user` with `{"alias":"sp-mock","project_name":"admin@codemie.ai","credential_type":"SharePoint","credential_values":[{"key":"tenant_id","value":"11111111-1111-1111-1111-111111111111"},{"key":"client_id","value":"mock-client"},{"key":"client_secret","value":"mock-secret"}]}`. Note its id as `$SETTING_ID`.
- [ ] **Step 1: Hang.** `POST /v1/index/knowledge_base/sharepoint` with `{"name":"sp-v-hang","project_name":"admin@codemie.ai","description":"verify","site_url":"https://mock.sharepoint.com/sites/repro-hang","auth_type":"integration","setting_id":"'$SETTING_ID'"}`. Expect a status of Fetching (`is_fetching=true`) after about 30 s.
- [ ] **Step 2: Recovery save.** `PUT /v1/index/knowledge_base/sharepoint?full_reindex=false` with `{"name":"sp-v-hang","project_name":"admin@codemie.ai","site_url":"https://mock.sharepoint.com/sites/ok-site"}`.
  - Expect a 200 whose message is "Saved. Fetching restarted with the updated details.".
  - The status then goes Fetching (or Queued), then Completed with 3 documents.
  - The mock-graph log shows no old-site data call after the save.
- [ ] **Step 3: Still-invalid cases.** The mock site lookup always succeeds, so the site name alone can't fail the pre-check. Start each case from a fresh `repro-hang` datasource created as in Step 1.
  - (a) OAuth with no token: `PUT ...?full_reindex=false` with `{"name":"<ds>","project_name":"admin@codemie.ai","auth_type":"oauth_codemie","site_url":"https://mock.sharepoint.com/sites/ok-site"}`.
    - Expect a 422 whose `details` carry the typed Microsoft sign-in text (no `auth_type` or `oauth_codemie`), and the row in Error with `text == details` and `is_fetching=false`.
    - `site_url` is still `repro-hang` and `auth_type` is still integration.
    - For contrast, create another fresh `repro-hang` datasource and wait until it is Fetching, because the first one is now in Error and no longer qualifies for a recovery save. Send the same body plus `"access_token":"<fake-oauth-token>"` (a fake JWT) with `full_reindex=false`. Expect 200 with `SHAREPOINT_FETCH_RESTARTED` and a restart.
  - (b) Bad integration: create a second integration with `client_secret` `"bad"`, or a `tenant_id` starting with `"dead"`. Then `PUT ...?full_reindex=false` with `{"name":"<ds>","project_name":"admin@codemie.ai","setting_id":"<bad id>"}`. Expect a 422 whose `details` carry the typed auth text (client ID/secret or tenant ID, plus "Save & Reindex"), the row in Error with the same text, and no code in the text.
  - (c) Access failure: `PUT ...?full_reindex=false` with `{"name":"<ds>","project_name":"admin@codemie.ai","site_url":"https://mock.sharepoint.com/sites/repro-404"}`. Expect a 200 and a restart, after which the job sets Error with the typed access text, which includes the site URL.
- [ ] **Step 4: Quality gates.** Run `make ruff`, `make license-check`, `make check-alembic` and `poetry run pytest tests/ --skip-enterprise`. Expected: all pass.
- [ ] **Step 5: OpenAPI snapshot (AC9).** Run `poetry install -E enterprise --sync && poetry run pytest tests/codemie/rest_api/router_guards/test_openapi_snapshot.py -v` once. Expected: PASS. If the enterprise extra can't be installed, report "not run", never PASS.
- [ ] **Step 6:** Commit only if verification changed tracked files: `EPMCDME-13219: Fix issues found in SharePoint recovery verification`

`Test-first: no — verification run`

---

## Negative-constraint pass

- **Columns excluded from `update()`, the API and OpenAPI** (spec 1, AC9): Task 1 (merge copy-back, schema test) and Task 8 (snapshot). No task adds them to a request or response model.
- **Text is cleared to `""`, never NULL** (NOT NULL column): Task 1.
- **A stale job does no ES write or delete, no status write, no `_on_process_end` and no error callback, and stops without raising** (spec 2, AC8): Task 2 covers the API, queued, between-batch, mid-batch and guardrail paths, with the concurrency limit both on and off.
- **A deleted row still raises `IndexDeletedException`; stale is never converted:** Tasks 1 and 2.
- **The new job doesn't wait for the old one to stop:** Tasks 5 and 6 rotate and schedule without waiting.
- **A failed pre-check doesn't save the config** (AC7): Task 6 skips `update_index`, including the empty-token, `ValueError` and `ExtendedHTTPException` cases.
- **No new state values** (spec 5): Task 6.
- **Watchdog resume changes only the token** (spec 3): Task 5.
- **Error codes go to logs only:** Task 3.
- **A single file, subfolder, page or list 403/404 is still skipped:** Task 3, with the flag only on the drive-list and root calls.
- **NG1 and NG7** (other types unchanged, no time limit for them): Tasks 1 and 2 (null-token tests and `index_info=None` in `run()`), Task 5 (non-SharePoint create) and Task 7 (type filter).
- **NG2:** create validation logic is unchanged. Create's 422 `details` now carry the typed text, because create shares the loader that Task 3 changes. Task 5 only adds the token.
- **NG3** (integration edits don't reach a running job): Task 4 adds no credential refresh.
- **NG4 and NG5:** UI, out of scope.
- **NG6** (no timeout or retry tuning): Tasks 3 and 4 leave `loader_timeout` and `max_retries` alone.
- **NG8** (no early slot freeing): in Task 2 a stale job releases the slot only on the existing `finally` path, after acquiring it.
- **NG9:** Task 7 runs only under the existing gates.
- **NG10** (no row re-read in `reindex_sharepoint`): Task 5 test.

## Implementer notes

Settle these while implementing. None of them changes a task's scope.

- **Root-folder 403 (Task 3).** A typed access error on one drive's root fails the run. On a multi-library site, say in the code comment whether that is intended, and add a test with one forbidden library.
- **`ValueError` text (Task 6).** `settings.py:1792` puts the user id into the message. Map it to a fixed user-terms "integration not found" text before it reaches `IndexInfo.text`.
- **Integration lookup failure (Task 6).** If `retrieve_setting` fails while comparing `update_date` on a Fetching row, treat it as a failed pre-check.
- **Full-reindex rotation point (Task 5).** Rotate between `_get_sharepoint_creds_for_reindex` (`kb_sharepoint.py:299`) and `_create_sharepoint_processor_for_reindex` (`:300`).
- **`_on_process_end` (Task 2).** The guarded UPDATE no longer persists `last_reindex_triggered_at` on OAuth error paths. Either include it in the UPDATE or note in the code that dropping it is intended.
- **Schema test (Task 1).** Use `model_json_schema(mode='serialization')`. The default validation mode still lists `exclude=True` fields.
- **Router fixtures (Task 6).** `client`, `headers` and `_auth` live in `test_contract_baseline.py:62-83`. Define them in the new test file, or move them to `routers/conftest.py`.
- **Task 8 runnability.** Get the token from `/v1/local-auth/login`, and look up each datasource id after create (for example `GET /v1/index?search=<name>`).
- **Secret scan (Task 8).** Add `make gitleaks` to Step 4, or run `make verify` plus `make check-alembic`.
