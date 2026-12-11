# EPMCDME-15438 Run now for schedulers Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** `POST /v1/schedulers/{id}/run` records a manual `SchedulerRun`; the leader's watcher claims and executes it via the cron job's own func/kwargs; UI row action.

**Architecture:** API pod inserts `running`/`manual` row under a per-scheduler `pg_advisory_xact_lock`; leader `Cron.__watch_settings` claims it atomically (`input_data.claimedAt`) and runs `job.func(**job.kwargs, run_id=...)`. No migration, no APScheduler job changes.

**Tech Stack:** FastAPI, SQLModel/raw `text()` SQL, APScheduler; React/TS, Valtio, Vitest.

**Spec:** `/home/aliaksei_chumakou/codemie-dev/codemie/docs/superpowers/tasks/2026-10-05-epmcdme-15438-run-now-scheduler/spec.md` (analysis: `technical-analysis.md` beside it).

**Commits:** per task, from that task's repo, stage ONLY the listed files by explicit path (never `git add -A`/`.`; unrelated dirty files exist in all repos), message `EPMCDME-15438: <Capital sentence>` using the repo's existing convention; no `--no-verify`. No pushes, no MRs.

## Repos and commands

- BE = `/home/aliaksei_chumakou/codemie-dev/codemie` (branch EPMCDME-15438_run_now_trigger_for_schedulers). Test: `poetry run pytest <path> -v`; before handoff `poetry run pytest tests/ --ignore=tests/enterprise/` and `make ruff` (per `.ai-run/guides/quality-gates.md`).
- UI = `/home/aliaksei_chumakou/codemie-dev/codemie-ui` (branch ..._ui). `npm ci` first; `npm run test:unit -- <file>` / `npm run test:integration -- <file>`; before handoff `npm run lint`, `npm run typecheck`, `npm run test:unit:slnt`, `npm run test:integration:slnt` (run individually).

## Global Constraints

- Success is 202; not-found and not-visible use the identical `raise_not_found(scheduler_id, "Scheduler")`; disabled 409 "Scheduler is disabled"; git_faq 400 "Run now is not supported for this scheduler type"; running 409 "Scheduler is already running"; datasource indexing 409 "Datasource is being indexed".
- No cron-skip logic, no `modify_job`, no `queued` status, no migration, no auth change to PATCH, no scoping of `scheduler-runs` GET, no change to git_faq cron tracking or the `_tracked_run_sync` lock-skip bug.
- Stale = `failed`, never `cancelled`. `_tracked_run*` without `run_id` stays byte-identical (`trigger="scheduled"`).
- UI: never set `skipErrorHandling` and never add own error toast (the `api` wrapper already toasts).

## Review Focus

- Two simultaneous POSTs for one scheduler yield exactly one run (B1 test: lock statement precedes check+insert).
- Scheduler with absent `is_enabled` is disabled (409), not runnable (B2).
- Claim twice -> second returns False (B1); run row whose job is absent stays unclaimed (B3).
- Pickup/sweep exception must not stop the watcher (B3, B4).
- Late completion of a swept row overwrites it (accepted; no test).

---

### Task B1: Repository - guarded create, list, claim

**Repo:** BE. **Files:**
- Modify: `src/codemie/repository/scheduler_run_repository.py` (add three methods beside `delete_run`, same raw `text()` + `engine.connect()` style)
- Test: `tests/codemie/rest_api/routers/test_schedulers.py` (extend; existing patched `_get_engine` pattern)

**Interfaces:**
- Produces: `create_manual_run_guarded(run: SchedulerRun, extra_conflict: Callable[[], str | None] | None = None) -> str | None` (conflict message or None after insert); `list_unclaimed_manual_runs() -> list[SchedulerRun]`; `claim_manual_run(run_id: str, now: datetime) -> bool`.

Test-first: yes — `create_manual_run_guarded` issues `pg_advisory_xact_lock` before the running-run SELECT and the INSERT, returns "Scheduler is already running" when a running row exists (no INSERT), returns the `extra_conflict` message when given, inserts otherwise; `claim_manual_run` returns `rowcount == 1` and the SQL contains `jsonb_set` and `NOT (... ? 'claimedAt')`.

- [ ] Write failing tests with the mocked engine/connection capturing executed SQL order.
- [ ] Implement: one `engine.begin()` transaction; `SELECT pg_advisory_xact_lock(:ns, :h)` with a new namespace constant `SCHEDULER_RUN_LOCK_NS` (register beside the existing lock-id registries in `triggers/job_lock.py`/`node_controller.py` comments; hash = signed 32-bit from `hashlib.blake2b(scheduler_id, digest_size=4)`, as `datasource_lock_key` at `job_lock.py:62` does); then `SELECT 1 ... WHERE scheduler_id=:id AND status='running' LIMIT 1`; then call `extra_conflict()`; else INSERT via `session.add` equivalent in the same transaction. `claim_manual_run`: single `UPDATE codemie.scheduler_runs SET input_data = jsonb_set(coalesce(input_data,'{}'::jsonb),'{claimedAt}',to_jsonb(:now_iso::text)), started_at=:now WHERE id=:id AND status='running' AND NOT (coalesce(input_data,'{}'::jsonb) ? 'claimedAt')`. `list_unclaimed_manual_runs`: `status='running' AND trigger='manual' AND NOT (coalesce(input_data,'{}'::jsonb) ? 'claimedAt') ORDER BY started_at`.
- [ ] Run `poetry run pytest tests/codemie/rest_api/routers/test_schedulers.py -v`; commit the two files.

### Task B2: Run-now service, visibility helper, endpoint

**Repo:** BE. **Files:**
- Modify: `src/codemie/service/settings/scheduler_settings_service.py` (new shared `get_visible_scheduler(scheduler_id, user) -> Settings | None` next to `_build_list_filters` ~L467: SCHEDULER credential type + admin/maintainer or `project_name in user.project_names`; reuse it from the list ORM path only if trivial)
- Modify: `src/codemie/service/scheduler_run_service.py` (new `run_now(scheduler_id, user) -> SchedulerRun`)
- Modify: `src/codemie/rest_api/models/scheduler_run.py` (new `RunNowResponse(id, status, trigger, startedAt)`, casing as `SchedulerRunListItem`)
- Modify: `src/codemie/rest_api/routers/schedulers.py` (`@router.post("/schedulers/{scheduler_id}/run", response_model=RunNowResponse, status_code=202)` with `user=Depends(authenticate)`; router only delegates)
- Test: `tests/codemie/rest_api/routers/test_schedulers.py`

**Interfaces:**
- Consumes: B1 `create_manual_run_guarded`.
- Produces: `SchedulerRunService.run_now`.

Test-first: yes — non-member and missing scheduler produce byte-identical 404 bodies; member/admin get 202 with `trigger="manual"`; disabled (and absent `is_enabled`) 409; datasource `index_type=git_faq` 400; guarded-create conflict message becomes 409; datasource with `IndexInfo` `completed==False and error==False` passes an `extra_conflict` returning "Datasource is being indexed"; persisted `input_data` has `triggeredBy={"id": user.id, "name": user.full_name}` plus per-type fields.

- [ ] Write failing tests; router tests use a `TestClient` with `authenticate` overridden by a real `User` (not `lambda: None`) and the `_make_delete_client` ExtendedHTTPException handler.
- [ ] Implement check order: visibility -> `raise_not_found`; enabled; git_faq (read `index_type` via `_get_cred_value`) -> `ExtendedHTTPException` 400; build `input_data` as cron writes it (assistant `{task: prompt or "Do it", assistantId}`; workflow `{task, workflowId}`; datasource `{resourceId: scheduler_id}`; import `DEFAULT_TASK_PROMPT` from `triggers/bindings/cron.py:76`, or move it to `triggers/config.py` if the import is circular) + `triggeredBy`; call `create_manual_run_guarded(..., extra_conflict)`; non-None -> `raise_conflict(msg)`. Datasource in-progress test is `IndexInfo.get_by_id(resource_id)`.
- [ ] Run the test file; commit the five files.

### Task B3: Cron - `run_id` support and watcher pickup

**Repo:** BE. **Files:**
- Modify: `src/codemie/triggers/bindings/cron.py` (`_tracked_run` L79, `_tracked_run_sync` L158: optional `run_id: str | None = None`; when set, skip `SchedulerRun` creation, `repo.update(run_id, ...)` the existing row, never rewrite `input_data`; add `async def __pickup_manual_runs(self)` called at the end of `__watch_settings` L345 after `__actualize_jobs`, wrapped in try/except with logging)
- Test: `tests/codemie/triggers/bindings/test_cron_run_now.py` (new; fixtures as in `test_cron.py`, private access `cron_instance._Cron__x`)

**Interfaces:**
- Consumes: B1 `list_unclaimed_manual_runs`, `claim_manual_run` (called via `asyncio.to_thread`).
- Produces: `_tracked_run(..., run_id=None)`, `_tracked_run_sync(..., run_id=None)`.

Test-first: yes — with `run_id` the repo `create` is never called and `update` targets that id with `status=completed`; without `run_id` behaviour is unchanged (`create` called, `trigger="scheduled"`); `run_id` is not forwarded to the actor; pickup claims an unclaimed manual run whose scheduler is in `self.jobs` and launches `job.instance.func(**job.instance.kwargs, run_id=id)` (coroutine -> `asyncio.create_task`, `_tracked_run_sync` -> `asyncio.create_task(asyncio.to_thread(...))`, task refs kept in a set); losing claim (False) launches nothing; run with no job stays unclaimed; `add_job`/`modify_job`/`reschedule_job` never called; exception in pickup is logged and swallowed.

- [ ] Write failing tests; run `poetry run pytest tests/codemie/triggers/bindings/test_cron_run_now.py -v` (fail).
- [ ] Implement; add a done-callback that logs task exceptions. Do not touch cron kwargs or the scheduler jobs.
- [ ] Run new tests plus `tests/codemie/triggers/bindings/`; commit both files.

### Task B4: Config timeouts and stale sweeps

**Repo:** BE. **Files:**
- Modify: `src/codemie/configs/config.py` (~L363-366: `SCHEDULER_RUN_QUEUED_TIMEOUT: int = 900  # seconds`, `SCHEDULER_RUN_MAX_DURATION: int = 21600  # seconds`)
- Modify: `src/codemie/repository/scheduler_run_repository.py` (three conditional-UPDATE methods setting `status='failed'`, `finished_at`, `duration_ms`, `error_data`)
- Modify: `src/codemie/triggers/bindings/cron.py` (`start_async` L242 calls the interrupted sweep once; each watcher tick runs the two timeout sweeps via `asyncio.to_thread`, errors logged and swallowed)
- Test: `tests/codemie/triggers/bindings/test_cron_run_now.py`, `tests/codemie/rest_api/routers/test_schedulers.py`

**Interfaces:**
- Produces: `fail_interrupted_runs() -> int` (running AND (trigger='scheduled' OR claimedAt present); error `{"type":"Stale","message":"Interrupted by trigger engine restart"}`), `fail_stale_unclaimed(older_than_seconds: int) -> int` ("not picked up by trigger engine"), `fail_overlong(older_than_seconds: int) -> int` ("exceeded max run duration").

Test-first: yes — each method's SQL targets only `status='running'` rows and never sets `cancelled`; the unclaimed manual row survives `fail_interrupted_runs`; `start_async` invokes the interrupted sweep; a watcher tick invokes both timeout sweeps with the configured values and keeps going when one raises.

- [ ] Write failing tests, implement, run both test files, commit the four files.

### Task U1: Run now row action (UI)

**Repo:** UI. **Files:**
- Modify: `src/store/schedulers.ts` (add `runNow: (id: string) => Promise<string>` to `SchedulersStoreType` and the proxy: `api.post(\`v1/schedulers/${id}/run\`)`, return `(await response.json()).id`; NO catch/toast; follow `fetchSchedulers` URL style)
- Modify: `src/pages/schedulers/SchedulersPage.tsx` (`renderActions` L191-233: "Run now" item with `disabled: !item.isEnabled` and an explanatory title; new `schedulerToRun` state; second `ConfirmationModal` after L382-388, modelled on delete; on confirm `try { id = await runNow; toaster.info(...); router.push(\`/schedulers/${scheduler.id}/runs/${id}\`) } catch {}` so failure neither navigates nor re-toasts)
- Test: `src/pages/schedulers/__tests__/SchedulersPage.integration.test.tsx` (extend; existing mocks return `items: []`, add a scheduler item; `mockAPI('POST', 'v1/schedulers/<id>/run', ...)`)

Test-first: yes — enabled scheduler row menu shows "Run now" and confirming POSTs once then navigates to `/schedulers/<id>/runs/<runId>`; disabled scheduler item is disabled; 409/404/400 mocks produce no navigation and exactly one error toast.

- [ ] Write failing tests, run `npm run test:integration -- src/pages/schedulers/__tests__/SchedulersPage.integration.test.tsx`; implement; rerun.
- [ ] `npm run lint`, `npm run typecheck`; commit the three files.

### Task U2: "Triggered by" on run details (UI)

**Repo:** UI. **Files:**
- Modify: `src/pages/schedulers/SchedulerRunDetailsPage.tsx` (next to `DetailsProperty label="Trigger"` L134: render `Triggered by` = `input.triggeredBy.name` falling back to `.id`, only when `run.input?.triggeredBy` is present)
- Test: `src/pages/schedulers/__tests__/SchedulerRunDetailsPage.integration.test.tsx` (extend)

Test-first: yes — run with `input.triggeredBy={id,name}` shows the name; with only `id` shows the id; without `triggeredBy` shows no "Triggered by" label.

- [ ] Write failing tests, implement, run that test file, `npm run lint`, commit the two files.


---

Order: B1 -> B2 and B1 -> B3 -> B4; U1/U2 independent.

**Negative-constraint pass:** spec Non-goals and "no cron-skip" honored: B3 only touches `_tracked_run*` and the watcher, never cron job kwargs or scheduling; B4 touches no migration; U1 sets no `skipErrorHandling`; no task edits PATCH or scopes scheduler-runs GET.
