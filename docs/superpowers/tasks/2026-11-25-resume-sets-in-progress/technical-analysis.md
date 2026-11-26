# Technical Research

**Task**: workflow resume execution status
**Generated**: 2026-11-25
**Research path**: filesystem

---

## 1. Original Context

Ticket: EPMCDME-16944.
Task: the workflow resume endpoint `PUT /workflows/{workflow_id}/executions/{execution_id}/resume` (src/codemie/rest_api/routers/workflow_executions.py, resume_workflow_execution ~line 398) returns 200 before the execution leaves Interrupted: the execution is marked In Progress only inside the background task (`WorkflowExecutor.on_workflow_start` in src/codemie/workflows/workflow.py ~1297: `workflow_execution_config.start_progress()` then `workflow_execution_service.resume_states()`). FastAPI runs that sync background task in the threadpool after the response, so under load a client that fetches the execution right after the PUT still sees Interrupted. The UI treats Interrupted as final, stops polling and stays stale (EPMCDME-16944 AC4: "workflows taking longer than 2 seconds after resume continue to update correctly").
Required behaviour: by the time the resume endpoint returns successfully (both stream=false background path and stream=true path), the execution's overall status is In Progress (persisted). Constraints:
- No API contract change (same request/response); not a breaking change.
- Do NOT add a new guard that rejects resume when the execution is not Interrupted.
- Avoid duplicate/conflicting status writes: keep start_progress idempotent or move it so it runs once; keep resume_states behaviour correct (decide whether it moves with it).
- If creating the executor or scheduling fails after the status was set, the execution must not stay stuck In Progress (restore previous status or mark Failed — pick the one consistent with existing error handling).
- Abort between the PUT and the background start must still work.
- Add/adjust unit tests for the endpoint/executor following the repo's testing guides.
Follow the repo's .ai-run/guides (quality gates, git workflow).

Also research: other callers of resume (chat-side resume, SDK/API, A2A, triggers) that go through WorkflowExecutor with resume_execution=True; what start_progress does (fields written, update_date, locks); how abort checks status; how failures inside stream before/after on_workflow_start are handled (does the execution end Failed?); whether the stream=true path (_handle_streaming_execution) runs on_workflow_start synchronously or in a thread.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A — mark a resumed execution In Progress.**
- `WorkflowExecution.start_progress()` — `src/codemie/core/workflow_models/workflow_execution.py:280`. Sets `overall_status = IN_PROGRESS` and calls `self.save()`. No lock, no ABORTED check, no `update_date` touch. `WorkflowExecution` is `BaseModelWithSQLSupport` (`workflow_execution.py:150`); its `save()` (`src/codemie/rest_api/models/base.py:517`) does `session.add(self); commit; refresh` — a full-row write of the in-memory object (sets `date/update_date` only when `date` is empty). Contrast `update()` (`base.py:535`) which bumps `update_date`.
- Only caller: `WorkflowExecutor.on_workflow_start` — `src/codemie/workflows/workflow.py:1293-1297`, branch `resume_execution and execution_id`: `inputs=None`, re-reads the row via `WorkflowService.find_workflow_execution_by_id`, `start_progress()`, then `self.workflow_execution_service.resume_states()`. Tested in `tests/codemie/core/workflow_models/test_workflow_execution.py:207` (`save` called once) and `tests/codemie/workflows/test_workflow_on_start.py:87` (asserts only `inputs is None`).
- `on_workflow_start` is called from `_run_workflow_execution` (`workflow.py:1203`), inside the inner `try` of `_execute_workflow_stream` (~`workflow.py:1100-1125`), reached by both `stream()` and `stream_to_client()` (`workflow.py:1257,1261`).

**Purpose B — close the interrupted step state(s).**
- `WorkflowExecutionService.resume_states()` — `src/codemie/service/workflow_execution/workflow_execution_service.py:290`. Loads all `WorkflowExecutionState` rows for the execution; each with status INTERRUPTED becomes SUCCEEDED (`save()`). No lock, no overall-status check. Referenced in `startup_recovery.py:126-128` docstring: INTERRUPTED children of INTERRUPTED parents are left for `resume_states()`.

**Purpose C — every other overall-status writer (siblings)** in `workflow_execution_service.py`: `fail()` :83, `abort()` :158, `interrupt()` :262, `mark_authentication_required()` ~:300, `finish()` :330. All take `self.workflow_execution_lock` (a per-instance `threading.RLock`, `:66` — not cross-process), call `_refresh_workflow_execution()` (:546), and write with `update(refresh=True)`. `fail/interrupt/finish/mark_authentication_required` skip when the refreshed status is ABORTED (`_is_aborted` :72). `abort()` writes ABORTED unconditionally (no status check), then `_cleanup_inflight_states(ABORTED)` marks IN_PROGRESS/INTERRUPTED step states ABORTED, sends metric, `_abort_active_sub_execution()`.

**Purpose D — abort detection during a run.** `BaseNode._is_execution_aborted()` — `src/codemie/workflows/nodes/base_node.py:755-767` re-reads the row and compares `overall_status == ABORTED`; used after node execution (`:354`) and via `ExecutionAbortedException` handling (`:300-302`, returns `END`). `sub_workflow_node.py:162` checks child ABORTED.

**Other touched code**
- Endpoint `resume_workflow_execution` — `src/codemie/rest_api/routers/workflow_executions.py:392-480`: get workflow, `Ability.can(READ)`, reject AUTONOMOUS (403), `find_workflow_execution_by_id` (no None check), `create_request_summary`, optional `append_user_message_on_resume`, build queues if `stream`, `WorkflowExecutor.create_executor(resume_execution=True, ...)`, then stream → `_handle_streaming_execution(...)`, else `background_tasks.add_task(workflow.stream)` and `BaseResponse(message="Workflow execution has been resumed")`. Any exception in the `try` → `ExtendedHTTPException` 500 "Workflow Error". No status write today.
- `WorkflowExecutor.__init__` (`workflow.py:394-436`) constructs `WorkflowExecutionService`, whose `__init__` does a DB read (`_refresh_workflow_execution`) and `_compute_current_history_index()`. `create_executor` (`workflow.py:141`) calls `parse_execution_config()` and branches to `SupervisorWorkflowExecutor` for AUTONOMOUS (unreachable here, rejected earlier).
- Streaming: `_handle_streaming_execution` / `_serve_workflow_stream` — `src/codemie/rest_api/routers/utils.py:191,229`. `_serve_workflow_stream` is a generator; `run_producer_in_thread_pool(workflow.stream_to_client)` (`utils.py:159`, `producer_executor.submit`) runs only when the StreamingResponse starts iterating, i.e. after the endpoint function has returned. So for stream=true, `on_workflow_start` also runs in a pool thread after the endpoint returns.

### Decisions Already in the Code
- Status of a resumed run is written by the executor at run start, not by the endpoint (`workflow.py:1296`); reason: none found. The create endpoint likewise leaves status to the executor/creation path.
- Convention for overall-status writes: service method + RLock + refresh + `update(refresh=True)` + ABORTED-preservation (`workflow_execution_service.py:83-380`). `start_progress` is the one writer outside this convention (model method, `save()`).
- Failure convention: exceptions inside the run end the execution FAILED via `_handle_task_exception` → `fail()` (`workflow.py:1330-1360`), which preserves ABORTED. Endpoint-level failures surface as 500 with no status change. No "restore previous status" pattern found anywhere.
- Abort is unconditional and has no "not running" guard; resume has no status guard (task forbids adding one).

### Task Statements Checked Against the Code
- "marked In Progress only inside the background task … on_workflow_start ~1297" — holds (`workflow.py:1293-1297`).
- "FastAPI runs that sync background task in the threadpool after the response" — holds for stream=false (`background_tasks.add_task`); for stream=true the work starts in `producer_executor` when the response body is iterated — also after return.
- "keep start_progress idempotent or move it so it runs once" — keeps `on_workflow_start` resume branch in place; its consumers include sub-workflow resume (`sub_workflow_node.py:91-99`, see below), which has no endpoint and relies on that branch.
- "Abort between the PUT and the background start must still work" — today `start_progress()` overwrites ABORTED with IN_PROGRESS (no check), after which `_is_execution_aborted()` reads IN_PROGRESS and the run proceeds; the stated behaviour is not what the code currently guarantees.
- "other callers of resume (chat-side, SDK/API, A2A, triggers)" — searched `resume_execution=True`, `create_executor(`, `WorkflowExecutor` across `src`: only the resume endpoint (`workflow_executions.py:456`) and `SubWorkflowNode._resume_child` (`sub_workflow_node.py:97`). `assistant_service.py:957` / `workflows/utils/utils.py:527` `resume_execution` is the agent-node checkpoint flag passed down from the executor, not a separate entry point. `assistant/execution.py:220` is assistant tool-call resume (unrelated). `workflow_evaluation_service.py:148` and `workflow.py:342` create non-resume executors. No A2A/trigger workflow-resume path found.
- "If creating the executor or scheduling fails … restore previous status or mark Failed — consistent with existing error handling" — existing run-time handling marks FAILED (`fail()`); endpoint-time handling changes nothing. Unverified which the spec picks.

### Consumers of Changed Contracts
- `WorkflowExecution.start_progress` — callers: `workflow.py:1296` only; test `test_workflow_execution.py:207` asserts `save` once.
- `on_workflow_start` resume branch — consumers: resume endpoint (both modes) and `SubWorkflowNode._resume_child` (`sub_workflow_node.py:80-100`, runs `child_executor.stream()` synchronously in the parent's node thread; the child is marked In Progress only via this branch). `SupervisorWorkflowExecutor` (`supervisor_workflow.py`) does not override `on_workflow_start`.
- `resume_states` — caller `workflow.py:1297` only; startup recovery assumes it runs for resumed INTERRUPTED parents.
- `overall_status` readers that care about IN_PROGRESS: `startup_recovery.py:37,90` (IN_PROGRESS treated as stuck at startup), `abort_by_conversation_id` (aborts IN_PROGRESS executions), `BaseNode._is_execution_aborted`, `_auto_delete_execution` (`workflow.py:1365`, terminal only), UI polling.
- Endpoint response contract: OpenAPI baseline guard `tests/codemie/rest_api/router_guards/` (`baselines/openapi.json`).

### Architecture and Layers Affected
- API router: `rest_api/routers/workflow_executions.py` (resume endpoint), `rest_api/routers/utils.py` (streaming).
- Workflow engine: `workflows/workflow.py` (`on_workflow_start`, `_execute_workflow_stream`, `_handle_task_exception`).
- Service: `service/workflow_execution/workflow_execution_service.py`.
- Model/persistence: `core/workflow_models/workflow_execution.py`, `rest_api/models/base.py` (SQL save/update).

### Integration Points
PostgreSQL via SQLModel sessions; `producer_executor` thread pool; Starlette `BackgroundTasks`; ThoughtConsumer persistence; WorkflowMonitoringService metrics (emitted by fail/abort/finish).

### Patterns and Conventions
Status transitions as `WorkflowExecutionService` methods under `workflow_execution_lock` with `_refresh_workflow_execution()` and `_is_aborted()`; `update(refresh=True)`; logging `Overall status for Execution ID: … set to …`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` present. Relevant: `testing/testing-api-patterns.md` (router tests under `tests/codemie/rest_api/routers/`, patch the endpoint module's names; router contract guards vs OpenAPI baseline), `testing/testing-patterns.md`, `testing/testing-service-patterns.md`, `workflows/langgraph-workflows.md`, `quality-gates.md`, `standards/git-workflow.md`.

### Architectural Decisions
No ADR on resume status ownership found. Comments in `workflow.py:1082-1100` document that `stream()`/`stream_to_client()` run in a background thread without inherited contextvars.

### Derived Conventions
See Patterns and Conventions above.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/rest_api/routers/test_workflow_executions.py:1086` — resume via `ASGITransport`/`AsyncClient`, fixtures `mock_workflow_service`, `mock_workflow_executor`, `mock_background_tasks`, `mock_ability`, `mock_authentication`; asserts `create_executor` kwargs.
- `tests/codemie/rest_api/routers/test_resume_workflow_execution.py` — request model `file_names`, router passes file names.
- `tests/codemie/rest_api/routers/test_workflow_executions_headers.py` — calls `resume_workflow_execution` directly with `@patch` stacks.
- `tests/codemie/workflows/test_workflow_on_start.py` — `MagicMock(spec=WorkflowExecutor)` + unbound `WorkflowExecutor.on_workflow_start(executor)`, `@patch("codemie.workflows.workflow.WorkflowService")`.
- `tests/codemie/service/workflow_execution/test_workflow_execution_service.py`, `test_startup_recovery.py`, `tests/codemie/core/workflow_models/test_workflow_execution.py:207`.

### Testing Framework and Patterns
pytest + pytest-asyncio, `unittest.mock` patching at the endpoint module (`codemie.rest_api.routers.workflow_executions.*`), httpx `AsyncClient`.

### Coverage Gaps
No test asserts the overall status after resume returns; none for abort-before-start on resume; none for endpoint failure after create_executor; `test_workflow_on_start.py:87` does not assert `start_progress`/`resume_states` calls; no stream=true resume test found.

---

## 5. Configuration and Environment

### Environment Variables
None specific to resume.

### Configuration Files
None governing this flow.

### Feature Flags and Deployment Concerns
None. Multi-replica deployments: `workflow_execution_lock` is in-process only.

---

## 6. Risk Indicators

- Abort race already present: `start_progress()` (`workflow_execution.py:280`) overwrites ABORTED unconditionally; any status write at endpoint time plus the existing executor write gives two writers, and an abort landing between them is lost unless the later write preserves ABORTED (see Task Statements).
- `start_progress` uses full-row `save()` on an object read earlier; a concurrent `abort()` `update()` can be clobbered (last-writer-wins), and `update_date` is not bumped.
- Keeping the `on_workflow_start` resume branch is required for `SubWorkflowNode._resume_child` (no endpoint in that path) — see Consumers.
- stream=true: work starts only when the response body is iterated; failures there happen after a 200 header and are handled by `_handle_task_exception` → FAILED.
- Failures in `_execute_workflow_stream` before the inner `try` (`_start_thought_consumer_if_enabled`, `_build_graph_config`) are not caught by `_handle_task_exception`; the execution keeps whatever status it had. Speculative: if status is set In Progress at the endpoint, such a failure would leave it In Progress until `startup_recovery` on restart.
- Endpoint failure handling today changes no status; no precedent for "restore previous status".
- `find_workflow_execution_by_id` returns None for unknown ids and the endpoint does not check it (AttributeError → 500 path or earlier).
- OpenAPI baseline guard fails on any response-schema change.

---

## 7. Summary for Complexity Assessment

The change touches the API router (`resume_workflow_execution`), the workflow engine's run-start hook (`WorkflowExecutor.on_workflow_start` resume branch) and the status-writing service/model (`WorkflowExecutionService`, `WorkflowExecution.start_progress`). Today the only In Progress write for a resume is `start_progress()` inside `on_workflow_start`, which runs after the endpoint returns in both modes: stream=false via Starlette background task, stream=true via `producer_executor` started lazily when the StreamingResponse body is iterated. The only other resume entry point is `SubWorkflowNode._resume_child`, which depends on the same branch; no chat/A2A/trigger/SDK workflow-resume path exists.

There is no novel pattern: sibling status writers (`fail`, `interrupt`, `finish`, `abort`) in `workflow_execution_service.py` share one convention (RLock, refresh, ABORTED-preservation, `update(refresh=True)`); `start_progress` is the outlier (model `save()`, no ABORTED check), which already lets an abort between PUT and run start be overwritten. Run-time failures end FAILED through `_handle_task_exception` → `fail()`; endpoint-time failures return 500 with no status change.

Tests exist at both the router (`test_workflow_executions.py`, `test_resume_workflow_execution.py`, `test_workflow_executions_headers.py`) and executor (`test_workflow_on_start.py`) levels with established mock fixtures, but none assert status after resume, abort-before-start, or rollback after endpoint failure. Key risks: abort/start race, two status writers, sub-workflow resume consumer, and the OpenAPI baseline guard.

---

## 8. External References

None named by the task.
