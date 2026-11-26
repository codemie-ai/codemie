# Resume Persists IN_PROGRESS Before Returning — Implementation Plan

**Goal:** When `PUT /workflows/{workflow_id}/executions/{execution_id}/resume` returns successfully (stream=false and stream=true), the execution's `overall_status` is already persisted as IN_PROGRESS.

**Architecture:** Add an ABORTED-preserving `start_progress()` / `revert_progress()` pair to `WorkflowExecutionService`, following the sibling writers (`interrupt`, `fail`). The endpoint calls it synchronously after `create_executor` and before it schedules work. `on_workflow_start` calls the same idempotent writer, so sub-workflow resume keeps working. The model's unconditional `WorkflowExecution.start_progress()` is removed.

**Tech Stack:** Python, FastAPI, SQLModel, pytest + unittest.mock.

**Requirements source:** inline (ticket EPMCDME-16944, backend part). Research: `technical-analysis.md` in this directory.

Commit per task using the repository's existing convention.

## Acceptance criteria

- [ ] After a successful resume PUT with stream=false, the persisted `overall_status` is IN_PROGRESS before the response is returned.
- [ ] The same holds for stream=true.
- [ ] Request, response and the OpenAPI baseline are unchanged.
- [ ] Resume is not rejected when the execution is in a non-INTERRUPTED status (no new guard).
- [ ] An abort that lands between the PUT and the background run start stays ABORTED, and the run ends at the first node's abort check.
- [ ] If the endpoint fails after setting IN_PROGRESS, the previous status is restored (an ABORTED status is not overwritten) and the endpoint returns 500.
- [ ] A resumed run that fails before the graph starts (thought consumer start, graph config build) ends FAILED, not stuck IN_PROGRESS.
- [ ] `SubWorkflowNode._resume_child` still marks the child IN_PROGRESS through `on_workflow_start`.

## Assumptions (caller decisions, approved at the plan gate)

1. The status writer lives on `WorkflowExecutionService` and uses the sibling convention: RLock, `_refresh_workflow_execution()`, `_is_aborted()`, `update(refresh=True)`. Both the endpoint and `on_workflow_start` call it.
2. `resume_states()` stays in `on_workflow_start`. It is idempotent, and nothing requires moving it.
3. If the endpoint fails after setting IN_PROGRESS, it restores the previous status in the existing `except` block. It never overwrites ABORTED.
4. Early failures in `_execute_workflow_stream` are routed to the existing `_handle_task_exception` → `fail()` path.
5. Handling of an unknown execution id is out of scope and stays as it is.
6. The status is written after `create_executor` returns. So a failure inside `create_executor` happens before any write and needs no rollback, and `workflow.workflow_execution_service` is the service instance that does the write.

## Global Constraints

- No API contract change. The OpenAPI baseline under `tests/codemie/rest_api/router_guards/` must stay green without regeneration.
- No new status guard on resume.
- Test patterns follow `.ai-run/guides/testing/testing-api-patterns.md` and `testing-service-patterns.md`, and reuse the existing fixtures.

## Review Focus

1. Abort lands after the endpoint write but before `on_workflow_start`: the second `start_progress()` must keep ABORTED (Task 2 test).
2. `start_progress()` runs twice on the same execution (endpoint, then executor): the second call is a no-op (Task 1 test).
3. The endpoint fails while the execution is already IN_PROGRESS (a double resume): `revert_progress` must not write anything (Task 1 test).
4. Abort lands between the endpoint write and the endpoint failure: `revert_progress` keeps ABORTED (Task 1 test).
5. stream=true: the write happens before `_handle_streaming_execution` returns its response, not when the body is iterated (Task 3 test).

---

### Task 1: Service `start_progress` / `revert_progress`

**Files:** Modify `src/codemie/service/workflow_execution/workflow_execution_service.py` (add next to `interrupt`, :262-288). Test `tests/codemie/service/workflow_execution/test_workflow_execution_service.py` (new `TestStartProgress` and `TestRevertProgress` classes that use the existing `service` fixture).

**Interfaces — produces:**
- `start_progress(self) -> WorkflowExecutionStatusEnum | None`
  - Under `workflow_execution_lock`, refreshes the execution.
  - Returns None without writing when the execution is not found or `_is_aborted("start_progress")`.
  - When the status is already IN_PROGRESS, returns IN_PROGRESS without writing.
  - Otherwise records the previous status, sets IN_PROGRESS, calls `update(refresh=True)`, logs `Overall status for Execution ID: … set to IN_PROGRESS`, and returns the previous status.
- `revert_progress(self, previous_status: WorkflowExecutionStatusEnum | None) -> None`
  - Does nothing when `previous_status` is None or IN_PROGRESS.
  - Otherwise, under the lock: refreshes, and writes `previous_status` with `update(refresh=True)` only when the current status is still IN_PROGRESS. This leaves ABORTED and any other transition untouched.

Test-first: yes — failing tests for `start_progress` and `revert_progress`:
- `start_progress`:
  - INTERRUPTED becomes IN_PROGRESS with `update` called once, and the call returns INTERRUPTED.
  - ABORTED stays ABORTED, `update` is not called, and the call returns None.
  - IN_PROGRESS stays IN_PROGRESS with no `update`.
- `revert_progress(INTERRUPTED)`:
  - Writes INTERRUPTED when the current status is IN_PROGRESS.
  - Writes nothing when the current status is ABORTED.
- `revert_progress(None)` and `revert_progress(IN_PROGRESS)` write nothing.

- [ ] Write the tests, then run `pytest tests/codemie/service/workflow_execution/test_workflow_execution_service.py -k "StartProgress or RevertProgress" -v`. Expected: FAIL (AttributeError).
- [ ] Implement both methods and re-run. Expected: PASS.

### Task 2: Send the `on_workflow_start` resume branch through the service; remove the model writer

**Files:**
- Modify `src/codemie/workflows/workflow.py:1293-1297`.
- Modify `src/codemie/core/workflow_models/workflow_execution.py:280` (delete `start_progress`; it has no other caller).
- Test `tests/codemie/workflows/test_workflow_on_start.py` (next to the case at :87).
- Delete the now-orphaned model test at `tests/codemie/core/workflow_models/test_workflow_execution.py:207`.

**Interfaces — consumes:** `WorkflowExecutionService.start_progress()` from Task 1.

**Change:** In the resume branch, call `self.workflow_execution_service.start_progress()` first. Then re-read `self.workflow_execution_config` with `WorkflowService.find_workflow_execution_by_id`, so the config object reflects the persisted status. Then call `resume_states()`. Do not short-circuit when the execution is ABORTED: `BaseNode` already checks for abort before the first node (`base_node.py:340`) and ends the run.

Test-first: yes — failing test: with `resume_execution=True`, `on_workflow_start` calls `executor.workflow_execution_service.start_progress` once and then `resume_states` once, and never calls a `start_progress` on the object returned by `find_workflow_execution_by_id`.

- [ ] Write the test and run `pytest tests/codemie/workflows/test_workflow_on_start.py -v`. Expected: FAIL.
- [ ] Apply the change, delete the model method and its test, and re-run the test together with `pytest tests/codemie/core/workflow_models/test_workflow_execution.py -v`. Expected: PASS.

### Task 3: Endpoint sets IN_PROGRESS before it returns; reverts on failure

**Files:** Modify `src/codemie/rest_api/routers/workflow_executions.py:439-479`. Test `tests/codemie/rest_api/routers/test_resume_workflow_execution.py`, using the fixtures from `test_workflow_executions.py:1086` (`mock_workflow_service`, `mock_workflow_executor`, `mock_background_tasks`, `mock_ability`, `mock_authentication`).

**Interfaces — consumes:** `start_progress()` / `revert_progress()` from Task 1, reached through `workflow.workflow_execution_service`.

**Change:**
- Initialise `previous_status = None` and `workflow = None` before the `try`.
- Immediately after `create_executor` returns, set `previous_status = workflow.workflow_execution_service.start_progress()`. This happens before both the `stream` branch and `background_tasks.add_task`.
- In the `except` block, before raising the existing 500, call `workflow.workflow_execution_service.revert_progress(previous_status)` when `workflow` is set. Wrap that call so a failure in it is logged and does not mask the original error.
- Response body and status codes are unchanged.

Test-first: yes — failing tests:
- (a) stream=false: `start_progress` is called before `add_task`. Assert this with a shared parent mock's `mock_calls` order. The response is unchanged.
- (b) stream=true: `start_progress` is called before `_handle_streaming_execution` (patched at the endpoint module).
- (c) `add_task` raises: the endpoint returns 500, and `revert_progress` is called with the value `start_progress` returned.
- (d) `create_executor` raises: the endpoint returns 500, and neither `start_progress` nor `revert_progress` is called.

- [ ] Write the tests and run `pytest tests/codemie/rest_api/routers/test_resume_workflow_execution.py -v`. Expected: FAIL.
- [ ] Implement, then re-run that file together with `tests/codemie/rest_api/routers/test_workflow_executions.py`, `test_workflow_executions_headers.py` and `tests/codemie/rest_api/router_guards/`. Expected: PASS, with the OpenAPI baseline unchanged.

### Task 4: Early failures in `_execute_workflow_stream` end FAILED

**Files:** Modify `src/codemie/workflows/workflow.py:1101-1105`. Test `tests/codemie/workflows/test_workflow_current_user_context.py` (it already drives `_execute_workflow_stream`; reuse its executor setup).

**Change:** Before the inner `try`, initialise `consumer_future = None`, `chunks_collector = []` and `workflow_succeeded = False`. Move `_start_thought_consumer_if_enabled(...)` and `_build_graph_config()` inside the inner `try`. Their exceptions then reach `_handle_task_exception` → `fail()`, which preserves ABORTED. The `finally` block is unchanged; `_drain_thought_consumer(None)` is already a no-op.

Test-first: yes — failing tests:
- With `_build_graph_config` patched to raise, `_execute_workflow_stream` calls `_handle_task_exception` once, does not call `workflow_execution_service.finish`, and does not propagate the exception.
- The same holds with `_start_thought_consumer_if_enabled` patched to raise.

- [ ] Write the tests and run `pytest tests/codemie/workflows/test_workflow_current_user_context.py -v`. Expected: FAIL (the exception propagates).
- [ ] Move the calls and re-run. Expected: PASS.
