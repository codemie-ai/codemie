# EPMCDME-15438 Run now for schedulers - Spec

Size L (25/36). Two repos: back-end `codemie` and UI `codemie-ui`; no `codemie-sdk` changes. No Alembic migration. PO decisions override the ticket (notably AC10: no `modify_job(next_run_time=now())`).

**Revised after MR review (!4499).** Where the text below changed from the first draft: personal schedulers are owner-only; Git FAQ is supported; cron and Run now share one admission guard and a cron fire that meets an active run is recorded as `skipped`; workflow runs stay `running` until the execution finishes; rejected actor invocations fail the run; lifecycle logs are persisted; leadership regain spares runs still executing in the process. Deliberate deviations from the first draft are marked *(revised)*.

## Problem and approach

Users cannot start a configured scheduler on demand. Only the leader pod runs `Cron` (`triggers/node_controller.py`, `triggers/bindings/cron.py`), while an API request normally lands on a non-leader. So the API only records intent in Postgres, and the leader's existing 10s watcher (`Cron.__watch_settings`) picks it up and runs it through the same pipeline as a cron fire.

1. `POST /v1/schedulers/{scheduler_id}/run` validates and inserts a `SchedulerRun` (`status='running'`, `trigger='manual'`, no `claimedAt`).
2. The leader watcher atomically claims the row, then executes the job with the kwargs the cron job already holds, updating that same row.

Ruled out: APScheduler `modify_job` (wrong pod, would shift next fire); a new `queued` status (PO); a `triggered_by` column or any migration (PO); rebuilding actor payloads per datasource type (duplicates the ~12-type chain in `__schedule_datasource_job`).

## Back-end

### Endpoint (`rest_api/routers/schedulers.py`, logic in `SchedulerRunService`)
- `user = Depends(authenticate)`. Success is **202 Accepted** (the run is queued for the leader, not executed in-request; repo precedent: 202 for pending work in `google_oauth.py`, 201 only for plain resource creation). Body: new response model with at least `id`, plus `status`, `trigger`, `startedAt` in the casing of `SchedulerRunListItem`.
- Order of checks:
  1. Load setting by id. Missing, not `credential_type='SCHEDULER'`, or not visible to caller -> **the same** `raise_not_found(scheduler_id, "Scheduler")` call (identical status, message, details). *(revised)* Runnable = `SchedulerSettingsService.get_scheduler_for_run`, built on `UserSetting.is_owned_by` and `ProjectSetting.is_shared_with`. A **personal (USER-scoped) scheduler is owner-only, admins included**, because the run executes under the owner's identity and credentials. A PROJECT-scoped scheduler follows the list rule (`_visible_project_names`): admin/maintainer, else `project_name in user.project_names`. Every denial is the same 404 as a missing scheduler.
  2. `is_enabled` falsy (absent = disabled) -> **409**, message "Scheduler is disabled".
  3. *(revised)* Git FAQ is supported. Its cron job is registered through `_tracked_run_sync` like every other datasource job, so it gets run history, the inactive-owner skip and manual pickup. The first draft's 400 is removed; scheduled Git FAQ runs now also appear in run history.
  3. Inside one DB transaction take `pg_advisory_xact_lock(<two-int key>)`: namespace constant plus a stable hash of `scheduler_id` (`SchedulerRunRepository.create_run_guarded`; the namespace is registered beside the existing lock-id registries). Under the lock:
     - any `status='running'` run for the scheduler (cron or manual) -> **409** "Scheduler is already running";
     - datasource scheduler and target `IndexInfo` (`resource_id`) has `completed==False and error==False` -> **409** "Datasource is being indexed";
     - else insert the run and commit (releases the lock).
- `input_data` = what the cron path writes for that resource type (assistant: `task` = prompt or "Do it", `assistantId`; workflow: `task`, `workflowId`; datasource: `resourceId` = scheduler id as `_tracked_run_sync` does) plus `{"triggeredBy": {"id": user.id, "name": user.full_name}}`.
- Every error response must not reveal scheduler details beyond what the caller sent.
- *(revised)* Scheduled runs take the same lock and running-run check (`_tracked_run` and `_tracked_run_sync` insert through `create_run_guarded`), so Run now and cron cannot overlap on one scheduler.

### Repository additions (`SchedulerRunRepository`, SQLAlchemy expressions; the older raw-SQL queries are unchanged)
- `create_run_guarded(run, extra_conflict)`: lock + checks + insert as above, used by both Run now and scheduled runs; `extra_conflict` is the datasource-indexing check, re-read under the lock.
- `list_unclaimed_manual_runs()`: running manual runs without `claimedAt` in `input_data` (`has_key`; SQL NULL and JSON null `input_data` count as unclaimed), oldest first.
- `claim_manual_run(run_id, now) -> bool`: ONE conditional `UPDATE` (`jsonb_set` on `input_data`, `started_at=now`, `WHERE id AND status='running' AND NOT claimed`); returns `rowcount == 1`. Resets `started_at` so duration excludes queue wait.
- `fail_interrupted_runs(in_flight_ids)`, `fail_stale_unclaimed(...)`, `fail_overlong(...)` for the sweeps below (set `status='failed'`, `finished_at`, `duration_ms`, `error_data`; never `cancelled`).
- `update(run_id, fields)` locks the row and ignores a status write to a run no longer `running`, so a late actor result cannot overwrite a swept run.

### Trigger engine (`cron.py`)
- `_tracked_run` / `_tracked_run_sync` gain optional `run_id: str | None = None`. When set they update that row instead of creating one, and never rewrite `input_data`. Without it, behaviour (including `trigger="scheduled"`) is byte-identical to today. `run_id` is a named param so it is not forwarded to actors.
- After `__actualize_jobs` in each `__watch_settings` tick (so a just-enabled scheduler already has its job): for each unclaimed manual run whose `scheduler_id` is in `self.jobs`, claim it; on win, take `self.jobs[id].instance.func` and `.kwargs` (exactly what cron would run, owner identity via the existing `resolve_trigger_user(user_id)` path baked into those kwargs) and launch `func(**kwargs, run_id=run.id)` as a background task (`asyncio.create_task` for coroutine functions, `asyncio.to_thread` for `_tracked_run_sync`; keep task references). The watcher never awaits them. A run whose job is absent is left unclaimed and ends via the queued timeout. APScheduler jobs and next fire times are never touched.
- Pickup latency is up to ~10s; the cached `IndexInfo` (300s TTL) used for datasource kwargs is the same staleness cron has.
- *(revised)* Overlap: a cron fire that meets a queued or running run is recorded as `skipped` ("Skipped: previous run still in progress") and its actor never starts. APScheduler `max_instances=1` already prevented two scheduled runs overlapping; this closes the cron versus manual gap.
- *(revised)* A workflow run stays `running` until its execution leaves In Progress / Not Started (`_wait_for_workflow`, bounded by `SCHEDULER_RUN_MAX_DURATION`), so the single-active-run guard holds for the whole execution; a failed or aborted execution fails the run. Transient errors reading the execution status are retried (up to 12 consecutive) instead of failing the run.
- *(revised)* `invoke_assistant` and `invoke_workflow` return a failure marker when the invocation is rejected; the tracked wrapper records the run as `failed` with the reason. Webhook callers ignore the result and behave as before. Actor results are typed in `triggers/actor_outcomes.py` (`ActorOutcome`, `InvocationResult`).
- *(revised)* Both wrappers persist lifecycle log entries (`Run started`, then `Run completed` / `Run failed`; a skipped run gets one WARNING entry) in the format `SchedulerRunService._build_logs` reads. The actor's own log output is not captured.
- *(revised)* The prompt rules (strip, truncate to `SCHEDULER_PROMPT_SIZE_LIMIT`, default "Do it") and the `input_data` shape are shared by cron and Run now (`triggers/bindings/run_input.py`), so history shows what the actor executes.

### Stale runs (`configs/config.py`, ints in seconds with unit comment, style of `DATASOURCE_QUEUE_TIMEOUT`)
- `SCHEDULER_RUN_QUEUED_TIMEOUT: int = 900`, `SCHEDULER_RUN_MAX_DURATION: int = 21600`.
- On leadership start (`Cron.start_async`): mark `failed` every `running` row with `trigger='scheduled'` or with `claimedAt`; `error_data={"type":"Stale","message":"Interrupted by trigger engine restart"}`. Unclaimed manual rows stay for the new leader. *(revised)* Rows whose tasks are still executing in this process (the same `Cron` instance is restarted on leadership regain) are skipped; the wrappers register their run id while running, and the max-duration sweep still closes them if they hang.
- Each watcher tick: unclaimed manual run older than the queued timeout (by `started_at`) -> failed, "not picked up by trigger engine"; any `running` run older than max duration -> failed, "exceeded max run duration". Sweep DB work runs via `asyncio.to_thread`; sweep and pickup errors are logged and never stop the watcher.

## UI (`codemie-ui`)
- `SchedulersPage.tsx` `renderActions`: add "Run now" item to the row `NavigationMore` only. `disabled` (supported by `NavigationItem`) with an explanatory title when the scheduler is not enabled. Click opens the existing `ConfirmationModal`; confirm calls the store.
- `store/schedulers.ts`: `runNow(id)` does `api.post('v1/schedulers/${id}/run')`, returns the run id. It must NOT add its own error toast: the `api` wrapper already toasts the server message for 404/409/400/other (do not set `skipErrorHandling`, do not copy the double-toast `catch` of `toggleScheduler`). Rethrow so the page does not navigate. Success toast optional (one line), then navigate to the run's Run Details route.
- `SchedulerRunDetailsPage.tsx`: show "Triggered by <input.triggeredBy.name>" (fallback `id`) only when `input.triggeredBy` is present.
- User-facing text for disabled / already running / datasource indexing / not found comes from the back-end messages above.

## Acceptance criteria
1. Row menu shows "Run now" on the Schedulers page; enabled for enabled schedulers, disabled otherwise.
2. UI uses the dedicated POST; cron expression is never edited.
3. Endpoint returns 202 and creates a `running`, `trigger='manual'` run with `input_data.triggeredBy`.
4. Not-found and not-runnable return byte-identical 404. *(revised)* A personal scheduler runs only for its owner (other project members and admins get 404); a project scheduler runs for admin/maintainer and project members, and a non-member gets 404.
5. Disabled -> 409. *(revised)* Git FAQ schedulers are runnable like other datasource schedulers (202).
6. Existing `running` run, or in-progress target datasource -> 409; two simultaneous requests yield exactly one run.
7. Leader executes the run via the same job func/kwargs as cron, as the scheduler owner, updating the same row (status, timestamps, duration, conversation/execution links, logs).
8. A claim succeeds exactly once.
9. Cron job id, trigger and next_run_time are unchanged after a manual run. *(revised)* A cron fire that meets a queued or running run is recorded as `skipped` and does not execute.
10. Run appears in Run History and Run Details with "Triggered by".
11. Stale sweeps behave as specified; stale rows are `failed`.
12. UI toasts: one per failure, none duplicated; success navigates to run details.

## Non-goals
- No APScheduler `modify_job`/`next_run_time` change, no cron schedule change.
- No `queued` status, no `triggered_by` column, no Alembic migration.
- No auth added to `PATCH /schedulers/{id}`; no scope-filtering of `scheduler-runs` GET endpoints.
- No "Run now" in other UI places (run history, details, datasource pages).
- No run cancellation; no Python or Node.js SDK change and no harness e2e test.

## Testing
- Back-end (pytest; extend `tests/codemie/rest_api/routers/test_schedulers.py`, add cron tests; opt-in real-Postgres tests in `tests/codemie/repository/test_scheduler_run_repository_postgres.py` run with `RUN_NOW_PG_TEST_URL`): runnable / not runnable / admin -> 404 vs 202 (404 bodies identical; personal scheduler owner-only); enabled vs disabled; git_faq 202; 409 on running run and on in-progress datasource; advisory-lock path (lock statement issued before check+insert, one winner under concurrent calls); persisted `trigger='manual'` and `triggeredBy`; claim atomic (second claim returns False); pickup executes via job kwargs and updates the same row with `run_id`; `_tracked_run` without `run_id` unchanged; cron job `next_run_time`/trigger untouched; cron still fires with a manual run running (optional); both stale sweeps and leader-start sweep (unclaimed manual survives). Router tests need a real `User` override for `authenticate`.
- UI (Vitest, `src/pages/schedulers/__tests__/`): menu item present / disabled, confirmation, navigation on success, no navigation and single toast on 404/409/400, "Triggered by" rendering.
- Gates: back-end `poetry run pytest tests/ --ignore=tests/enterprise/` plus `make ruff`; UI lint/type-check/tests per its quality-gates guide (`npm ci` first). Commits reference EPMCDME-15438; no push/MR without asking.

## Open risks
- *(revised)* A late finish of a task whose row a sweep already failed is ignored (the row stays `failed`); the task itself is not cancelled.
- The in-process registry of running runs spares only this process's runs on leadership regain. A run still executing on another pod that lost the lock is failed by the new leader's sweep.
- Pickup waits for a valid job in `self.jobs`; a scheduler that never validates times out after 15 min.
- Run history endpoints remain unscoped (pre-existing, out of scope).
