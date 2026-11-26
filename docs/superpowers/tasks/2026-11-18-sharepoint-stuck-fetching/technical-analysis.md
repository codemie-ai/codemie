# Technical Research

**Task**: sharepoint datasource fetching indexing edit update status integration (EPMCDME-13219)
**Generated**: 2026-11-17
**Research path**: filesystem
**Workspace root**: the `codemie-dev` workspace that holds the backend and UI checkouts
**Repositories (revision)**: codemie `44cae2497` (main), codemie-ui `c30bd6125` (main), codemie-sdk `0b34f24f` (main), codemie-onboarding `3dccfbd` (main)

Note: Grep/Glob tools were unavailable; search was done with shell grep/find. Nothing was executed or reproduced; all findings are from reading code.

---

## 1. Original Context

SharePoint datasource remains stuck in Fetching state after correcting integration details (EPMCDME-13219). When a datasource is configured with incorrect SharePoint integration details, it enters the Fetching state. If the user edits the datasource and provides the correct SharePoint integration details, the previous fetch operation should be suspended, closed, or invalidated, and a new fetch operation should start using the updated configuration. Currently, the datasource continues to show Fetching indefinitely. The corrected integration details are not effectively used, and the datasource does not fetch the required SharePoint documents. Steps: create SharePoint datasource with incorrect integration details; save and trigger fetching/indexing; datasource moves to Fetching; edit datasource with correct details; save and trigger fetch/reindex again; observe status and document fetching. Expected: previous fetch operation suspended/closed/cancelled/invalidated; datasource update applied; fresh fetch/indexing starts with corrected details; fetch completes successfully if valid; documents fetched and available; if fetching fails, datasource shows a clear failure state and actionable error message instead of staying in Fetching forever. Actual: Fetching indefinitely; previous fetch appears to remain active or unresolved; corrected details not used; user cannot recover by editing. Affected areas: SharePoint datasource integration, datasource edit/update flow, fetch/indexing job lifecycle management, fetch state handling, backend datasource processing, datasource status display. Acceptance criteria: on edit, previous fetch/indexing job with outdated/invalid integration details is cancelled/closed/invalidated; after saving corrected details a new fetch/indexing job starts with updated config; status does not remain stuck in Fetching indefinitely; corrected config results in documents fetched and indexed; if corrected config still invalid, datasource moves to clear failure state with actionable error message; edit flow works without deletion/recreation; no regression for other datasource types or existing reindexing flows.

(feature_area: sharepoint datasource fetching indexing edit update status integration; run_dir: docs/stories/2026-11-17-sharepoint-datasource-stuck-fetching/)

---

## 2. Codebase Findings

### Repository impact

- **codemie (backend)**: **affected**. Evidence: `codemie:src/codemie/rest_api/routers/index/kb_sharepoint.py` (create/update endpoints), `codemie:src/codemie/datasource/base_datasource_processor.py` (job lifecycle), `codemie:src/codemie/rest_api/models/index.py` (`is_fetching` state), `codemie:src/codemie/datasource/loader/sharepoint_loader.py`.
- **codemie-ui (frontend)**: **affected**. Evidence: `codemie-ui:src/pages/dataSources/DataSourceEditPage.tsx:54-67`, `utils/dataSourceUtils.ts:55-123`, `utils/dataSourceStatus.ts:30-60`, `components/DataSourceForm/hooks/useCreateIndex.ts:470-530`.
- **codemie-sdk**: **not_affected**. Evidence: grep for sharepoint / is_fetching in the repo finds nothing in `mcp/datasources/src/server.py`; remaining datasource hits are docs from other tasks only.
- **codemie-onboarding**: **not_affected**. Evidence: no sharepoint/datasource references in its .py/.ts/.tsx sources.
- (Within codemie-ui, `src/configs/onboarding/firstDataSource.ts` mentions SharePoint as a UI tour step only; unrelated to status logic.)

### Existing Implementations

**Purpose A: edit a SharePoint datasource and have the corrected integration details used**
- `codemie:rest_api/routers/index/kb_sharepoint.py:~190-306` `PUT /index/knowledge_base/sharepoint` (`update_knowledge_base_sharepoint`). Calls `kb_index.update_index(..., reset_error=False)` (persists site_url, filters, auth_type, setting_id, etc.). With `full_reindex=False` (default) it returns `EDIT_SUCCESSFUL` and schedules nothing. Only `full_reindex=True` resolves credentials (`_get_sharepoint_creds_for_reindex`) and calls `processor.schedule(background_tasks, processor.reprocess)`.
- The update endpoint does **not** call `check_sharepoint_connection`; the create endpoint does (`kb_sharepoint.py:~93-108`, 422 on failure).
- `IndexInfo.update_index` (`rest_api/models/index.py:887-960`) and `_update_sharepoint_fields` (`:846-880`): update config fields. Does not touch `is_fetching`, `completed` or `is_queued`. `error` is only cleared when `reset_error=True`; SharePoint passes False.
- Credentials: integration (setting) credentials are read once at request time via `SettingsService.get_sharepoint_creds` (`service/settings/settings.py:1776`) and passed into the processor constructor; `SharePointLoader` holds them (and caches the token in `_access_token`, `sharepoint_loader.py:303-322`) for the life of the job.
- Same credential lookup is repeated by scheduled reindex (`triggers/actors/datasource.py:640-720` `reindex_sharepoint`) and watchdog resume (`:935-985` `_resume_sharepoint`); both read from stored `index_info` and the setting.

**Purpose B: previous fetch is suspended/cancelled/invalidated when the datasource is edited**
- None found. Searched `cancel|abort|interrupt|run_id|job_id|generation` in `base_datasource_processor.py`, `datasource_concurrency_manager.py`, `rest_api/models/index.py`, `triggers/job_lock.py`, `kb_sharepoint.py`, `_common.py`. (`base_datasource_processor.py:756` `run_id` is a per-batch uuid, not a job handle.)
- Job launch: `BaseDatasourceProcessor.schedule` (`base_datasource_processor.py:120-144`) adds `datasource_concurrency_manager.run(target, index)` to FastAPI `BackgroundTasks`. No handle is stored; the thread is not addressable afterwards.
- `DatasourceConcurrencyManager.run` (`datasource/datasource_concurrency_manager.py:96-150`): semaphore per backend instance (default disabled, `config.py:223`; max 5, queue timeout 3600s). Only sets/clears `is_queued` and sets error on queue timeout.
- Cross-process lock `with_datasource_job_lock` (`triggers/job_lock.py:100-140`, PG advisory lock) wraps only trigger/cron/watchdog actors (`triggers/actors/datasource.py`), not the API-initiated `schedule()` path.
- All state writers target the row by id (`IndexInfo.update_progress`, `index.py:1144-1170`; `start_fetching` :494; `set_error` :671; `complete_progress` :646; `move_progress` :~560). No run identifier on `IndexInfo`, so an older job's later write lands on the same row as a newer job's.

**Purpose C: the Fetching state ends (success or failure) and the failure is shown with a usable message**
- State set: `process()` (`base_datasource_processor.py:~190-275`) calls `index.start_fetching` (`index.py:494`, sets `is_fetching=True`, `completed=False`, `error=False`) then `loader.fetch_remote_stats()`, then `start_progress` (`index.py:509`, `is_fetching=False`). Failure: `except Exception` -> `index.set_error(str(ex))` (`index.py:671`: `error=True`, `text`, `is_fetching=False`, `is_queued=False`), callbacks, re-raise. `IndexDeletedException` and `GuardrailBlockedException` have their own branches.
- `is_fetching=True` is cleared only by: `start_progress`, `move_progress`, `complete_progress`, `set_error`, `set_queued`, `decrease_progress` (all in `index.py`), plus file-processor paths (`datasource/file/file_datasource_update_processor.py:114,220`).
- SharePoint loader timing: every Graph/token request has `timeout=SHAREPOINT_CONFIG.loader_timeout` = 300s (`config/datasources/datasources-config.yaml:162-170`); `_make_graph_request` retries up to `max_retries=3` with no wait except 429 (`sharepoint_loader.py:411-453`).
- `fetch_remote_stats` (`sharepoint_loader.py:1542-1597`): first runs `_validate_creds` (raises `MissingIntegrationException` / `UnauthorizedException`), then wraps pages/documents/lists counting in `try/except Exception` that logs and continues (counts become 0).
- Error text: `UnauthorizedException` message is the fixed string "Cannot retrieve data from SharePoint" (`datasource/exceptions.py:40-44`); `_get_app_access_token` and `_get_site_id` log the underlying `requests` error and raise it without detail (`sharepoint_loader.py:342-344, 387-389`). Create-time connection errors are passed to the user as `details=str(e)` (`kb_sharepoint.py:~102-108`).
- Recovery of jobs stuck in progress: watchdog `__watch_stale_indexing` (`triggers/bindings/cron.py:476-520`) -> `IndexInfo.get_stale_in_progress` (`index.py:1074-1092`) with filter `completed==False AND error==False AND is_fetching==False AND update_date < now-300s` (`stale_indexing_threshold_seconds: 300`, yaml :195). The docstring states `is_fetching=True` rows are excluded on purpose (large remote fetches). Resume dispatch includes `knowledge_base_sharepoint` (`triggers/actors/datasource.py:~1090`). There is no timeout or recovery for `is_fetching=True` rows.

**Purpose D: UI shows the status and lets the user act on a datasource in Fetching**
- Status badge: `codemie-ui:src/pages/dataSources/utils/dataSourceStatus.ts:30-60` -> `isFetching = is_fetching && !error` -> title "Fetching" (pulsing). `DataSourceStatus.tsx` shows `item.text` as a tooltip only when `item.error`. List refresh: `DataSourcesPage.tsx:85-95` (timer re-fetch).
- Edit page: `DataSourceEditPage.tsx:54-67` `canFullReindex` returns false when `!completed && !error`; "Save & Reindex" button renders only if it is true (`:113-121`). So for a Fetching datasource only "Save" is offered.
- "Save" sends `PUT v1/index/knowledge_base/sharepoint?full_reindex=false&incremental_reindex=false` (`useCreateIndex.ts:~500`, `store/dataSources.ts:279-290`); "Save & Reindex" sets `reindexOnEdit=full_reindex` and sends `full_reindex=true` (`DataSourceForm.tsx:218-232`).
- List actions: `utils/dataSourceUtils.ts` `canFullReindex` (:67-88; requires completed or error; includes SharePoint), `canForceReindex` (:108-123; for not-completed, not-error items; **has no SharePoint branch**, and falls through to `return !isKBIndex(item)`, false for SharePoint), `canResumeIndexing` (:97-101; only Confluence and code indexes). `performFullReindex` (:174-240) for non-Microsoft-auth SharePoint sends only name, project_name, site_url with `full_reindex=true`; Microsoft-auth SharePoint opens `SharePointReindexAuthPopup` for a new token (`DataSourceActions.tsx:130-137`).
- Same `canEdit`-based gating pattern applies to every datasource type in the same file.

### Decisions Already in the Code

- Background job per API call, no handle: `schedule()` + FastAPI `BackgroundTasks` (`base_datasource_processor.py:120-144`). Alternative in repo: PG advisory lock for trigger paths (`triggers/job_lock.py`), recorded reason is duplicate prevention across nodes during failover. None found for API path.
- Fetching excluded from stale recovery: `get_stale_in_progress` (`index.py:1074-1092`); reason recorded in docstring (large remote datasets legitimately exceed threshold). Also `stale_datasource_service.py:226,407` skips `is_fetching` rows (lifecycle staleness, separate concern).
- Edit-only `PUT` does not reindex and does not reset error (`reset_error=False`, `kb_sharepoint.py`); reindex is opt-in via `full_reindex=True`. Convention across KB routers (`kb_atlassian.py:245,338` use the same `full_reindex` flags).
- OAuth SharePoint tokens are cleared in `_on_process_end` and scheduler creation is skipped for OAuth auth types (`sharepoint_datasource_processor.py:~290-320`); integration auth type is the only one stored by reference (`setting_id`).
- Progress writes use targeted SQL `UPDATE ... WHERE id` rather than full object merge (`index.py:1144`, recorded as EPMCDME-10036 metadata-revert fix).
- Error message to user = `str(exception)` stored in `IndexInfo.text`; UI shows it in a tooltip (`DataSourceStatus.tsx`).
- Data direction: credentials are stored by reference (`setting_id`) and resolved at job start, not stored on the datasource (except OAuth token, encrypted, in `IndexInfo.sharepoint.access_token`).

### Task Statements Checked Against the Code

- "Datasource with incorrect details moves to Fetching" -> holds for `process()` (`start_fetching` before `fetch_remote_stats`); but **contradicted for create via API with integration auth**: `check_sharepoint_connection` runs before scheduling and returns 422 (`kb_sharepoint.py:~93-108`). Incorrect details can reach the loader through an integration changed after creation, an edit (PUT has no connection check), a scheduled run, or for OAuth where only token presence is checked (`validate_connection` note, `sharepoint_loader.py:1526-1540`).
- "Datasource continues to show Fetching indefinitely" -> **unverified by code reading**. On an exception inside `process()` the code sets error and clears `is_fetching` (`index.py:671`); requests are bounded at 300s x up to 4 attempts per call. A path that leaves `is_fetching=True` indefinitely requires the executing thread/process to stop or hang without reaching the `except` (not found in code, not reproduced); once in that state no job in the repo clears it (`get_stale_in_progress` excludes it).
- "Previous fetch should be suspended/closed/invalidated" -> no mechanism exists (Purpose B). Keeps no existing mechanism in place.
- "Save and trigger fetch/reindex again" -> contradicted for the UI while Fetching: "Save & Reindex" and list "Reindex" require completed or error (`DataSourceEditPage.tsx:55`, `dataSourceUtils.ts:74`), and `canForceReindex` omits SharePoint (:108-123). "Save" alone applies the edit but starts no job (`kb_sharepoint.py`, `full_reindex=False`).
- "Corrected details not used" -> holds for the in-flight job (credentials and `_access_token` captured at construction, `sharepoint_loader.py:303-322`; no refresh from settings) and for the edit-only save (no job started).
- "If fetching fails, datasource shows clear failure with actionable message" -> partly holds: failure state exists (`set_error`, UI "Error" + tooltip). Message for auth/site failures is the generic "Cannot retrieve data from SharePoint" (`exceptions.py:40-44`).
- "No regression for other datasource types or existing reindexing flows" -> keeps in place shared code used by every type: `BaseDatasourceProcessor.process/schedule` (all processors under `datasource/`), `IndexInfo.start_fetching/set_error/get_stale_in_progress`, `DatasourceConcurrencyManager`, UI `getDataSourceStatusInfo`, `canFullReindex`.

### Consumers of Changed Contracts

Shared things the task area touches, with their other consumers (found by searching the name):
- `IndexInfo.is_fetching` (DB column `index.py:334`): `index.py` writers (`start_fetching` :494, `_reset_state` :528, `move_progress`, `decrease_progress`, `complete_progress` :646, `set_error` :671, `set_queued` :678, `get_all_for_user` :999, `ProgressUpdate` :274); `get_stale_in_progress` :1074; `stale_datasource_service.py:226,407`; `file/file_datasource_update_processor.py:79,114,220,231`; `provider/datasource/provider_datasource_import_service.py:208`; UI `dataSourceStatus.ts:33-34`, `types/entity/dataSource.ts:194,283`, `store/dataSources.ts:804` (list filter `is_fetching`).
- `BaseDatasourceProcessor.process/schedule/reprocess/resume/incremental_reindex`: every processor subclass (code, confluence, jira, xray, xwiki, azure devops, google, svn, git_faq, file, platform, sharepoint); `triggers/actors/datasource.py` (all `reindex_*`, `_resume_*`).
- `DatasourceConcurrencyManager.run`: `schedule()` and `triggers/actors/datasource.py:~700` (`reindex_sharepoint` calls it directly).
- `update_index` / `UpdateKnowledgeBaseSharePointRequest`: `kb_sharepoint.py`; also used by all KB update routers (`kb_atlassian.py`, `kb_azure_devops.py`, `kb_xwiki.py`, `kb_google.py`).
- `getDataSourceStatusInfo`: `DataSourceStatus.tsx:30`, `useDataSourceStatusAnnouncer.ts:108` (accessibility announcements).
- `canFullReindex` (UI): `dataSourceUtils.ts` (list actions) and a duplicate local copy in `DataSourceEditPage.tsx:54-67` (the local copy lacks `isAzureDevOpsWorkItemIndex`/`isGitFaqIndex` branches present in the utils version).

### Architecture and Layers Affected

- Backend: API router (`rest_api/routers/index/kb_sharepoint.py`) -> model/persistence (`rest_api/models/index.py` `IndexInfo`) -> processor (`datasource/base_datasource_processor.py`, `datasource/sharepoint/sharepoint_datasource_processor.py`) -> loader (`datasource/loader/sharepoint_loader.py`) -> job infra (`datasource_concurrency_manager.py`, `triggers/bindings/cron.py` watchdog, `triggers/actors/datasource.py`, `triggers/job_lock.py`) -> settings (`service/settings/settings.py`).
- Frontend: edit page and form hooks (`pages/dataSources/...`), store (`store/dataSources.ts`), status/action utilities (`utils/dataSourceStatus.ts`, `utils/dataSourceUtils.ts`).

### Integration Points

- Microsoft Graph and login.microsoftonline.com via `requests` (`sharepoint_loader.py`); Elasticsearch index per datasource (`_cleanup_data` deletes the whole index, `base_datasource_processor.py:462-471`); PostgreSQL `IndexInfo`; Settings service for integration credentials.

### Patterns and Conventions

- Processor subclass pattern: `_init_loader`, `_init_index`, `_index_name`, `_process_chunk` (SharePoint at `sharepoint_datasource_processor.py`).
- Endpoint pattern: update router merges request over stored values (`_create_sharepoint_processor_for_reindex`).
- Typed exceptions in `datasource/exceptions.py`.
- UI gating pattern: pure predicate functions in `dataSourceUtils.ts` with tests in `utils/__tests__/dataSourceUtils.test.ts`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- Backend `.ai-run/guides/` exists (`project.md`, `architecture/`, `api/`, `data/`, `development/`, `integration/`, `testing/`). Relevant by name: `architecture/service-layer-patterns.md`, `data/database-patterns.md`, `development/error-handling.md`, `testing/testing-patterns.md`, `testing/testing-service-patterns.md`. No guide for SharePoint or datasource job lifecycle was found (no `sharepoint` mention in `codemie/docs` or guides; `is_fetching` appears only in `data/database-optimization.md`). Guides were not read in full; AGENTS.md routes by task type.
- Frontend `.ai-run/guides/` exists (`architecture/`, `components/`, `development/`); not read in full.

### Architectural Decisions
- Inline docstring on `get_stale_in_progress` (`index.py:1074-1081`) records why fetching rows are excluded.
- Comment in `datasources-config.yaml:189` documents retry/timeout interplay with the 300s stale threshold.
- Prior task analyses touching `is_fetching`/stale recovery exist under `codemie/docs/superpowers/tasks/` (e.g. `2026-09-18-EPMCDME-13495`, `2026-10-20-epmcdme-10937`); not read.

### Derived Conventions
- Reindex is explicit opt-in on update endpoints; status flags are driven only through `IndexInfo` methods; UI predicates are centralised in `dataSourceUtils.ts`.

---

## 4. Testing Landscape

### Existing Coverage
- Backend: `tests/codemie/datasource/sharepoint/test_sharepoint_datasource_processor.py` (init, `process` success/failure :278-340, full reindex :340, OAuth token clearing, validation helpers), `test_sharepoint_loader.py` (two copies: `tests/codemie/datasource/loader/` and `.../sharepoint/`), `tests/codemie/datasource/test_base_datasource_processor.py`, `tests/codemie/rest_api/models/test_index_info.py:190-212` (`start_fetching`), `tests/codemie/triggers/actors/test_actor_datasource.py`, `tests/codemie/triggers/bindings/test_cron.py` (watchdog), `tests/codemie/rest_api/routers/test_index.py` (SharePoint JWT helper tests only at :828-867), `test_index_idempotency.py`, `test_contract_baseline.py` + `router_guards/baselines/openapi.json` (OpenAPI baseline).
- Frontend: `utils/__tests__/dataSourceStatus.test.ts`, `utils/__tests__/dataSourceUtils.test.ts`, `components/__tests__/DataSourceDetails.test.tsx`, `DataSourceActions.accessibility.test.tsx`, `IndexTypeSharePoint.test.tsx`, `useEditPopupForm.clone.test.ts`.

### Testing Framework and Patterns
- Backend pytest (`pytest.ini`), `mocker`/`unittest.mock` fixtures, `index_info` fixture. Frontend vitest + testing-library.

### Coverage Gaps
- No test found for the SharePoint `PUT` router (`update_knowledge_base_sharepoint`) beyond `_parse_jwt_exp`.
- No test found for a datasource edited while `is_fetching=True`, or for two overlapping jobs on one `IndexInfo`.
- No test found for `get_stale_in_progress` behaviour with `is_fetching=True` rows (not exhaustively searched).
- UI: no test found for the edit page's `canFullReindex` local copy.

---

## 5. Configuration and Environment

### Environment Variables
- `DATASOURCE_CONCURRENCY_LIMIT_ENABLED` (default False), `MAX_CONCURRENT_DATASOURCE_INDEXING` (5), `DATASOURCE_QUEUE_TIMEOUT` (3600s) in `codemie:src/codemie/configs/config.py:223-225`.

### Configuration Files
- `codemie:config/datasources/datasources-config.yaml`: `sharepoint_loader` (`loader_timeout: 300`, `max_retries: 3`, batch size 20, Graph base url/version, :162-170); storage section `stale_indexing_threshold_seconds: 300`, `stale_indexing_resume_batch_size: 5`, `indexing_heartbeat_interval: 10`, `indexing_max_retries: 2` (:187-197). Model: `datasource/datasources_config.py:120-130`.

### Feature Flags and Deployment Concerns
- No SharePoint-specific feature flag found in backend. UI has a SharePoint entry in `constants/featureFlags.ts` (not read).
- Watchdog runs in the cron/trigger engine (`triggers/bindings/cron.py`); multi-pod coordination via DB claim (`try_claim_for_resume`, `index.py:1095`) and PG advisory locks.

---

## 6. Risk Indicators

- No cancel/handle mechanism for background indexing jobs exists in the codebase; any "invalidate the previous job" behaviour is new design touching shared `BaseDatasourceProcessor` (all datasource types).
- `is_fetching=True` rows are excluded from the only recovery path (`get_stale_in_progress`); no timeout on the Fetching state exists anywhere (see Purpose C).
- All progress writes address the row by id with no run identifier: an old job finishing or failing after a new job starts writes into the same row (`update_progress`, `set_error`, `complete_progress`). Speculative: this is a hazard for any approach that starts a second job while the first is alive.
- Reindex entry points are blocked in UI while `!completed && !error` for SharePoint (`DataSourceEditPage.tsx:55`, `dataSourceUtils.ts:74,108-123`); `canFullReindex` is duplicated (edit page vs utils) with diverging branches.
- Edit-only `PUT` (`full_reindex=False`) intentionally starts no job and keeps `error` (`reset_error=False`) - existing behaviour that the task's "edit ... then new fetch starts" statement interacts with (Task Statements section).
- Update endpoint performs no connection validation, unlike create.
- Generic error text "Cannot retrieve data from SharePoint" hides the cause (token/URL/permission), relevant to "actionable error message".
- `fetch_remote_stats` swallows count failures (`sharepoint_loader.py:1561-1575`), so some failures do not surface as errors.
- Credentials and cached token are captured at job start; integration (setting) edits do not reach a running job.
- Root cause of the reported "indefinite Fetching" is not established by code reading (see Task Statements); reproduction was not attempted. Speculative: the scenario may involve a lost/hung worker rather than a handled exception.
- Existing mechanisms for the same purposes that task statements leave in place: watchdog exclusion of `is_fetching`, edit-only `PUT` semantics, UI reindex gating (see Existing Implementations).
- Cross-repo change surface: backend router/processor/model plus UI utils/edit page; existing backend OpenAPI baseline test (`test_contract_baseline.py`) would flag any request/response schema change.
- Prior analyses in `codemie/docs/superpowers/tasks/` mention `is_fetching`/stale recovery and were not reviewed.

---

## 7. Summary for Complexity Assessment

Two repositories are affected: codemie (Python/FastAPI backend) and codemie-ui (React/TypeScript). On the backend the touch points are the SharePoint update router (`kb_sharepoint.py`), the shared `BaseDatasourceProcessor.schedule/process` lifecycle, the `IndexInfo` state methods and `get_stale_in_progress` query, the SharePoint loader/exception messages, and possibly the concurrency manager. On the frontend they are the edit page, `dataSourceUtils.ts` reindex predicates and `dataSourceStatus.ts`. Roughly 6-10 source files are in the existing change surface; most backend ones are shared by all datasource types, so non-regression scope is wide.

Technically, the codebase has no job-cancellation or run-identity concept and no timeout on the Fetching state; the one recovery path explicitly excludes it. Failures inside `process()` already move the datasource to Error, so the reported "stuck" condition is not explained by the exception path alone. In the UI, reindex actions are hidden while a SharePoint datasource is Fetching, and the edit-only save starts no job. The cause of the report is not reproduced here.

Test posture: processor, loader, `IndexInfo.start_fetching`, watchdog and UI predicates have tests; the SharePoint update router, edit-while-fetching, overlapping jobs and Fetching-row recovery have none found. Main risks are shared-code blast radius, concurrent writers on one row, and the unverified root cause.

---

## 8. External References

None named by the task. The ticket id EPMCDME-13219 was not resolvable from the filesystem (no tracker access); a search for "13219" in `docs/`, `codemie/docs`, `codemie-ui/docs` and both CHANGELOGs found no other document.
