# Preserve generate() success status Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `LangGraphAgent.generate()` and `invoke_with_a2a_output()` must stop reporting a failed graph/LLM invocation as successful; background tasks and the assistant health check must observe the real `success` status.

**Architecture:** `_invoke_agent()` already catches graph/LLM exceptions internally and returns `GenerationResult(success=False, generated=<error text>)` without raising (except `MCPAuthenticationRequiredException`). `generate()` and `invoke_with_a2a_output()` currently discard `.success` on this non-raising path. Fix both to thread `response.success` through, mirroring the existing `invoke_task()` → `TaskResult.from_agent_response()` pattern. Then make `AssistantHealthCheckService` observe the same field.

**Tech Stack:** Python, pytest/pytest-mock, pydantic (`GenerationResult`).

**Requirements source:** inline (no spec file) — see Acceptance criteria below.

**Branch:** `EPMCDME-15545_failed_assistant_runs_are_reported_successful` (already checked out). Commit per task using the repository's existing convention.

## Global Constraints

- Do not change `_invoke_agent()`'s catch-and-return-False contract (`src/codemie/agents/langgraph_agent.py:1038-1058`) — it must keep returning `GenerationResult(success=False)` rather than raising, except for `MCPAuthenticationRequiredException`.
- No new failure test may mock `_invoke_agent()` directly to simulate a graph failure — mock `_stream_graph` (or deeper), since `_invoke_agent()` already swallows the exception; mocking it directly would not exercise the regression.
- Never clear or alter `generated`/`final_output` text to silence `GenerationResult`'s `warn_inconsistencies` validator — `success=False` with non-empty text is the intended, required combination.
- Out of scope: `agentError` classification, scheduler changes, retry/timeout policy, the streaming UI-chat path.

---

## Acceptance criteria

- [ ] `generate()` returns `success=False` (not hardcoded `True`) when `_invoke_agent()`'s response has `success=False`.
- [ ] `generate()` still returns `success=True` for a successful run (regression guardrail).
- [ ] When `background_task_id` is set and the run fails, the background task is marked `BackgroundTaskStatus.FAILED` (not `COMPLETED`), with the user-facing error text retained as `final_output`.
- [ ] `invoke_with_a2a_output()` returns `is_task_complete=False` when the invocation fails, and still returns `is_task_complete=True` on success.
- [ ] `AssistantHealthCheckService._test_assistant_execution()` reports failure (returns the `False` tuple with a populated `AssistantHealthCheckError`) when `agent.generate()` returns `success=False`.
- [ ] `_invoke_agent()`'s existing non-raising contract is unchanged.

---

### Task 1: `generate()` preserves `response.success` on the sync return path

**Files:**
- Modify: `src/codemie/agents/langgraph_agent.py:723-728`
- Test: `tests/codemie/service/assistant/test_langgraph_assistant.py`

**Interfaces:**
- Consumes: `self._invoke_agent(inputs) -> GenerationResult` (existing, unchanged), `self._build_generation_result(generated, *, success, ...)` (existing).

Change the final `return self._build_generation_result(output, success=True, ...)` to pass `success=response.success` instead of the literal `True` — mirrors `invoke_task`'s existing `TaskResult.from_agent_response` pattern (`langgraph_agent.py:677`).

Test-first: yes — add `test_generate_reports_failure_when_graph_raises` to `test_langgraph_assistant.py`, using the `agent` fixture, mocking `agent._stream_graph` (and `agent._get_run_config` if needed) to raise a plain `Exception`, then asserting `agent.generate().success is False` and `.generated` contains the error text. Do **not** mock `_invoke_agent` itself. Also add `assert result.success is True` to the existing `test_generate` test as the success-path regression guardrail.

- [ ] Write both tests above; run them, confirm the new one fails against current code (hardcoded `True`).
- [ ] Apply the one-line change at `langgraph_agent.py:725`.
- [ ] Re-run both tests; confirm pass.
- [ ] Commit.

---

### Task 2: Background task marked FAILED (not COMPLETED) on a failed run

**Files:**
- Modify: `src/codemie/agents/langgraph_agent.py:718-721`
- Test: `tests/codemie/service/assistant/test_langgraph_assistant.py`

**Interfaces:**
- Consumes: `response.success` (from Task 1), `BackgroundTaskStatus.{COMPLETED,FAILED}` (`src/codemie/core/constants.py:112-115`), `BackgroundTasksService().update(task_id, status, final_output)` (existing).

Replace the hardcoded `status=BackgroundTaskStatus.COMPLETED` with a status chosen from `response.success` (`COMPLETED` when `True`, `FAILED` when `False`), passing `output` through unmodified as `final_output` in both cases.

Test-first: yes — add `test_generate_with_background_task_marks_failed_on_graph_failure`: mock `agent._stream_graph` to raise, call `agent.generate(background_task_id="abc123")`, and assert `BackgroundTasksService().update(...)` was called with `status=BackgroundTaskStatus.FAILED` and `final_output` equal to the (unmodified) error text — follow the `patch("codemie.agents.langgraph_agent.BackgroundTasksService")` style already used by `test_generate_with_background_task`.

- [ ] Write the test; run it, confirm it fails (status would be `COMPLETED`).
- [ ] Apply the status-selection change at `langgraph_agent.py:718-721`.
- [ ] Re-run; confirm pass. Also re-run `test_generate_with_background_task` to confirm the success path is unaffected.
- [ ] Commit.

---

### Task 3: `invoke_with_a2a_output()` returns `is_task_complete=False` on failure

**Files:**
- Modify: `src/codemie/agents/langgraph_agent.py:861-871`
- Test: `tests/codemie/service/assistant/test_langgraph_assistant.py`

**Interfaces:**
- Consumes: `self._invoke_agent(inputs) -> GenerationResult` (existing).
- Produces: same dict shape as today — `{"is_task_complete": bool, "require_user_input": bool, "content": str}`.

Capture the full `GenerationResult` from `_invoke_agent(inputs)` (not just `.generated`). When `response.success` is `False`, return `{"is_task_complete": False, "require_user_input": True, "content": response.generated}`; when `True`, keep today's `{"is_task_complete": True, "require_user_input": False, "content": response.generated}`. The existing `except Exception` branch (raised, non-`_invoke_agent`-swallowed errors) is unchanged.

Test-first: yes — two net-new tests (no coverage exists today):
- `test_invoke_with_a2a_output_failure_returns_task_incomplete`: mock `agent._stream_graph` to raise; assert `agent.invoke_with_a2a_output("q")["is_task_complete"] is False`.
- `test_invoke_with_a2a_output_success`: mock `agent._stream_graph` to return a value; assert `is_task_complete is True` (regression guardrail for the untouched success shape).

- [ ] Write both tests; run them, confirm the failure one fails against current code.
- [ ] Apply the branch change at `langgraph_agent.py:861-871`.
- [ ] Re-run both; confirm pass.
- [ ] Commit.

---

### Task 4: `AssistantHealthCheckService` reports failure when `generate()` returns `success=False`

**Files:**
- Modify: `src/codemie/service/assistant/assistant_health_check_service.py:333-348`
- Test (new file): `tests/codemie/service/assistant/test_assistant_health_check_service.py`

**Interfaces:**
- Consumes: `agent.generate() -> GenerationResult` (unchanged signature; `.success`/`.generated` from Task 1).
- Produces: unchanged return shape — `tuple[bool, set[str], int, set[str], int, AssistantHealthCheckError | None]`.

Replace `_ = agent.generate()` with `response = agent.generate()`. When `response.success` is `False`, return the failure tuple early with an `AssistantHealthCheckError(message="Assistant execution failed", details=f"Agent generation reported failure: {response.generated}", help="Please check the assistant configuration, LLM connectivity, and tool settings", error_type="execution_failed")` — reusing the same fields/style as the sibling `except ExtendedHTTPException` branch a few lines below. Otherwise fall through to the existing healthy-tuple return unchanged.

Test-first: yes — new file, `test_test_assistant_execution_reports_failure_when_generate_fails`: patch `AssistantService.build_agent` to return a `MagicMock` agent whose `.generate()` returns `GenerationResult(success=False, generated="boom", time_elapsed=None, input_tokens_used=None, tokens_used=None)`; patch `AssistantHealthCheckService._extract_expected_tool_names`, `._extract_actual_tool_names` (return `(set(), 0)`), and `._validate_tools_match` (return `(True, set(), None)`) so the method reaches the `agent.generate()` call. Call `AssistantHealthCheckService._test_assistant_execution(assistant=MagicMock(), user=MagicMock(), version=None, raw_request=None)` and assert the returned tuple's first element is `False` and its last element is a non-`None` `AssistantHealthCheckError`.

- [ ] Write the test; run it, confirm it fails (current code always returns the healthy tuple once `generate()` doesn't raise).
- [ ] Apply the change at `assistant_health_check_service.py:333-348`.
- [ ] Re-run; confirm pass.
- [ ] Commit.

---

## Self-review

**Coverage:** every acceptance-criteria line maps to a task (1→success propagation, 2→background FAILED status, 3→A2A failure shape, 4→health check). **Placeholders:** none — each task names exact mock targets and assertions. **Negative constraints:** `_invoke_agent()` is never modified (Tasks 1-3 only touch its callers); every new failure test mocks `_stream_graph`, never `_invoke_agent`; no task clears/alters `generated`/`final_output`; no task touches `agentError`, the scheduler, retry/timeout policy, or the streaming path. **Type consistency:** `GenerationResult.success`/`.generated` and `BackgroundTaskStatus.{COMPLETED,FAILED}` are used identically across Tasks 1-2; the A2A dict shape in Task 3 matches what `CodemieTaskManager` already consumes (unchanged keys).
