# Technical Research

**Task**: scheduler cron manual-run SchedulerRun
**Generated**: 2026-10-05
**Research path**: codegraph (back-end `codemie`, front-end `codemie-ui` indexed; `codemie-sdk` NOT indexed, covered via Glob/Read only)

---

## 1. Original Context

Implement Jira story EPMCDME-15438 "Add an on-demand 'Run now' trigger for existing schedulers".

TICKET (summary): Add POST /v1/schedulers/<scheduler-id>/run so authorized users can execute a configured scheduler immediately. Manual execution must use the same execution pipeline, visibility, logging and run-history model as a cron execution, recording trigger='manual' (SchedulerRun already supports a `manual` trigger value; no endpoint exists in schedulers.py and the UI has no "Run now"). ACs: (1) visible "Run now" action on Schedulers page for an authorized user on an enabled scheduler; (2) UI calls the dedicated endpoint, not by editing the cron expression; (3) endpoint verifies scheduler exists, is enabled, accessible in user/project scope; (4) unauthorized request rejected without revealing scheduler details; (5) duplicate concurrent execution prevented, clear conflict response when already running; (6) same execution pipeline as scheduled run; (7) SchedulerRun trigger='manual'; (8) appears in Run History/Run Details with status, timestamps, duration, logs, result link; (9) cron schedule/next run preserved; (10) [ticket suggests APScheduler modify_job(next_run_time=now()) — OVERRIDDEN, see decisions]; (11) UI feedback for success, failure, disabled, permission, already-running; (12) automated tests for authorization, enabled/disabled, concurrency, manual-trigger persistence, run-history visibility, preserved recurring schedule.

REPOS (local dev env /home/aliaksei_chumakou/codemie-dev)
- Back-end `codemie/` (FastAPI, SQLModel, APScheduler). Front-end `codemie-ui/` (React/TS). E2E/API tests `codemie-sdk/`.

CURRENT STATE (verified by PO/user)
- Only ONE pod runs the scheduler: `NodeController` (codemie/src/codemie/triggers/node_controller.py) elects a leader via a Postgres advisory lock; only the leader runs `Cron` (codemie/src/codemie/triggers/bindings/cron.py). The leader polls settings every 10s in `Cron.__watch_settings`. An API request usually lands on a non-leader pod, which is why `modify_job(next_run_time=now())` is NOT usable.
- `_tracked_run` (async; assistant/workflow) and `_tracked_run_sync` (datasource, thread pool) in cron.py create the `SchedulerRun` row and hardcode trigger="scheduled".
- `SchedulerRun` model: codemie/src/codemie/rest_api/models/scheduler_run.py. `status` is a plain string column. Statuses running/completed/failed/cancelled. `input_data` is JSONB, exposed as `SchedulerRunDetail.input`.
- Router: codemie/src/codemie/rest_api/routers/schedulers.py. Repo: codemie/src/codemie/repository/scheduler_run_repository.py. Service: codemie/src/codemie/service/scheduler_run_service.py. Scheduler settings service: codemie/src/codemie/service/settings/scheduler_settings_service.py. Schedulers are `Settings` rows with credential_type='SCHEDULER' and keys like is_enabled, resource_type, resource_id, schedule, prompt.
- Visibility rule: `SchedulerSettingsService._build_list_filters`. Admin/maintainer (`user.is_admin_or_maintainer`) sees all; everyone else sees schedulers whose project_name is in user.project_names.
- Datasource jobs guarded by cross-pod advisory lock (codemie/src/codemie/triggers/job_lock.py). "Datasource in progress" = IndexInfo with completed==False and error==False (same test as IndexInfo.get_stale_in_progress).
- UI: Schedulers page row menu is `renderActions` in codemie-ui/src/pages/schedulers/SchedulersPage.tsx (uses NavigationMore). Stores: codemie-ui/src/store/schedulers.ts and schedulerRuns.ts. Run details: SchedulerRunDetailsPage.tsx.

DECISIONS (agreed with PO; override ticket where they differ)
1. Endpoint POST /v1/schedulers/{scheduler_id}/run in schedulers.py: scheduler must exist, be a SCHEDULER setting visible to caller (same rule as _build_list_filters); not found OR not visible -> identical 404. Disabled -> 409 (or 400) clear message per ACs. Duplicate guard -> 409 if scheduler has any status='running' run (cron or manual); for datasource schedulers also 409 if target datasource IndexInfo is in progress (reindex from anywhere). Check+insert under a per-scheduler Postgres transaction-level advisory lock. No DB migration. On success create SchedulerRun status='running', trigger='manual', started_at=now(UTC), input_data including {"triggeredBy": {"id": user.id, "name": user name}} plus usual input fields (task/assistantId/workflowId/resourceId as cron path writes them). Return the run (at least id). 202 or 201 per router conventions.
2. No new `queued` status; do not change the cron schedule. Leader picks up manual runs in its existing 10s watcher (__watch_settings or sibling job on same interval): select status='running' AND trigger='manual' with no input_data.claimedAt; claim each with ONE atomic UPDATE setting input_data.claimedAt (WHERE marker still absent) so only one claimer wins; on claim reset started_at to claim time. Execute through the SAME pipeline as the cron job for that resource type (assistant / workflow / each datasource reindex type), reusing kwargs the __schedule_*_job methods build. Refactor _tracked_run/_tracked_run_sync minimally to accept an existing run id (update that row rather than create). Cron path must keep current behaviour. Run under scheduler OWNER's identity (same resolve_trigger_user(user_id) path as cron), not clicker's. APScheduler job and next cron fire time untouched. Coalesce policy: if a manual run is running when cron time arrives, the cron run proceeds as usual (no extra changes).
3. Stale runs (configurable in codemie/src/codemie/configs/config.py, existing naming): on becoming leader (Cron.start_async) mark failed every running row that is trigger='scheduled' or claimed (claimedAt present), error_data={"type":"Stale","message":"Interrupted by trigger engine restart"}; leave unclaimed manual runs. Periodic check in watcher: unclaimed manual run older than queued timeout (default ~15 min) -> failed ("not picked up by trigger engine"); any running run older than running timeout (default ~6h) -> failed ("exceeded max run duration"). Stale = failed, never cancelled.
4. Permissions: whoever can SEE the scheduler can Run now. Do NOT add auth to existing PATCH /schedulers/{id}.
5. UI: "Run now" item ONLY in Schedulers page row actions menu with confirmation dialog; hide/disable for disabled schedulers; on success navigate to new run's Run Details page; toasts for disabled, permission/404, already-running (409), generic failure; show "Triggered by" on run details page when input.triggeredBy present; follow store/schedulers.ts API patterns.
6. Out of scope: _tracked_run_sync bug (datasource run skipped due to held job lock still recorded completed), PATCH auth, new `queued` status, triggered_by DB column, any Alembic migration.

TESTS REQUIRED: back-end pytest (extend tests/codemie/rest_api/routers/test_schedulers.py, add tests for cron pickup/stale logic): authz (visible/not visible/admin -> 404 vs success), enabled vs disabled, 409 when running and when datasource in progress, advisory-lock path, run persisted trigger='manual' + triggeredBy, claim atomic (second claim no-op), executed run updates same row, cron job next_run_time/trigger unchanged after manual run, cron skipped while manual run running [NOTE: decision 2 says cron proceeds as usual — flag this contradiction in the analysis], both stale sweeps. UI unit tests (extend src/pages/schedulers/__tests__/): menu item, confirmation, navigation, error toasts. codemie-sdk: API e2e tests following existing patterns (client method if SDK wraps schedulers; trigger and poll until finished; assert trigger=='manual' and in run history; 409 duplicate; rejection for disabled scheduler; 404 for inaccessible scheduler).

DELIVERY: feature branch per repo (already created: codemie/ EPMCDME-15438_run_now_trigger_for_schedulers, codemie-ui/ EPMCDME-15438_run_now_trigger_for_schedulers_ui, codemie-sdk/ EPMCDME-15438_run_now_trigger_for_schedulers_sdk); commit messages reference EPMCDME-15438; run each repo's lint+tests (skip test-harness for both); back-end tests: `poetry run pytest tests/ --ignore=tests/enterprise/`; don't push / open MRs without asking.

Please pay special attention in the analysis to: exact signatures and call chain of Cron.__schedule_*_job / _tracked_run / _tracked_run_sync / resolve_trigger_user; the watcher loop and start_async; how SchedulerRun rows are created/updated (repository API) and how JSONB input_data can be atomically updated; how existing advisory locks are taken (job_lock.py, node_controller.py) and whether a transaction-level advisory lock helper exists; how existing router endpoints inject the user and apply 404/409 conventions; config.py naming; existing tests/fixtures for cron and schedulers routers; UI store/menu/dialog/toast/test patterns; SDK scheduler client and e2e test patterns.

---

## 2. Codebase Findings

### Existing Implementations (back-end, all under `/home/aliaksei_chumakou/codemie-dev/codemie/src/codemie/`)

**triggers/bindings/cron.py** (class `Cron`, ~1070 lines; name-mangled private methods, tests reach them as `_Cron__x`)
- `async def _tracked_run(actor_fn, scheduler_id: str, **kwargs)` L79. Builds `input_data` ONLY from kwargs `task`, `assistant_id`->`assistantId`, else `workflow_id`->`workflowId` (None if empty). Creates `SchedulerRun(status="running", trigger="scheduled", started_at=now(UTC), input_data=...)` via `SchedulerRunRepository().create`. `scheduler_id` is a named param so it is NOT forwarded to the actor. Runs `retval = await actor_fn(**kwargs)`, then `repo.update(run.id, {status completed, finished_at, duration_ms, conversation_id?, resource_execution_id?, metrics?})`; on exception updates failed + `error_data={"message","type"}` and re-raises. Note: repo calls are sync DB calls inside an async function.
- `def _tracked_run_sync(actor_fn, scheduler_id: str, resource_id: str | None = None, **kwargs)` L158. `input_data = {"resourceId": resource_id}` (value passed by cron is `job_id`, i.e. the SCHEDULER setting id, not the datasource id). Same create/update shape; `metrics=_extract_datasource_metrics(kwargs.get("payload"))`. Executes `actor_fn(**kwargs)` synchronously.
- `__schedule_assistant_job(self, cron_trigger, job_id, resource_id, resource_name, user_id, prompt)` L742: `scheduler.add_job(_tracked_run, trigger=cron_trigger, id=job_id, replace_existing=True, executor="asyncio", kwargs={actor_fn: invoke_assistant, scheduler_id: job_id, assistant_id: resource_id, user_id, job_id, task: prompt or DEFAULT_TASK_PROMPT ("Do it"), trigger_source: "Scheduler"})`.
- `__schedule_workflow_job(self, cron_trigger, job_id, resource_id, user_id, prompt)` L765: same with `invoke_workflow`, kwargs `workflow_id, user_id, job_id, task` (no trigger_source).
- `__schedule_datasource_job(self, index_type, cron_trigger, job_id, resource_id, user_id, project_name, resource_name, jql)` L793: `user = resolve_trigger_user(user_id)` (returns None-check, logs "User not found"); `index_info = self.__get_index_info_cached(resource_id)` (CacheManager, ttl 300s); branches: svn (needs `SVNRepo.get_by_app_id`), code/summary/chunk_summary (`CodeReindexTask`, `GitRepo.identifier_from_fields`), else delegates to `__schedule_knowledge_base_job(...)` L863 (jira, confluence, git_faq, google, azure_devops_wiki, azure_devops_work_item, xwiki, knowledge_base_xray, knowledge_base_sharepoint). Each builds a `*ReindexTask(project_name, resource_id=job_id, resource_name, user=user, index_info, <type specific>)` and adds job `_tracked_run_sync` with kwargs `{actor_fn: reindex_x, scheduler_id: job_id, resource_id: job_id, payload}`. EXCEPTION: git_faq adds `reindex_git_faq` directly with `kwargs={"payload": payload}`, i.e. no `_tracked_run_sync`, so no SchedulerRun rows are ever written for git_faq schedulers (cron or otherwise).
- Dispatch chain: `__watch_settings` -> `__actualize_jobs(settings)` -> `__valid_setting(setting)` -> `__actualize_cron_job(cron_expression, resource_id, resource_type, job_id, is_enabled, user_id, project_name, resource_name, index_type, jql, prompt, timezone)` -> `__schedule_job_by_type(resource_type, index_type, cron_trigger, job_id, resource_id, user_id, resource_name, project_name, jql, prompt)` -> `__schedule_*_job`. APScheduler job id == Settings.id. `self.jobs: Dict[str, Job]`; `Job.instance` is the object returned by `add_job` (an APScheduler Job exposing `.func`/`.kwargs`), so the built kwargs are retrievable from `self.jobs[setting_id].instance` for any setting that validated (fact, not a design claim). Jobs exist only for enabled settings (`__remove_disabled_job`).
- `__valid_setting` returns False (skips) when `__updated_setting` says the setting is unchanged since the job was added (`setting.update_date > Job.modified_at`); resource validation is cached 300s; `is_enabled` absent = False.
- `start_async(self)` L242: guards `self.scheduler is not None`; builds `AsyncIOScheduler(executors={"default": APSThreadPoolExecutor(max_workers=config.CRON_SCHEDULER_MAX_WORKERS), "asyncio": AsyncIOExecutor()}, job_defaults={misfire_grace_time: None, coalesce: True, max_instances: 1})`, adds listener, `scheduler.start()`, then `add_job(self.__watch_settings, "interval", seconds=10, executor="asyncio")` and, if `config.STALE_INDEXING_WATCHDOG_ENABLED`, `add_job(self.__watch_stale_indexing, "interval", seconds=60)` (default thread executor).
- `async def __watch_settings(self)` L345: `cache.clean_expired()`; `await asyncio.to_thread(self.__get_settings)` (`Settings.get_all_by_fields({CREDENTIAL_TYPE: SCHEDULER})`); `remove_jobs_for_deleted_settings`; `__actualize_jobs` (sync, on event loop).
- `__watch_stale_indexing` L353 is the in-repo precedent for leader-side periodic sweeps with atomic DB claim (`IndexInfo.try_claim_for_resume`, conditional `sa_update ... rowcount == 1`).
- `shutdown()` removes jobs, shuts watchdog executor and scheduler, sets `self.scheduler = None` (so `start_async` is re-entrant after a leadership loss).

**triggers/node_controller.py**: `TRIGGER_ENGINE_LOCK_ID = 1_357_924_680`; `NodeController.start()` loops `async with async_leader_lock_context(TRIGGER_ENGINE_LOCK_ID)`; if acquired -> `_lead` -> `await cron_instance.start_async()` then `_hold_while_running` (10s poll, `lock.is_alive` probe), `finally: cron_instance.shutdown()`. `start_async` is therefore called on every (re)acquisition of leadership.

**triggers/bindings/utils.py**: `resolve_trigger_user(user_id: str) -> User` L23: DB lookup `user_repository.get_active_by_id` -> `User(id, username, name or "", email)`; on any exception or missing row falls back to `User(id=user_id)` stub (never returns None, so the "User not found" branch in `__schedule_datasource_job` is dead).

**triggers/actors**: `invoke_assistant(assistant_id, user_id, job_id, task="Do it", url=BASE_API_URL, trigger_source="Webhook")` async; creates conversation then POSTs `/v1/assistants/{id}/model` with `sign_internal_request(user_id)`; returns `{"conversation_id"}`; swallows `httpx.RequestError`/`HTTPStatusError` (returns None, so such runs are recorded `completed`). `invoke_workflow(workflow_id, user_id, job_id, task="Do it", url=BASE_API_URL)` async; POSTs `/v1/workflows/{id}/executions`; returns `{resource_execution_id, metrics}` or None; swallows `httpx` errors. Datasource actors `reindex_*` in `triggers/actors/datasource.py` are decorated with `with_datasource_job_lock`.

**repository/scheduler_run_repository.py** (`SchedulerRunRepository`, no base class; engine via `PostgresClient.get_engine()`): `create(run)`; `update(run_id, fields: dict)` = `session.get` + `setattr` per key + commit (silent no-op if row missing; whole-attribute replace, so for JSONB it overwrites the full `input_data`); `get_by_id`; `list_runs(...)` and `get_stats(...)` and `delete_run(run_id)` use raw `text()` SQL via `engine.connect()` + `conn.commit()` (precedent for atomic conditional SQL: `DELETE ... WHERE id=:id AND status != 'running'` and `rowcount` check). No partial/unique index on running rows; indexed columns: `scheduler_id`, `status`, `started_at`. Table `codemie.scheduler_runs`, no JSONB helper (`jsonb_set`) exists anywhere in the reviewed code; `input_data` is plain `Column(JSONB)` (no MutableDict), so ORM in-place mutation is not tracked.

**rest_api/models/scheduler_run.py**: `SchedulerRunStatus(StrEnum)` RUNNING/COMPLETED/FAILED/CANCELLED; `SchedulerRun` table fields: `id, scheduler_id, status, trigger (default "scheduled"), started_at, finished_at, duration_ms, execution_id, conversation_id, resource_execution_id, input_data, result_data, error_data, logs, metrics` (JSONB). `SchedulerRunDetail.input = run.input_data` passthrough; `PatchSchedulerRequest(isEnabled: bool)`; `SchedulerRunListItem`/`Detail` carry `trigger`.

**service/scheduler_run_service.py** (`SchedulerRunService`, ctor makes `SchedulerRunRepository`): `get_run` (404 via `raise_not_found`), `delete_run` (404/409 via `raise_not_found`/`raise_conflict`), `get_run_detail` (joins `Settings.get_by_id(run.scheduler_id)`), `_build_logs` appends `error_data` as an ERROR LogEntry. No create/run method exists.

**service/settings/scheduler_settings_service.py**: `_get_cred_value(setting, key)` (static); `_build_list_filters(project_id, resource_type, resource_id, search, status, last_run_status, owner_type=None, user=None)` L467: raw-SQL conditions on `codemie.settings s`, `s.credential_type='SCHEDULER'`; for `user` not admin/maintainer: `1=0` if no `project_names`, else `s.project_name = ANY(:project_names)`. `_fetch_all_scheduler_settings(user)` applies the same rule via ORM (`Settings.project_name.in_(project_names)`). `patch_is_enabled(scheduler_id, is_enabled)` L704 does `Settings.get_by_id` + `raise_not_found(id, "Scheduler")` and has no user parameter. There is no "get one scheduler visible to user" method. Datasource-created schedulers carry alias prefix `Schedule_`.

**rest_api/routers/schedulers.py** (prefix `/v1`, `dependencies=[Depends(authenticate)]`): `GET /schedulers/filter-options`, `GET /schedulers` (`user=Depends(authenticate)`), `PATCH /schedulers/{scheduler_id}` (no user), `GET /scheduler-runs/stats|list|{id}/logs|{id}`, `DELETE /scheduler-runs/{id}` (204). The scheduler-runs GET endpoints take no `user`, so run list/detail are not scope-filtered today. No POST exists.

**models**: `Settings` (SQLModel, `BaseModelWithSQLSupport`; `get_by_id`, `get_all_by_fields`, `get_engine`, `update`, `user_id`, `project_name`, `alias`, `credential_values`, `setting_type`); `IndexInfo` (`get_by_id`, `get_stale_in_progress`, `try_claim_for_resume`, fields `completed`, `error`, `is_fetching`, `update_date`); `User` (`rest_api/security/user.py`: `id, username, name, email, project_names, is_admin_or_maintainer`, `full_name` = name or username or id).

### Architecture and Layers Affected
Router (`rest_api/routers/schedulers.py`) -> Service (`service/scheduler_run_service.py`, `service/settings/scheduler_settings_service.py`) -> Repository (`repository/scheduler_run_repository.py`) -> SQLModel/Postgres; Trigger engine (`triggers/node_controller.py`, `triggers/bindings/cron.py`, `triggers/actors/*`, `triggers/job_lock.py`); Config (`configs/config.py`); Front-end: pages (`pages/schedulers/*`), Valtio stores (`store/schedulers.ts`, `store/schedulerRuns.ts`), shared components (`NavigationMore`, `ConfirmationModal`); SDK test-harness.

### Integration Points
- API process (any pod) -> Postgres `scheduler_runs`/`settings` -> leader pod `Cron` watcher (only cross-pod channel today is the DB).
- Actors call back into the API over HTTP (`BASE_API_URL`, signed internal request as the scheduler owner `user_id`).
- Advisory locks: leader lock (`1_357_924_680`), datasource job lock (two-int key from `datasource_lock_key(datasource_id)`, taken inside the actor on a dedicated engine `_get_lock_engine()` sized `CRON_SCHEDULER_MAX_WORKERS`).
- UI -> `api` wrapper (`@/utils/api`).

### Patterns and Conventions
- Router user injection: `user=Depends(authenticate)` as a parameter (e.g. `list_schedulers`, `get_scheduler_filter_options`); `User` type from `codemie.rest_api.security.user`.
- Errors: `ExtendedHTTPException(code, message, details, help)` (`core/exceptions.py`); helpers in `rest_api/routers/utils.py`: `raise_not_found(resource_id, resource_type)` -> 404 message `"{type} not found"`, details include the ID; `raise_conflict(message)` -> 409; `raise_forbidden`/`raise_access_denied` -> 403/401. Note `raise_not_found` details embed the resource ID, which matters for AC4 identical-404 requirement only in that both branches must call the same helper with the same arguments.
- Router tests build a bare `FastAPI()` with `include_router`, override `authenticate`, and register an `ExtendedHTTPException` handler returning `{"error": exc.message}` (see `_make_delete_client`).
- Postgres: `PostgresClient.get_engine()`, `get_session()` (sync ctx manager, `clients/postgres.py`), `get_async_session()`.
- Advisory locks: ONLY session-level (`LeaderLockContext`: `pg_try_advisory_lock`/`pg_advisory_unlock`, one-int `lock_id` or two-int `lock_key`, optional dedicated `engine`; `async_leader_lock`, `async_leader_lock_context`). Registered one-int ids: 987654321..987654328, 1_357_924_680 (comments in each module list the registry). No `pg_advisory_xact_lock` helper or usage found; a transaction-level lock would be new code (use of existing helper would be session-level try-lock).
- Config: `Config(BaseSettings)` in `configs/config.py` (class at L45); scheduler fields at L363-366: `TRIGGER_ENGINE_ENABLED: bool = False`, `STALE_INDEXING_WATCHDOG_ENABLED: bool = False`, `SCHEDULER_PROMPT_SIZE_LIMIT: int = 4000`, `CRON_SCHEDULER_MAX_WORKERS: int = 20`. Style: UPPER_SNAKE, typed default, optional trailing comment with units (e.g. `DATASOURCE_QUEUE_TIMEOUT: int = 3600  # seconds`), `Field(default=N, ge=1)` for validated ints (e.g. `CLI_ANALYTICS_*`). Datasource stale thresholds live separately in `config/datasources/datasources-config.yaml` (`STORAGE_CONFIG.stale_indexing_threshold_seconds`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
Back-end `.ai-run/guides/` exists (44 files; relevant: `api/rest-api-patterns.md`, `api/endpoint-conventions.md`, `architecture/layered-architecture.md`, `architecture/service-layer-patterns.md`, `data/repository-patterns.md`, `data/database-patterns.md`, `development/error-handling.md`, `development/configuration-patterns.md`, `testing/testing-patterns.md`, `testing/testing-api-patterns.md`, `quality-gates.md`, `standards/git-workflow.md`). They were NOT opened in this research (only their existence and `AGENTS.md` routing were read); the spec stage should read `endpoint-conventions.md` for the 201/202 and 409 conventions. `AGENTS.md` rule: tests only on explicit request (the ticket requests them); git ops only on explicit request.
Front-end `AGENTS.md` routes to `.ai-run/guides/patterns/modal-patterns.md`, `patterns/state-management.md`, `development/api-integration.md`, `testing/testing-patterns.md` (not opened). Rule: run `npm ci` before trusting any gate; run gates individually; prettier/eslint run automatically via hook.
SDK `AGENTS.md` and `test-harness/AGENTS.md`: rule "SDK first - API call needed in a test: implement in SDK before writing test; never use `requests` directly in tests"; use `CredentialsManager`, markers, factory fixtures; `ruff` for lint (`make ruff`).

### Architectural Decisions
Inline comments in `cron.py`/`job_lock.py`/`node_controller.py` record: leader election by session advisory lock, per-datasource lock to survive double-leader windows (failover), `misfire_grace_time=None` + `coalesce=True` + `max_instances=1` rationale, EPMCDME-14128 (absent `is_enabled` = disabled).

### Derived Conventions
Atomic claim = conditional UPDATE + `rowcount` (IndexInfo.try_claim_for_resume, delete_run). Periodic leader sweeps are APScheduler interval jobs added in `start_async`.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/rest_api/routers/test_schedulers.py` (EPMCDME-10682): repository tests with patched `codemie.repository.scheduler_run_repository.Session` (MagicMock `__enter__/__exit__`, `session.get`), `list_runs` SQL-capture via `patch.object(repo, "_get_engine")`, service tests with `patch("codemie.service.scheduler_run_service.SchedulerRunRepository")`, router-function direct-call tests (`list_scheduler_runs(...)` called with explicit kwargs), `patch_is_enabled` tests patching `codemie.service.settings.scheduler_settings_service.Settings` and `flag_modified`, `filter-options` via `TestClient` with `dependency_overrides[auth_module.authenticate] = lambda: None`, DELETE endpoint tests via `_make_delete_client()` (200/204/404/409 propagation), `_make_run(...)` and `_make_scheduler_setting(...)` helpers. No real-DB tests.
- `tests/codemie/triggers/bindings/test_cron.py`: fixtures `cron_instance` (`Cron()`) and `setup`; mocks `codemie.triggers.bindings.cron.CronTrigger`/`AsyncIOScheduler`/`validate_assistant`; private methods reached as `cron_instance._Cron__valid_setting`, `_Cron__updated_setting`, `_Cron__get_settings`. `test__watch_settings` calls the (async) `__watch_settings` without awaiting it, so it does not exercise the body. `test_start_async*` (L156, L865-908) cover scheduler config (misfire grace), job-event logging. Also `test_cron_prompt_extension.py`. No tests for `_tracked_run`/`_tracked_run_sync` were surfaced by codegraph in the reviewed output.
- `tests/codemie/triggers/test_node_controller.py`, `test_job_lock.py` (lock key int32 bounds), `tests/codemie/utils/` leader-lock tests (`tests/codemie/service/conversation_analysis/test_leader_lock.py`), `tests/codemie/service/settings/test_scheduler_settings_service*.py`, `tests/codemie/triggers/actors/*`.
- UI: `src/pages/schedulers/__tests__/SchedulersPage.integration.test.tsx` (uses `renderPage('/schedulers')`, `mockAPI(method, url, body)` from `@/test-utils/integration`, resets `schedulersStore` in `beforeEach/afterEach`; mocks return `items: []`, so no row-action/menu test exists), `SchedulerRunDetailsPage.integration.test.tsx`, `SchedulerRunHistoryPage.integration.test.tsx`, `SchedulerFilters.test.tsx`, `NewSchedulerPage.integration.test.tsx`, `renderSchedulerSchedule.test.ts`.
- SDK: `/home/aliaksei_chumakou/codemie-dev/codemie-sdk/test-harness/codemie_test_harness/tests/scheduler/test_scheduler_service.py` (markers `@pytest.mark.scheduler`, `@pytest.mark.api`, `skipif EnvironmentResolver.is_sandbox()`; classes `TestSchedulerValidIntegrations`, `TestSchedulerInvalidIntegrations`, `TestDataSourceNativeScheduler`; fixtures `scheduler_integration(alias, resource_type, resource_id, prompt, schedule, is_enabled)`, `assistant`, `workflow_with_virtual_assistant`, `jira_datasource`/`confluence_datasource`/`code_datasource`, `datasource_utils`, `conversation_utils`, `workflow_utils`; helpers `wait_for_entity(fn, entity_name, timeout)`, `get_random_name`; hamcrest `assert_that`; HTTP errors asserted as `requests.HTTPError` with `exc_info.value.response.status_code` and `.response.json()["error"]["message"]`). Also `tests/scheduler/test_scheduler_timezone.py` and UI tests `tests/ui/integrations/test_scheduler_*.py`.

### Testing Framework and Patterns
Back-end: pytest + `unittest.mock`, FastAPI `TestClient`. UI: Vitest + React Testing Library, two projects `unit` and `integration`. SDK harness: pytest with hamcrest, poetry, ruff.

### Coverage Gaps
- No tests for `_tracked_run`/`_tracked_run_sync`, `Cron.__schedule_*_job`, or the watcher body.
- No tests for run-history or scheduler endpoints that carry visibility/scoping (the scheduler-runs endpoints have no scoping).
- No UI test touches the row-actions menu.
- The Python SDK has NO scheduler client (see Section 5/8); existing harness tests create schedulers through the integrations client.

---

## 5. Configuration and Environment

### Environment Variables
`TRIGGER_ENGINE_ENABLED`, `STALE_INDEXING_WATCHDOG_ENABLED`, `SCHEDULER_PROMPT_SIZE_LIMIT`, `CRON_SCHEDULER_MAX_WORKERS`, `TIMEZONE` (default cron tz), `PG_POOL_SIZE`, `ENABLE_USER_MANAGEMENT`; `BASE_API_URL` in `triggers/config.py` (actor callback). Where `TRIGGER_ENGINE_ENABLED` gates `NodeController` startup was not verified (`rest_api/main.py` changed on disk after indexing and was not read).

### Configuration Files
`src/codemie/configs/config.py` (see Section 2 for naming), `config/datasources/datasources-config.yaml` (`storage.stale_indexing_*`), DB schema `codemie` (`codemie.scheduler_runs`, `codemie.settings`), Alembic dir `src/external/alembic` (out of scope per decision 6).

### Feature Flags and Deployment Concerns
Single leader pod runs the engine; non-leaders only serve the API. `max_instances=1` and `coalesce=True` are APScheduler defaults for all jobs on this scheduler. Dedicated lock engine pool sized to `CRON_SCHEDULER_MAX_WORKERS`.

---

## 6. Risk Indicators

Facts:
- CONTRADICTION in the task: required test "cron skipped while manual run running" vs decision 2 "cron proceeds as usual". Current code has no skip logic: cron `_tracked_run` never checks existing running rows. Resolve with PO before writing tests (decision 2 implies the test should assert cron still runs).
- git_faq datasource schedulers add `reindex_git_faq` without `_tracked_run_sync` (cron.py ~L916): no SchedulerRun is written today, so "same pipeline + run history" cannot hold for them without changing that branch.
- `_tracked_run_sync` writes `input_data.resourceId = job_id` (scheduler id), not the datasource id; decision 1 says "resourceId as cron path writes them".
- Actors swallow `httpx` errors and return None: assistant/workflow runs finish `completed` even when the callback fails; datasource run skipped by a held lock is also `completed` (decision 6 out of scope).
- `SchedulerRunRepository.update` replaces whole attributes; a claim needs SQL (`text()` with JSONB operators or `sa_update`), no existing `jsonb_set` precedent. `input_data` has no MutableDict.
- No transaction-level advisory lock helper; only session-level `LeaderLockContext`. No unique/partial index to enforce one running run per scheduler.
- `scheduler_runs` GET endpoints (list, detail, logs, stats) are not scope-filtered, so run details expose scheduler/resource/project name for any authenticated user who knows a run id; relevant to AC4/AC8 though PATCH/other auth is out of scope per decision 4/6.
- Watcher placement: `__watch_settings` is a coroutine on the asyncio executor that does sync work on the event loop (`__actualize_jobs`), and unchanged settings are skipped by `__updated_setting`; job id = setting id with `replace_existing=True`.
- `resolve_trigger_user` never returns None (stub fallback), so a deleted owner silently runs as a stub user.
- `start_async` is re-entrant per leadership term (shutdown nulls `self.scheduler`); a failover to a new leader runs it again.
- Existing router tests override `authenticate` with `lambda: None`; a user-dependent endpoint needs a real/mock `User` override.
- UI `api` wrapper already toasts server errors via `handleError` unless `skipErrorHandling` is set (api.ts L388-394), and rejects with a `Response` carrying `.status` and `.parsedError`; custom error toasts risk duplicating the default one.
- SDK gap: `codemie-sdk` is not indexed; Python SDK `services/` has no scheduler service; harness e2e tests live in `test-harness/` which the delivery instructions say to skip for lint/test runs (ambiguity: tests must be written there, only the run is skipped).
- Back-end and UI guides not opened (conventions for 201 vs 202 unconfirmed).

Speculative (design, not discovered fact):
- Speculative: the pickup path may need to read `self.jobs[setting_id].instance.kwargs` or rebuild payloads, because kwargs are only built inside `__schedule_*_job`; rebuilding for ~12 datasource types duplicates a long chain.
- Speculative: manual datasource runs execute on the default thread executor; a one-off job needs a unique id to avoid `replace_existing` clobbering the cron job with id = setting id.
- Speculative: a Python SDK scheduler service (+ models) may be required by the "SDK first" harness rule.
- Speculative: the manual run could be picked up up to ~10s late and dispatch stale cached IndexInfo (CacheManager ttl 300s).

---

## 7. Summary for Complexity Assessment

The change spans three repositories and five layers: back-end router/service/repository (new POST endpoint, a visible-scheduler lookup, a run-creation and duplicate-guard path), the trigger engine (`cron.py` watcher pickup, a minimal `_tracked_run`/`_tracked_run_sync` change to reuse an existing run row, leader-start and periodic stale sweeps), config (new timeout settings in `config.py`), UI (SchedulersPage row action, ConfirmationModal, schedulers store method, run-details "Triggered by"), and SDK harness e2e tests. Primary files: `routers/schedulers.py`, `service/scheduler_run_service.py` and/or `scheduler_settings_service.py`, `repository/scheduler_run_repository.py`, `triggers/bindings/cron.py`, `configs/config.py`, `SchedulersPage.tsx`, `store/schedulers.ts`, `SchedulerRunDetailsPage.tsx`, plus tests in all three repos. Existing patterns (conditional-UPDATE claim, leader-side interval jobs, `raise_not_found`/`raise_conflict`, store `api.post` + toaster) cover most mechanics.

Novelty is concentrated in three places with no in-repo precedent: a transaction-level advisory lock (only session-level exists), atomic JSONB-key claiming on `input_data` (no `jsonb_set` usage), and executing a datasource reindex through the cron dispatch chain from a DB poll rather than from an APScheduler-fired job (kwargs are built only inside `__schedule_*_job`; git_faq bypasses the tracking wrapper). The leader-only engine plus non-leader API means correctness depends on cross-pod DB state, stale-run recovery, and failover re-entry of `start_async`.

Test posture is moderate: router/service tests are mock-heavy and easy to extend; cron has no coverage of `_tracked_run*` or the watcher body; UI has no row-menu tests; the SDK has no scheduler client and harness tests need a live environment. Key risks: the cron-skip contradiction between the test list and decision 2, git_faq not producing runs, unscoped run-history reads (AC4), duplicate error toasts from the `api` wrapper, and ambiguity about skipping test-harness for runs while authoring tests there.

---

## 8. External References

None named by the task as files outside the repositories (the three repo paths are in-scope working trees). Coverage notes: `/home/aliaksei_chumakou/codemie-dev/codemie-sdk` resolved but is not codegraph-indexed; covered by Glob/Read only (harness scheduler tests, `AGENTS.md`, Python SDK `services/` listing, no scheduler service/client found; Node.js SDK `sdk/codemie-nodejs` not inspected beyond a filename glob that found none). Key facts for the spec: harness scheduler tests are at `codemie-sdk/test-harness/codemie_test_harness/tests/scheduler/test_scheduler_service.py`; the `scheduler_integration` fixture creates schedulers; errors assert `HTTPError` + `response.json()["error"]["message"]`; "SDK first" rule in `test-harness/AGENTS.md`.
