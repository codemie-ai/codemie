# Technical Research

**Task**: workflow execution registry pod capacity enterprise port
**Generated**: 2026-11-12
**Research path**: codegraph

---

## 1. Original Context

Implement EPMCDME-16735 — the approved story at /Users/oleg_sotnichenko/codemie-dev/codemie/docs/superpowers/tasks/2026-11-12-epmcdme-16735-active-executions-registry/story.md (read it fully; it is the requirements: registry of active workflow executions per pod and pod capacity, plus backend port member `is_execution_live(execution_id) -> bool`). User additions: the branch EPMCDME-16735 is cut from origin/EPMCDME-16767_workflow-recovery-pod-loss (S1 integration branch), which already contains merged prerequisite work: EPMCDME-16725 (flag, bridge, settings, port pod_id, lifespan), EPMCDME-16730 (heartbeat backend), EPMCDME-16720 (statuses), EPMCDME-16756 (checkpoint). EPMCDME-16759 (recovery record backend, !4834) is NOT yet merged. The enterprise package's lease loop (codemie-enterprise branch EPMCDME-16758, at /Users/oleg_sotnichenko/codemie-dev/codemie-enterprise, currently checked out) already calls `is_execution_live`; its contract must not change. The `is_execution_live` member goes into the package's port Protocol in a separate small codemie-enterprise MR from branch EPMCDME-16758; codemie pins codemie-enterprise temporarily to that new branch by git ref. A previous analysis written 2026-11-03 sits at run_dir/technical-analysis.md — it predates the S1 merges and states the port/setting/bridge are absent; OVERWRITE it with a fresh analysis of the current checkout. Also check in /Users/oleg_sotnichenko/codemie-dev/codemie-enterprise (filesystem read): the port Protocol definition, how the lease loop calls is_execution_live, and how codemie pins codemie-enterprise in pyproject.toml.

---

## 2. Codebase Findings

Checkouts read: `codemie` on branch `EPMCDME-16735`, `codemie-enterprise` on branch `EPMCDME-16758` (from `.git/HEAD`).

### Existing Implementations

**Purpose A — know which executions run in this pod now and how many (registry + count).**
- None found for workflow executions. Searched: registry/active/running/capacity/semaphore/Lock near executor, launch paths, `workflow_recovery_service/`. The DB status `IN_PROGRESS` (`WorkflowExecution.overall_status`, `core/workflow_models/workflow_execution.py:162`) is cluster-wide, has no pod field.
- Sibling, same shape, other domain: `ToolRunGate` `src/codemie/service/script_tool_calls/concurrency.py:56` — process-wide limit of script tool calls; `threading.BoundedSemaphore` + `threading.Lock`, `running`/`limit` properties (:83-90), documents that a hung call keeps its place (`max_hold_seconds` escape). Consumers: script tool call path only.
- Sibling: `Inspector.reserve` `src/codemie/hosted_apps_validator/server.py:207-216` — reserve-a-slot under a lock, refuse when `occupied() >= capacity`, expiry-based reclaim. Async (`asyncio` lock), separate process.
- Package side (not this repo): `HeldExecutions` (`codemie_enterprise/workflow_recovery/held_executions.py`, used `service.py:60`, `lease_loop.py:60`) — set of executions whose lease this pod holds. Different set from "runs alive in this process"; the lease loop intersects the two via `is_execution_live`.

**Purpose B — answer "is this execution live here" to the package (`is_execution_live`).**
- Backend port `BackendRecoveryPort` `src/codemie/enterprise/workflow_recovery_service/port.py:27-53`: members `pod_id` (real, :34), `has_local_capacity` (raises `WorkflowRecoveryNotImplementedError`, :37-38), `is_draining`, 4 async stubs. **No `is_execution_live` member at all.**
- Package Protocol `codemie_enterprise/workflow_recovery/models.py:90-113` (`@runtime_checkable`): already declares `is_execution_live(self, execution_id: str) -> bool` at :108 in the working tree of `EPMCDME-16758`, docstring: "The lease worker thread calls it, so it must be thread-safe, non-blocking and do no I/O." Package version `2.3.50` (`codemie-enterprise/pyproject.toml:3`).
- Caller `LeaseLoop._is_live` `codemie_enterprise/workflow_recovery/lease_loop.py:68-76`: `bool(self._port.is_execution_live(execution_id))`; any exception (incl. `AttributeError` for a missing member) → "not live", warns once. Runs on daemon thread `workflow-recovery-lease` (:95), once per `lease_renew_interval`.

**Purpose C — whether the pod can take one more (`has_local_capacity`) and limit.**
- Setting `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD: LenientInt = 5` `src/codemie/configs/config.py:614`; validated positive int `workflow_recovery_service/validation.py:32,57`; passed to package `max_concurrent_executions_per_pod` `bridge.py:57` (package `config.py:54`, `ge=1`). Nothing in the package calls `has_local_capacity` yet (grep over package `src/`).
- Nearby, different meaning: `THREAD_POOL_MAX_WORKERS = 20` (`config.py:514`) sizes `producer_executor` (`rest_api/routers/utils.py:44`).

**Purpose D — one warning when `WORKERS > 1`.**
- `WORKERS: int = 1` `config.py:719`; only reader `rest_api/main.py:1993` (`uvicorn.run(..., workers=config.WORKERS)`). Startup hook site: `main.py:1347-1351` (`_warm_customer_config` then `attach_workflow_recovery`).

**Other touched code — the run method and every launch path.**
- `WorkflowExecutor._execute_workflow_stream` `src/codemie/workflows/workflow.py:967-1062`. Structure: set-up at :983-1015 (`set_current_user`, `set_current_workflow_id`, `set_logging_info`, `set_llm_context`, `publish_origin`) is **outside any try**; outer `try/finally` :1023-1062 (resets contextvars); :1034-1035 (`ThoughtConsumer` start, `_build_graph_config`) are in the outer try but before the inner one; inner `try/except/finally` :1038-1055 — success, `InterruptedException` → `_handle_interrupt`, `Exception` → `_handle_task_exception`; inner finally closes queue, `_drain_thought_consumer` (:1070-1076, `result(timeout=30)`), `finish()`, auto-delete, `VirtualAssistantService.delete_by_execution_id`.
- Entry points: `stream()` :1200 and `stream_to_client()` :1204, both call the method. `SupervisorWorkflowExecutor` (`workflows/supervisor_workflow.py:36`) subclasses and does not override `stream`.
- Launch sites (all `create_executor`, `workflow.py:134-207`):
  - normal start streaming `rest_api/routers/workflow_executions.py:308-323` → `_handle_streaming_execution` → `_serve_workflow_stream` (`utils.py:229`), which submits `stream_to_client` to `producer_executor` at `utils.py:246` inside a generator (lazy: runs only when the body is read).
  - normal start background `workflow_executions.py:326-341` (`background_tasks.add_task(stream)`).
  - resume `workflow_executions.py:380-449`: streaming :447, background :449. No check for an already running execution.
  - evaluation `service/workflow_evaluation_service.py:148-156` — `executor.stream()` per dataset item inside Langfuse `run_experiment(max_concurrency=...)` (:166).
  - sub-workflow child `workflows/nodes/sub_workflow_node.py:91-99` (resume child) and :125-136 (new child) — `child_executor.stream()` on the parent's thread.
  - `workflow.py:292-297` (`validate_workflow`) creates an executor and calls only `_init_workflow()` — no run.

### Decisions Already in the Code
- Child runs re-enter the run method on the parent thread; the code already treats this explicitly: `publish_origin`/`reset_origin(token)` restore instead of clear "because a sub-workflow re-enters this method on the parent's thread" (`workflow.py:1011-1015`). Contrast: `set_current_workflow_id` is cleared to `None` on exit (:1061) — a child exit clears the parent's value.
- Executor has no parent link: `__init__` (`workflow.py:330-374`) and `create_executor` carry no `parent_execution_id`. The link exists only on the DB row (`WorkflowExecution.parent_execution_id`, `workflow_execution.py:185`), set at `sub_workflow_node.py:119`. Stored form: DB column, read direction child→parent; in-process signal at run start: none besides the contextvars above.
- Recovery start-up reads the flag once: `attach_workflow_recovery` `bridge.py:141-145` ("A flag change needs a restart"). But the run method reads it per run: `workflow.py:1141` → `is_workflow_recovery_enabled()` (`enterprise/workflow_recovery.py:20-27`), which calls `customer_config.is_feature_enabled("workflowRecovery")` each time, no cache.
- Bridge fails open: every start failure logs and returns `None` (`bridge.py:83-128`); port is built fresh at `bridge.py:109`.
- Port stub convention: unimplemented members raise `WorkflowRecoveryNotImplementedError` (`port.py:23,31-32`).
- Package boundary: package never imports `codemie.*`; Protocol is `runtime_checkable` but package `src/` never does `isinstance(port, RecoveryBackendPort)` — a backend port missing a member does not fail start-up.

### Task Statements Checked Against the Code
- "Branch contains 16725 flag, bridge, settings, port pod_id, lifespan" — **holds** (`port.py:34`, `bridge.py`, `config.py:604-624`, `main.py:1199,1351`).
- Story Constraint "flag, port and setting are not in the repository yet" — **contradicted** (same citations).
- "Lease loop already calls `is_execution_live`; contract must not change" — **holds** (`lease_loop.py:68-76`); contract = sync, returns bool, exceptions mean not live.
- "`is_execution_live` goes into the Protocol in a separate enterprise MR from EPMCDME-16758" — the member is **already present** in the working tree of `EPMCDME-16758` (`models.py:108`, tests `tests/workflow_recovery/test_models.py:29,50-60`); whether it is committed/pushed is **unverified** (no git query run); `git -C codemie-enterprise log/status` settles it.
- "codemie pins codemie-enterprise by git ref" — **holds**, currently branch `EPMCDME-16729` (`pyproject.toml:57`), lock `2.3.49`, `resolved_reference b381359f…` (`poetry.lock:1702-1733`); path-dependency alternative commented at `pyproject.toml:58`.
- Story context "all launches end in one run method" — **holds** (`_execute_workflow_stream`, five sites above).
- Story context "error in set-up at top of run method skips its final finally" — **holds** for :983-1015 (outside both try blocks).
- Story D10 "flag read at start-up, cannot change while running" — **holds for the bridge**, **contradicted for the run path**: `workflow.py:1141` reads live customer config per run. Whether customer config changes at runtime is unverified ("dynamic configuration", `main.py:1347`).
- Story D17 "child has `parent_execution_id`" — **holds for the DB row only**; the child executor object has no such attribute.
- "Heartbeat has no capacity field" — **holds**; only capacity mention in package is `config.py:54` and `models.py:102`.
- Story context "producer pool allows 20 threads" — **holds** (`config.py:514`, `utils.py:44`).

### Consumers of Changed Contracts
- `BackendRecoveryPort.has_local_capacity`: package — none calls it yet; backend test `tests/enterprise/workflow_recovery_service/test_port.py:32-37` asserts it raises.
- `BackendRecoveryPort` (new member `is_execution_live`): `bridge.py:109` (constructs); package `LeaseLoop._is_live` (`lease_loop.py:70`); `test_port.py`, `tests/enterprise/workflow_recovery_service/test_bridge.py` (instantiates).
- `_execute_workflow_stream` / `stream` / `stream_to_client`: five launch sites above; tests `tests/codemie/workflows/test_workflow_current_user_context.py`, `test_auto_delete_execution.py`, `test_checkpoint_execution.py`, `tests/codemie/workflows/nodes/test_sub_workflow_node.py`, `tests/codemie/rest_api/routers/test_workflow_executions*.py`, `tests/codemie/service/test_workflow_evaluation_service.py`.
- `pyproject.toml` enterprise pin: `poetry.lock` entry; docker/CI build resolve the git ref.

### Architecture and Layers Affected
- Workflow engine: `workflows/workflow.py` (run method), `workflows/nodes/sub_workflow_node.py` (child runs).
- Enterprise bridge layer: `enterprise/workflow_recovery_service/port.py`, `bridge.py`.
- App lifecycle: `rest_api/main.py` lifespan.
- Config: `configs/config.py`.
- External package: `codemie_enterprise/workflow_recovery/models.py` (Protocol).

### Integration Points
- Package ↔ backend only through `RecoveryBackendPort`; package threads (lease loop) call sync members from a non-request thread.
- Launch threads: FastAPI BackgroundTasks (threadpool), `producer_executor` (20), Langfuse `run_experiment` workers.

### Patterns and Conventions
- Thread-safe in-process counters use `threading.Lock`/`BoundedSemaphore` (`concurrency.py:76-77`, `WorkflowPool._pool_lock` `service/workflow_pool.py:74`).
- Module-level singletons (`workflow_pool`, `WorkflowPool.__new__` `workflow_pool.py:43-46`).
- Logs name settings, never values (`validation.py:15`, `bridge.py:112`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
No guide in `.ai-run/guides/` covers workflow recovery, the registry or the run method's lifecycle. Workflow guide: `.ai-run/guides/workflows/langgraph-workflows.md` (general).

### Architectural Decisions
Recorded in story D1-D18 and code comments cited above (`bridge.py:142`, `workflow.py:1011-1014`, `models.py:109-112`).

### Derived Conventions
Port stubs raise a named `NotImplementedError` subclass; the bridge fails open; the package treats a raising port member as "not live".

---

## 4. Testing Landscape

### Existing Coverage
- Port: `tests/enterprise/workflow_recovery_service/test_port.py` (pod_id, stubs raise). Bridge: `test_bridge.py`, `test_bridge_heartbeat.py`, `test_heartbeat_real_redis.py`, `test_validation.py`.
- Run method: `tests/codemie/workflows/test_workflow_current_user_context.py`, `test_auto_delete_execution.py`, `test_checkpoint_execution.py` (patches `is_workflow_recovery_enabled`).
- Launch paths: `tests/codemie/rest_api/routers/test_workflow_executions.py` (executor mocked), `test_workflow_executions_headers.py`, `test_workflow_executions_delete_on_completion.py`; evaluation `tests/codemie/service/test_workflow_evaluation_service.py`; sub-workflow `tests/codemie/workflows/nodes/test_sub_workflow_node.py`.
- Package: `tests/workflow_recovery/test_models.py`, `test_lease_loop.py` (port double with configurable `is_execution_live`).

### Testing Framework and Patterns
pytest + pytest-asyncio; `monkeypatch`/`unittest.mock.patch` on `codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled`.

### Coverage Gaps
No test of concurrent counting in the workflow area; no test of a failure in the set-up block of the run method; router tests mock the executor, so no launch test exercises the real run method end to end.

---

## 5. Configuration and Environment

### Environment Variables
`WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD` (5), `WORKERS` (1), `THREAD_POOL_MAX_WORKERS` (20), `POD_NAME` (port `pod_id`), recovery settings `config.py:604-624`.

### Configuration Files
`codemie/pyproject.toml:57` (enterprise git pin), `poetry.lock:1702-1733`, `codemie-enterprise/pyproject.toml:3` (version 2.3.50).

### Feature Flags and Deployment Concerns
Customer config `features:workflowRecovery` (`enterprise/workflow_recovery.py:27`), also requires enterprise installed (`loader.has_enterprise()`). Shipped image runs one server process (story; `WORKERS` default 1).

---

## 6. Risk Indicators

- Set-up block `workflow.py:983-1015` is outside every try/finally; see Decisions / Task Statements.
- Child runs call the same run method on the parent thread and carry no in-process parent marker (`sub_workflow_node.py:99,136`; executor `__init__` :330-374).
- Flag is read live per run (`workflow.py:1141`) while the bridge reads it once (`bridge.py:143`) — the two can disagree if customer config changes at runtime (Task Statements, D10).
- `test_port.py:32-37` asserts `has_local_capacity` raises — existing test contradicts the story's new behaviour.
- Package lease loop swallows any exception from `is_execution_live` as "not live" (`lease_loop.py:71-76`): a backend bug there silently stops lease renewal after one warning.
- Pin currently `EPMCDME-16729`, lock `2.3.49`; enterprise working tree already `2.3.50` with the Protocol member — commit/push state unverified.
- Streaming launch is lazy (`utils.py:246` inside a generator); 30-second consumer drain sits inside the run method (`workflow.py:1048,1074`) — story plan note.
- Speculative: lookup is called from the package lease thread while launches mutate state on request/pool threads; the Protocol docstring requires thread-safe, non-blocking, no I/O.
- Speculative: EPMCDME-16759 (!4834) not merged; if it also edits `port.py`, the two branches touch the same class.

---

## 7. Summary for Complexity Assessment

Layers touched: workflow engine (`workflows/workflow.py` run method, `nodes/sub_workflow_node.py` child runs), enterprise bridge (`workflow_recovery_service/port.py`, possibly `bridge.py`), app lifespan (`rest_api/main.py`), config, plus a one-member change in `codemie-enterprise` and the pin in `pyproject.toml`/`poetry.lock`. The prerequisite S1 work is present: flag helper, bridge, settings including `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD`, and a port with `pod_id` real and `has_local_capacity` stubbed. The port has no `is_execution_live`; the package Protocol in the `EPMCDME-16758` working tree already declares it and the lease loop already calls it, treating any exception as "not live".

Novelty: no registry of running workflow executions exists. Closest in-process patterns are `ToolRunGate` (lock + semaphore, running/limit) and `Inspector.reserve` (atomic reserve with refusal at capacity). All five launch paths converge on `_execute_workflow_stream`, but its set-up block is outside any try/finally, sub-workflow children re-enter it on the parent thread with no in-process parent marker, and the flag is read per run from live customer config.

Test posture: port, bridge and run-method behaviour have unit tests; router tests mock the executor; there are no concurrency tests in this area and one existing test (`test_port.py:32-37`) asserts the stub behaviour the story replaces. Key risks: leak-safe release on the set-up error path, child-run exclusion, thread safety for the lease thread, and the cross-repo pin sequencing with the unmerged EPMCDME-16759.

---

## 8. External References

- `/Users/oleg_sotnichenko/codemie-dev/codemie/docs/superpowers/tasks/2026-11-12-epmcdme-16735-active-executions-registry/story.md` — resolved. Requirements R2, R3; ACs for counting (5 launch kinds counted, children not counted, duplicate run of one id counted twice, id live while any run live), leaving the registry on every exit incl. set-up failure, idempotent removal, 50-thread stress (exact 0, never negative/above 50), lookup, `has_local_capacity` = `count < limit` (strict), reserve/convert/release atomic and idempotent, one warning when flag on and `WORKERS > 1`, nothing written to Redis, flag off = no entries and no new log lines. Decisions D3 (hung thread keeps entry), D5 (limit never rejects normal starts/resumes), D12 (memory only), D14 (reserve API, not called by any launch path), D16 (port member + package release), D17 (children not counted).
- `/Users/oleg_sotnichenko/codemie-dev/codemie-enterprise/src/codemie_enterprise/workflow_recovery/models.py:90-113` — resolved. `RecoveryBackendPort` (`@runtime_checkable Protocol`) members: async `list_recovery_candidates(limit)`, `mark_execution_recovering(execution_id, reason)`, `mark_execution_triage(execution_id, reason)`, `resume_locally(execution_id, generation)`; sync `has_local_capacity() -> bool`, `pod_id() -> str`, `is_draining() -> bool`, `is_execution_live(execution_id: str) -> bool` ("must be thread-safe, non-blocking and do no I/O").
- `/Users/oleg_sotnichenko/codemie-dev/codemie-enterprise/src/codemie_enterprise/workflow_recovery/lease_loop.py:56-76` — resolved. Per pass: `pod_id()`, then for each held `(execution_id, generation)` call `is_execution_live`; renew only when true; any exception → False with one warning `"is_execution_live is not usable (%s); executions count as not live"`.
- `/Users/oleg_sotnichenko/codemie-dev/codemie/pyproject.toml:57` — resolved: `codemie-enterprise = {git = "https://gitbud.epam.com/epm-cdme/codemie-enterprise.git", branch = "EPMCDME-16729", optional = true}`; extra `enterprise` at :196.
- FR page / spec attachment (kb.epam.com) — not opened (outside reach); story restates sections 8.2, 8.5, 10, 11.1, 18.7.
