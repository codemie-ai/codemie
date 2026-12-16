# Technical Research

**Task**: workflow recovery execution-record redis (EPMCDME-16759, backend)
**Generated**: 2026-11-12
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-16759 backend part of the workflow recovery execution record. Branch EPMCDME-16759 is cut from origin/EPMCDME-16767_workflow-recovery-pod-loss; MR goes there, not draft. The package part (16758, in MR !84) is not merged: the pin of codemie-enterprise must switch to a git ref of the branch EPMCDME-16758 (it also contains 16729). Lock only with Poetry 2.4.0 (uvx --from poetry==2.4.0 poetry lock). Decisions already taken in 16758, do not redo: release at SUCCEEDED/FAILED checks owner and generation; ABORTED clears owner per D14 from any pod; operator resume requires owner=null and expected generation; manual resume per D7 in any status. Harness is not run. If a test fails, compare with origin/main.

The full story (acceptance criteria, decisions D1-D24, constraints, plan notes 1-6) is at /Users/oleg_sotnichenko/codemie-dev/docs/stories/2026-11-03-workflow-recovery-execution-record/children/workflow-recovery-execution-record-backend/story.md - read it in full. Run order: /Users/oleg_sotnichenko/codemie-dev/docs/fr-20261015-001/run-order.md. The package side lives in /Users/oleg_sotnichenko/codemie-dev/codemie-enterprise (branch EPMCDME-16758; read its service API for create record, progress, release at terminal, release at interruption, manual resume claim). The earlier backend commits on this branch (flag, enterprise bridge in src/codemie/enterprise/, heartbeat, settings, 16756 checkpointing) are already present; find the existing bridge and how it is wired.

Research must cover: the four start paths (normal/manual resume x background/streaming), the sub-workflow child start, the three terminal status writers and ABORTED-wins-over-others, INTERRUPTED/AUTHENTICATION_REQUIRED end, the step-completion hook for progress (incl. children -> root), the resume route and the 409 ExtendedHTTPException, OpenAPI baseline, the pin in pyproject.toml/poetry.lock, and existing Redis/test patterns (real-Redis test option).

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: backend can call the package record API.**
- Flag seam: `src/codemie/enterprise/workflow_recovery.py:20` `is_workflow_recovery_enabled()` = `loader.has_enterprise()` and `customer_config.is_feature_enabled("workflowRecovery")`. Callers: `workflows/workflow.py:1140` (durability), bridge.py:144, `scripts/measure_workflow_checkpoints.py`.
- Loader guard: `src/codemie/enterprise/loader.py:209-227` imports `RecoveryRedisSettings`, `WorkflowRecoveryService`, `WorkflowRecoverySettings`; `HAS_WORKFLOW_RECOVERY`, `has_workflow_recovery()`.
- Bridge: `src/codemie/enterprise/workflow_recovery_service/bridge.py` - `start_workflow_recovery(flag)` (line 83) builds settings from `config.WORKFLOW_RECOVERY_*`/`PLATFORM_HEARTBEAT_*` (lines 45-71, `record_retention=WORKFLOW_RECOVERY_RETENTION_SECONDS`, default 604800), creates `WorkflowRecoveryService(settings, BackendRecoveryPort())`, fails open (returns None, logs type only). `attach_workflow_recovery(app)` (141) stores it ONLY in `app.state.workflow_recovery_service`; called at `rest_api/main.py:1351`, stopped via `detach_workflow_recovery`.
- Accessor for workflow threads: none found. Nothing outside `main.py`/bridge reads `app.state.workflow_recovery_service` (searched `src/` for `workflow_recovery_service`). Executor, status service and routes have no handle to the service.
- Port: `enterprise/workflow_recovery_service/port.py:27` `BackendRecoveryPort`: only `pod_id()` real (`POD_NAME` env or hostname). `has_local_capacity`, `is_draining`, `list_recovery_candidates`, `mark_execution_*`, `resume_locally` raise `WorkflowRecoveryNotImplementedError`. No `is_execution_live`, no registry (16735 not done; run-order shows it empty).
- Package service API (branch EPMCDME-16758, `codemie-enterprise/src/codemie_enterprise/workflow_recovery/service.py`; all sync, blocking Redis; `record_progress` must not run on the event loop):
  - `create(execution_id, *, generation=1, malformed_raw=None) -> CreateResult` (CREATED | ALREADY_EXISTS; holds generation in memory on CREATED) :141
  - `record_progress(execution_id, checkpoint=True) -> RecordResult | None` (None = not held or throttled; raises `RecoveryRecordError` on Redis failure; throttle stamp set before write) :193
  - `release_terminal(execution_id, status: "SUCCEEDED"|"FAILED"|"ABORTED") -> RecordResult` (ABORTED works from any pod without held generation; SUCCEEDED/FAILED without held generation = NOT_APPLIED, no Redis call; other status raises `ValueError`) :207
  - `release_interruption(execution_id) -> RecordResult` (no held generation = NOT_APPLIED) :229
  - `manual_resume(execution_id) -> ResumeResult(result, generation)` (APPLIED sets owner, generation+1, holds) :172
  - Also `claim`, `operator_resume`, `hand_over`, `hand_over_planned`, `held_generation`: not for this task (AC forbids callers).
  - Redis errors raise `RecoveryRecordError`; `RecordResult` = APPLIED | NOT_APPLIED. Package exports: `workflow_recovery/__init__.py` (no `TerminalStatus` export; it is in `record.py:35`).
  - Package branch version 2.3.50 (`codemie-enterprise/pyproject.toml:3`); git HEAD of the sibling checkout is `EPMCDME-16758`.

**Purpose B: start paths (record created before first step).** All four converge on `WorkflowExecutor._execute_workflow_stream` (`workflows/workflow.py:967`) -> `_run_workflow_execution` (:1136) -> `on_workflow_start` (:1213).
- Normal start, route `PUT/POST` in `rest_api/routers/workflow_executions.py`: row created at :260 (`WorkflowService().create_workflow_execution`, `service/workflow_service.py:316`, id = `uuid4`, status IN_PROGRESS, `parent_execution_id` param). Streaming branch :288-323 (`create_executor(resume_execution=False)` + `_handle_streaming_execution`, `routers/utils.py:191`, which runs `workflow.stream_to_client`); background branch :326-343 (`background_tasks.add_task(workflow.stream)`). Both wrapped in `except Exception` -> 500 (:344).
- Manual resume, route `resume_workflow_execution` (:380): finds row (:404), `validate_execution_workflow`, no status check, no ownership check; streaming :425-447 / background :449 via `create_executor(resume_execution=True)`; whole block in `try ... except Exception -> 500` (:451).
- `stream()` (:1200) and `stream_to_client()` (:1204) are identical: both call `_execute_workflow_stream(enable_verbose_consumer=True)`. `on_workflow_start` (:1213): `resume_execution and execution_id` -> `inputs=None`, `start_progress()`, `resume_states()`; `execution_id` given -> normal; no `execution_id` -> executor creates the row itself (:1246-1253, the "executor fallback" of D12).
- Other callers of the same executor with an existing id: evaluation, `service/workflow_evaluation_service.py:143-156` (creates row, `executor.stream()`); no flag/root check exists there. Callers of `create_executor`: workflow_executions.py:308/326/435, workflow_evaluation_service.py:148, sub_workflow_node.py:91/125, workflow.py:292 (inside the factory).
- `SupervisorWorkflowExecutor` (`workflows/supervisor_workflow.py:36`) extends the executor.

**Purpose C: child (sub-workflow) start.** `workflows/nodes/sub_workflow_node.py:64` `execute`: `_create_child` (:102) calls `WorkflowService.create_workflow_execution(..., parent_execution_id=self.execution_id)` (:115), sets `parent_exec.active_sub_execution_id` (also set in `create_workflow_execution` :428-432 and :134), then `child_executor.stream()` on the parent's thread (:136) with its own `WorkflowExecutionService`. `_resume_child` (:80) re-runs the child with `resume_execution=True` (:97). Root test available: `WorkflowExecution.parent_execution_id` (`core/workflow_models/workflow_execution.py:185`, indexed); chain walk exists in `WorkflowService.get_nesting_depth` (`workflow_service.py:~504-518`). The child executor passes through the same `_execute_workflow_stream`, `finish`, `fail`, `abort`, `interrupt`. Parallel children: `active_sub_execution_id` is a single column, overwritten (plan note 3 confirmed at :134 and workflow_service.py:431).

**Purpose D: terminal status writers.** `service/workflow_execution/workflow_execution_service.py`:
- `finish()` :367 - skips if row ABORTED (:376, returns early, no write); preserves `AUTHENTICATION_REQUIRED` (:383) instead of writing SUCCEEDED; otherwise SUCCEEDED (:393). Called only when run did not raise, from `_execute_workflow_stream` finally (`workflow.py:1049-1050`, `workflow_succeeded` flag).
- `fail()` :120 - skips if ABORTED (:129); otherwise FAILED (:141). Callers: `workflow.py:1301` (`_handle_task_exception`), `nodes/base_node.py:406` (LiteLLM BadRequest, node returns END and the run later calls `finish()`, see below) and :945.
- `abort()` :195 - no ABORTED guard; always writes ABORTED (:208) on whichever pod serves `PUT .../abort` (`workflow_executions.py:357-371`, builds a new `WorkflowExecutionService`, not the running executor); then `_abort_active_sub_execution` :261 (cascade to the one `active_sub_execution_id`, skips children already terminal :282). Also used by `abort_by_conversation_id` :231.
- After an `abort()`, the owner thread keeps running; its later `finish`/`fail` see ABORTED and return early; its `finish_state` skips the token update when ABORTED (:490).
- Sequence note: a `fail()` via base_node:406 writes FAILED and returns `{NEXT_KEY:[END_NODE]}`; the graph then ends normally, so `finish()` runs afterwards (workflow.py:1049) and overwrites FAILED with SUCCEEDED (no FAILED guard in `finish`). Verified by reading the code only; no test checked.
- `_TERMINAL_STATUSES` set at :37.
- INTERRUPTED: `interrupt()` :299 (`_is_aborted` guard :309); reached from `_handle_interrupt` (`workflow.py:1261`) on `InterruptedException`, after which `finish()` is NOT called (`workflow_succeeded` False). AUTHENTICATION_REQUIRED: `mark_authentication_required` :334 (via `base_node.py:427`), the run then ends normally and `finish()` runs (keeps the status). A child that is INTERRUPTED makes the parent raise `InterruptedException` (`sub_workflow_node.py:149-154`).

**Purpose E: step completion (progress).** `finish_state` (`workflow_execution_service.py:480`) is the single per-step completion write, under `workflow_execution_lock` (RLock per service instance). Callers: `nodes/base_node.py:323` (success), :390 (failure), :422 (auth required), `workflow.py:1297` (task exception). There is no other step hook; `record_transition` (:535, base_node:288) is called at step start. Each child has its own `WorkflowExecutionService` instance and lock, so parallel children are not serialized by one lock. `WorkflowExecutionService.workflow_execution` (refreshed row) carries `parent_execution_id` and is available there.

**Purpose F: resume route rejection (409).** Route above. `ExtendedHTTPException(code, message, details, help, expected)` at `core/exceptions.py:44-74`; precedent for 409: `service/mcp_config_service.py:626-631`. Error body shape `{"error":{"message","details","help"}}` (project memory).

**Other touched code**
- `src/codemie/configs/config.py:605-626` recovery settings (`WORKFLOW_RECOVERY_PROGRESS_WRITE_INTERVAL_SECONDS` 10, `WORKFLOW_RECOVERY_LEASE_RENEW_INTERVAL_SECONDS` 10, `WORKFLOW_RECOVERY_RETENTION_SECONDS` 604800, `WORKFLOW_RECOVERY_REDIS_URL` optional).
- `enterprise/workflow_recovery_service/redis_url.py`, `validation.py`: URL build and settings validation (password never logged: `bridge._redis_endpoint` host:port only).

### Decisions Already in the Code
- Fail open: bridge returns None and logs a reason without password/URL (`bridge.py:41-128`). Convention for any new log line on Redis failure.
- Flag read once at startup; a change needs restart (`bridge.py:142`). Executor reads the flag per run (`workflow.py:1140`) - two different read times.
- Package API is sync, injected through `WorkflowRecoveryService` instance; backend calls package directly (not through the port) per D20. Port is the other direction.
- Generation held in package memory (`held_executions.py`), not in backend.
- Terminal write policy: status writers re-read the row under lock and refuse to overwrite ABORTED (`fail` :129, `finish` :376, `interrupt`/`mark_authentication_required` via `_is_aborted` :110); `abort` has no such guard.
- Status is written to Postgres by a `WorkflowExecution.update()` (`workflow_execution.py:197`) that writes all columns except `id`/`checkpoints`.
- Time of a write comes from the package (`_now()` in service.py:304), consistent with D4.
- Resume route has no status filter (any status resumes) - story plan note 5 holds.
- Route-level 500 wrapper `except Exception` (workflow_executions.py:344, :451) swallows `ExtendedHTTPException` raised inside the `try` into a 500, unlike `update_workflow_execution_output` (:484 `except ExtendedHTTPException: raise`). An error raised before the `try` (like the 403 at :396) passes through unchanged.
- Existing 16756 flag use: durability `sync` and checkpoint saver follow the same `is_workflow_recovery_enabled()` seam (`workflow.py:1140-1159`).

### Task Statements Checked Against the Code
- "The recovery code of the earlier stories (flag, bridge, port, heartbeat, registry) is not in the repositories yet" (story Context, Constraints): CONTRADICTED for flag, bridge, port (`pod_id` only), heartbeat, settings (present, files above); HOLDS for the registry (`is_execution_live`, 16735): not present.
- "Today no execution has an owner... no Redis state for executions": holds (no record code outside the package).
- "In the repositories, Redis values are JSON strings, Lua through eval, no WATCH/MULTI": unverified for the package here (record_store.py not opened); the backend has no recovery Lua.
- "An execution is started in four ways and the sub-workflow node starts a child on the thread of its parent": holds (workflow_executions.py:308/326/435, sub_workflow_node.py:136).
- "Status of an execution is written in three places for the terminal states": holds (`finish` :393, `fail` :141, `abort` :208).
- "The abort can be written by a pod that does not own the execution, while the owner thread keeps running": holds (route builds a fresh service, no ownership notion).
- "`ABORTED` can win over `FAILED` and `SUCCEEDED`" (plan note 1): holds for `fail`/`finish`; the opposite order is possible too, `abort()` overwrites any status including SUCCEEDED/FAILED.
- Plan note 2 (child uses same writers and run method; root test needed): holds.
- Plan note 3 (`active_sub_execution_id` single, parallel overwrite, abort reaches only last): holds.
- Plan note 4 (client returns bytes; time passed as argument): unverified in backend; package passes `now` itself.
- Plan note 5 (resume route accepts any status, no ownership check): holds.
- Plan note 6 (fakeredis Lua needs extra lib, in neither lock): `fakeredis` not in `pyproject.toml`; existing bridge tests nevertheless import a `FakeRedis` (tests/enterprise/workflow_recovery_service/test_bridge_heartbeat.py, per graph); where it comes from was not checked.
- "Execution ids are new UUIDs" (AC create-ALREADY_EXISTS unreachable via API): holds (`workflow_service.py:338`). Not true for resumes: same id, and for the fallback path the id is minted in `create_workflow_execution`.
- "EPMCDME-16777 write guard writes the marker `recovery_generation`" - column is not in the repo yet (`WorkflowExecution` fields at `workflow_execution.py:157-190` carry `parent_execution_id`, `active_sub_execution_id`; no `recovery_generation` found). "Managed = non-null `recovery_generation`" has no reader in the code; run-order puts 16778/16779 after this task.
- "Pin bump to a published version": task_context overrides it with a git ref of branch 16758 (see Section 5).
- "Evaluation runs are not managed" (D12): the evaluation service reaches the same `_execute_workflow_stream` with a pre-created row (workflow_evaluation_service.py:143-156) and nothing in the code distinguishes it from a normal start.

### Consumers of Changed Contracts
- `finish()` / `fail()` / `abort()` / `interrupt()` / `mark_authentication_required()` (`workflow_execution_service.py`): consumers `workflow.py:1050,1269,1301`, `base_node.py:406,427,945`, `workflow_executions.py:369`, `abort_by_conversation_id` (:231), `_abort_active_sub_execution` (:285-289), `service/workflow_service.py` (abort paths, not read). Tests: `tests/codemie/service/workflow_execution/test_workflow_execution_service.py` (71 matches), `tests/codemie/workflows/test_checkpoint_execution.py`, `tests/codemie/service/workflow_execution/test_startup_recovery.py`.
- `finish_state` (:480): callers listed under Purpose E; tests in the same test file and `tests/codemie/workflows/*`.
- `resume_workflow_execution` route: tests `tests/codemie/rest_api/routers/test_resume_workflow_execution.py` (patches `WorkflowExecutor`, passes `file_names`), `test_workflow_checkpoint_guards.py`, `test_workflow_execution_transitions.py`, `test_workflow_executions.py`; OpenAPI snapshot `tests/codemie/rest_api/router_guards/baselines/openapi.json:84311-84422`.
- OpenAPI baseline for the resume operation lists responses `200` and `422` only (lines 84387-84408); the existing 403/500 `ExtendedHTTPException` responses are not listed, so a 409 raised by `ExtendedHTTPException` follows the same pattern. The guard is `tests/codemie/rest_api/router_guards/test_openapi_snapshot.py:34` (marked `enterprise`, exact-text compare, never rewrites).
- `WorkflowExecutor.__init__` (`workflow.py:330`) and `create_executor` signature (:134): consumers listed under Purpose B; tests patch `WorkflowExecutor`.
- `app.state.workflow_recovery_service` (`bridge.py:143`): only consumer is `detach_workflow_recovery`; tests `tests/codemie/rest_api/test_main_workflow_recovery.py`, `tests/enterprise/workflow_recovery_service/test_bridge*.py`.
- `pyproject.toml:57` pin and `poetry.lock:1702-1733` (see Section 5).

### Architecture and Layers Affected
- Router layer: `rest_api/routers/workflow_executions.py` (start, resume, abort), `routers/utils.py`.
- Core runtime: `workflows/workflow.py` (`WorkflowExecutor`), `workflows/nodes/base_node.py`, `nodes/sub_workflow_node.py`.
- Service layer: `service/workflow_execution/workflow_execution_service.py` (status writers, step completion), `service/workflow_service.py` (row creation).
- Enterprise seam: `src/codemie/enterprise/` (`loader.py`, `workflow_recovery.py`, `workflow_recovery_service/bridge.py`, `port.py`).
- Dependencies/config: `pyproject.toml`, `poetry.lock`. Persistence: Redis via package (no Postgres change per AC).

### Integration Points
- Backend -> package `WorkflowRecoveryService` (sync API, instance only on `app.state`).
- Package -> backend via `BackendRecoveryPort` (`pod_id` only).
- Postgres `workflow_executions` (`parent_execution_id`, `active_sub_execution_id`, `overall_status`).
- Redis: package-owned client (`redis_client.py`), URL from `redis_url.build_redis_url(config)` or `WORKFLOW_RECOVERY_REDIS_URL`.
- Executor threads: Starlette `BackgroundTasks` (background) and a worker thread under `_serve_workflow_stream` (streaming); sub-workflow children run on the parent's thread.

### Patterns and Conventions
- Enterprise code is imported only through `codemie.enterprise.loader` with `HAS_*` guards; package never imports `codemie.*`.
- Failure to reach enterprise features logs and continues (fail open).
- Status writes under `workflow_execution_lock` after `_refresh_workflow_execution()`.
- Routes raise `ExtendedHTTPException(code, message, details, help)`.
- File licence header on new files (Apache, EPAM) - see the files above.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/workflows/langgraph-workflows.md`, `architecture/service-layer-patterns.md`, `development/error-handling.md`, `development/logging-patterns.md`, `testing/testing-patterns.md`, `testing/testing-service-patterns.md`, `testing/testing-api-patterns.md`, `development/configuration-patterns.md`, `quality-gates.md`, `security/dependencies.md` exist; none mention the workflow recovery record (searched guides for "recovery": only `cli-analytics-storage.md`). Not read in full.

### Architectural Decisions
- Recorded in the story (D1-D24), spec of 2026-10-26 sections 6.2, 7.1, 7.2, 9.3 (external, not opened). No ADR in the repo.
- Run-order note: S1 sub-tasks merge into `EPMCDME-16767_workflow-recovery-pod-loss`; enterprise pinned by git ref until one release at the end; harness once for whole S1.

### Derived Conventions
- Convention for "enterprise service handle in request/worker code": none found (other enterprise services use `loader` classes and module-level instances; not checked in detail here).

---

## 4. Testing Landscape

### Existing Coverage
- Bridge: `tests/enterprise/workflow_recovery_service/test_bridge.py`, `test_bridge_heartbeat.py`, `test_heartbeat_real_redis.py`; `tests/codemie/rest_api/test_main_workflow_recovery.py`; `tests/codemie/configs/test_config_workflow_recovery.py`.
- Status writers: `tests/codemie/service/workflow_execution/test_workflow_execution_service.py`, `test_startup_recovery.py`, `test_checkpoint_definition_signal.py`.
- Executor/checkpoint: `tests/codemie/workflows/test_checkpoint_execution.py`, `test_checkpoint_saver.py`, `test_workflow_checkpoint_policy.py`, `test_workflow_resume_input.py`, `test_checkpoint_postgres_concurrency.py`.
- Routes: `tests/codemie/rest_api/routers/test_resume_workflow_execution.py`, `test_workflow_checkpoint_guards.py`, `test_workflow_execution_transitions.py`, `test_workflow_executions.py`, `test_workflow.py`.
- Sub-workflow: tests in `tests/codemie/service/test_workflow_pool.py` and others touching `WorkflowPool` (child create policy); node tests not enumerated.
- OpenAPI: `tests/codemie/rest_api/router_guards/test_openapi_snapshot.py`.

### Testing Framework and Patterns
- pytest; `httpx.AsyncClient(ASGITransport(app))` for routes with `patch(...)` of `WorkflowExecutor` (`test_resume_workflow_execution.py`); `MagicMock` for services.
- Real Redis option: marker `real_redis`, opt-in with `REQUIRE_REAL_REDIS=1`; otherwise skipped (`tests/conftest.py:70-74`). Pattern in `test_heartbeat_real_redis.py`: `redis.Redis.from_url(build_redis_url(cfg))`, `ping()` or `pytest.fail("Redis is unreachable")`, `Config(..., _env_file=None, REDIS_HOST/PORT/PASSWORD/DB from bridge.config)`, per-test uuid suffix for pod ids and keys, `loader.WorkflowRecoveryService(settings, _port(pod_id))` with `port.pod_id` overridden, cleanup in `finally` with `client.delete(...)`, `pytest.mark.asyncio`.
- `pytest.mark.enterprise` for tests that need the real package.
- No `fakeredis` entry in `pyproject.toml`.

### Coverage Gaps
- No tests exist for any record hook (nothing written yet).
- No test found for `finish()` after `fail()` via base_node:406.
- No test found for `abort()` on a SUCCEEDED/FAILED row.
- No test of two-pod ownership through the backend path.

---

## 5. Configuration and Environment

### Environment Variables
- `POD_NAME` (pod id, `port.py:35`), `REDIS_HOST/PORT/PASSWORD/DB`, `WORKFLOW_RECOVERY_REDIS_URL` (optional override), `WORKFLOW_RECOVERY_RETENTION_SECONDS`, `WORKFLOW_RECOVERY_PROGRESS_WRITE_INTERVAL_SECONDS`, `WORKFLOW_RECOVERY_LEASE_RENEW_INTERVAL_SECONDS`, `WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS`, `REQUIRE_REAL_REDIS` (tests). All in `configs/config.py:605-626` except `POD_NAME`/`REQUIRE_REAL_REDIS`.

### Configuration Files
- Pin: `pyproject.toml:57` `codemie-enterprise = {git = "https://gitbud.epam.com/epm-cdme/codemie-enterprise.git", branch = "EPMCDME-16729", optional = true}`; line 58 holds a commented local path variant; extra `enterprise = ["codemie-enterprise"]` line 196; package index at line 213.
- Lock: `poetry.lock:1702-1733` `codemie-enterprise` version `2.3.49`, `[package.source] type="git" reference="EPMCDME-16729" resolved_reference="b381359fd0bd9acc6b63d3c3a52f66d3046e61cc"`. Package branch 16758 declares 2.3.50. Dependencies listed there include `redis = "^5.0.0"`.
- Required lock command per task_context: `uvx --from poetry==2.4.0 poetry lock`.
- Flag: `features:workflowRecovery` via `customer_config.is_feature_enabled` (`configs/customer_config.py:519`).

### Feature Flags and Deployment Concerns
- Flag default off; read at startup for the service, and per run in the executor.
- Open-source edition: `loader.has_enterprise()` false, so the flag function returns False.
- Record retention: set by package at terminal release; no TTL elsewhere.

---

## 6. Risk Indicators

- No module-level handle to `WorkflowRecoveryService` in workflow threads; it lives only on `app.state` (`bridge.py:143`). Speculative: hooks in the executor/status service will need some way to reach it.
- `ExtendedHTTPException` for the 409 raised inside the resume route's `try` (workflow_executions.py:422-461) is rewrapped as 500 by `except Exception`. See Decisions section.
- Resume and start routes create the executor in the same `try`; failure after a claim or create leaves a held generation (the package has `release_interruption` for a failed start; no existing caller).
- `finish()` after `fail()` via `base_node.py:406` can rewrite FAILED to SUCCEEDED; the hook must read the status actually stored (plan note 1).
- `abort()` has no terminal guard and also fires `_abort_active_sub_execution` (single child id only).
- Evaluation runs (`workflow_evaluation_service.py:143-156`) and the executor fallback (`workflow.py:1246-1253`) go through the same stream method as managed starts; no existing discriminator for D12.
- `recovery_generation` column and the writer (16777/16779) do not exist: "managed" has no reader, so the "unmanaged resume" AC (D9) has no backend marker to check.
- Registry / `is_execution_live` (16735) missing: the package lease loop built in 16758 calls the port member, which raises `WorkflowRecoveryNotImplementedError` in `port.py:37-53` (checked: `is_execution_live` is not a member of `BackendRecoveryPort`). Whether the lease loop in the pinned package calls it was not checked.
- Pin is by moving branch name, lock has `resolved_reference` sha: a rebase of EPMCDME-16758 makes the lock stale. 16758 is stacked on 16729 with no KRCI pipeline (run-order blocker).
- Atomicity proof needs real Redis: tests are opt-in by `REQUIRE_REAL_REDIS=1` and skipped otherwise; unit tests with a fake client cannot exercise the package Lua.
- OpenAPI snapshot guard is exact text and marked `enterprise`; it needs the real package installed to run.
- Parallel children share one root; each child has its own service instance and lock, so progress calls for one root arrive on several threads (package throttle lives in `held_executions.py`, not read here).
- Files `src/codemie/workflows/workflow.py` and `workflow_execution_service.py` are large, shared by every workflow run, with many tests (blast radius: `WorkflowState` 235 callers).

---

## 7. Summary for Complexity Assessment

The change touches four layers: router (start, resume, abort in `workflow_executions.py`), runtime (`WorkflowExecutor._execute_workflow_stream`, `on_workflow_start`, `sub_workflow_node.py`), service (the three terminal writers plus `interrupt`/`mark_authentication_required` and `finish_state` in `workflow_execution_service.py`) and the enterprise seam (`bridge.py`, `loader.py`), plus `pyproject.toml` and `poetry.lock`. All four start paths funnel into one method, which is a single place to reach; the writers and the per-step `finish_state` are also single functions. The package API (`create`, `record_progress`, `release_terminal`, `release_interruption`, `manual_resume`) is present on branch 16758 and is sync. No `src/` code outside the bridge holds the service object today.

Novelty is moderate: the pattern (enterprise seam, fail open, `ExtendedHTTPException`) exists; the child-to-root progress and ABORTED-wins ordering have no precedent. Tests for the status writers, executor, resume route and bridge exist and can be extended; the real-Redis pattern exists but is opt-in. The OpenAPI baseline lists only 200/422 for the resume route.

Key risks: no accessor for the service in workflow threads; the 500 wrapper in the resume route; `finish()` overwriting `fail()`; `abort()` without guard; missing `recovery_generation` column and registry; evaluation and fallback starts not distinguishable; lock/pin on a moving branch; Poetry 2.4.0-only lock.

---

## 8. External References

- Story: `/Users/oleg_sotnichenko/codemie-dev/docs/stories/2026-11-03-workflow-recovery-execution-record/children/workflow-recovery-execution-record-backend/story.md` - resolved, read in full. Key facts: AC list (create at start with generation 1 and answer "created"; no record for children; child steps count as root progress; terminal release sets owner null plus retention; abort from non-owner pod clears owner; Redis down = unmanaged with one warning line with execution id and reason, no password or URL; resume of an owned execution = 409 `ExtendedHTTPException` "already owned by a running pod", no run, status unchanged; ALREADY_EXISTS on normal start = no second run, unit test only; flag off / open-source = no `codemie:workflow:recovery:` keys; no callers of handover/claim, no `RECOVERING`/`NEEDS_TRIAGE`, no Postgres writes). Decisions D5, D7 (INTERRUPTED/AUTHENTICATION_REQUIRED: owner cleared, no expiry; manual resume +1 generation, any status), D9, D12, D14, D19, D20, D21, D23.
- Run order: `/Users/oleg_sotnichenko/codemie-dev/docs/fr-20261015-001/run-order.md` - resolved. 16759 is "next"; 16778/16779 (guard, generation at start) and 16735 (registry) follow or are open; sub-task MR into S1 non-draft, merge after approve; one harness for whole S1; enterprise pin by git ref, one release at end.
- Package side: `/Users/oleg_sotnichenko/codemie-dev/codemie-enterprise` on branch `EPMCDME-16758` - resolved; API signatures in Section 2 (Purpose A).
- FR page `https://kb.epam.com/spaces/JBBMAFR/pages/2972487338` and the 2026-10-26 spec: not opened (outside reach; the story is the only source for their content).
