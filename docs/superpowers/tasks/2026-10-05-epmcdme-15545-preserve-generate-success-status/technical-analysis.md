# Technical Research

**Task**: agents langgraph background-tasks health-check
**Generated**: 2026-10-05T00:00:00Z
**Research path**: filesystem

---

## 1. Original Context

Fix LangGraphAgent.generate() and invoke_with_a2a_output() in src/codemie/agents/langgraph_agent.py: they do not preserve the failure status (success=False) returned by _invoke_agent() when a graph or LLM invocation fails. generate() hardcodes success=True instead of inspecting response.success (the fix must mirror what invoke_task already does, which correctly copies response.success). invoke_with_a2a_output follows the same broken pattern and must return is_task_complete:false on failure. Additionally: background tasks for a failed run must be marked FAILED (retaining the user-facing error message as output), and the assistant health check must report failure when its generate() model call returns success=False. Unit tests must cover a failure raised by the graph itself (not by mocking _invoke_agent() to raise).

---

## 2. Codebase Findings

### Existing Implementations

- `src/codemie/agents/langgraph_agent.py:1038` — `_invoke_agent(self, inputs) -> GenerationResult`. Calls `self._stream_graph(inputs, config=run_config)` inside a `try`. On success it does `response = self._build_generation_result(output, success=True)` and returns it. On any `Exception` (except `MCPAuthenticationRequiredException`, which re-raises) it **catches internally** and returns `self._build_generation_result(self._get_user_error_message(e), success=False)` — it never re-raises for a plain graph/LLM failure. This is the mechanism the task calls "a failure raised by the graph itself": the exception surfaces inside `_stream_graph`/`agent_executor.stream`, is caught here, and converted into a `GenerationResult(success=False)` — no exception escapes `_invoke_agent()` in that path.
- `src/codemie/agents/langgraph_agent.py:658` — `invoke_task()` — the reference implementation the fix must mirror: `agent_response = self._invoke_agent(inputs); return TaskResult.from_agent_response(agent_response)`. `TaskResult.from_agent_response` (see below) copies `response.success` through unchanged when `response` is a `GenerationResult`.
- `src/codemie/agents/assistant_agent.py:107` — `TaskResult.from_agent_response(cls, response)`: for a `GenerationResult` input, `return cls(result=result or '', success=response.success)`. This is the "copies response.success" behavior `invoke_task` relies on and that `generate()`/`invoke_with_a2a_output()` must replicate.
- `src/codemie/agents/langgraph_agent.py:693-741` — `generate(self, background_task_id: str = "") -> GenerationResult` — **the bug**: inside the `try` block it calls `response = self._invoke_agent(self._get_inputs())`, uses `response.generated`, but then unconditionally does:
  ```python
  if background_task_id:
      BackgroundTasksService().update(
          task_id=background_task_id, status=BackgroundTaskStatus.COMPLETED, final_output=output
      )
  return self._build_generation_result(output, success=True, time_elapsed=time_elapsed, tokens_used=token_used)
  ```
  `response.success` is never read, so a `GenerationResult(success=False)` coming back from `_invoke_agent()` (the "graph itself failed" case) is silently converted to `success=True`, and if a `background_task_id` was supplied the task is marked `COMPLETED` with the user-facing error text as `final_output` instead of `FAILED`. The `except Exception as e:` branch below (lines 731-741) is only reached when `_invoke_agent()` *raises* (e.g. `MCPAuthenticationRequiredException` aside) — which, per the above, does not happen for ordinary graph failures, since `_invoke_agent()` swallows them.
- `src/codemie/agents/langgraph_agent.py:861-871` — `invoke_with_a2a_output(self, query: str = "") -> dict` — same pattern: `response = self._invoke_agent(inputs).generated` discards `.success` entirely and always returns `{"is_task_complete": True, "require_user_input": False, "content": response}` on the non-raising path; the `except Exception` branch (also only reachable on an actual raised exception, not on `_invoke_agent()`'s internal `success=False` path) returns `is_task_complete: False`.
- `src/codemie/chains/base.py:61-102` — `GenerationResult` (pydantic model): `generated`, `time_elapsed`, `input_tokens_used`, `tokens_used`, `success: bool`, `agent_error`, `tool_errors`. Has a `model_validator` that logs a warning (not an error) when `success` and `generated` are inconsistent (`success=False` with non-empty `generated`, or `success=True` with empty `generated`) — this is a soft diagnostic, not a correctness guard.
- `src/codemie/agents/langgraph_agent.py:1020-1036` — `_build_generation_result(self, generated, *, success, time_elapsed=None, tokens_used=None)` — the shared constructor for `GenerationResult` used by both `_invoke_agent` and `generate`. Both call sites in `generate()` (the `COMPLETED` branch and the `FAILED` branch inside `except Exception`) hardcode their own `success=` literal rather than taking it from `response.success`.
- `src/codemie/service/background_tasks_service.py:25-47` — `BackgroundTasksService.update(task_id, status=None, current_step=None, final_output=None)` persists `status`/`final_output` to the `BackgroundTasks` ORM row (via `BackgroundTasks.get_by_id(task_id)` then `.update()`). `generate()` is the only call site in `LangGraphAgent` that decides which `BackgroundTaskStatus` to pass; the service itself does not interpret `GenerationResult.success`.
- `src/codemie/core/constants.py:112-115` — `BackgroundTaskStatus(str, Enum)`: `STARTED`, `COMPLETED`, `FAILED`.
- `src/codemie/agents/assistant_agent.py:530-586` — `AIToolsAgent.generate()` (sibling, non-LangGraph agent): already distinguishes success/failure via its own `try/except Exception` — on exception it builds `GenerationResult(..., success=False, ...)` and calls `BackgroundTasksService().update(..., status=BackgroundTaskStatus.FAILED, final_output=error_output)`. This agent's `_invoke_agent`/execution path raises on failure (dict/AgentExecutor based), unlike `LangGraphAgent._invoke_agent`, which swallows the exception and returns `success=False` instead of raising — this difference in failure propagation is exactly why `LangGraphAgent.generate()` needs to inspect `response.success` rather than relying on an exception reaching its own `except` block.
- `src/codemie/service/assistant/assistant_health_check_service.py:38-394` — `AssistantHealthCheckService.health_check_assistant()` → `_test_assistant_execution()` (private classmethod, body shown lines ~280-394). Line 333: `_ = agent.generate()` — the return value of `generate()` is **discarded**. The surrounding code only treats execution as failed if `AssistantService.build_agent()` or `_extract_actual_tool_names`/`_validate_tools_match` raise, or if `agent.generate()` itself raises an `ExtendedHTTPException`/other `Exception`. Since `LangGraphAgent.generate()` never raises for an ordinary model/graph failure (it returns a `GenerationResult(success=False)`), the health check currently cannot detect that failure mode at all — it always falls through to the "healthy" return tuple `(True, tools_available, ...)` once the generate() call returns without raising, regardless of `success`.

### Architecture and Layers Affected

- **Agent runtime layer** (`src/codemie/agents/langgraph_agent.py`): `LangGraphAgent.generate()` and `LangGraphAgent.invoke_with_a2a_output()` — the two methods named in the task.
- **Service layer — background tasks** (`src/codemie/service/background_tasks_service.py`): `BackgroundTasksService.update()` is called from `generate()` with the status/final_output decided by the agent, not by the service.
- **Service layer — health check** (`src/codemie/service/assistant/assistant_health_check_service.py`): `AssistantHealthCheckService._test_assistant_execution()`, specifically the `_ = agent.generate()` call and its surrounding try/except, which currently ignores the returned `GenerationResult.success`.
- **A2A integration layer** (`src/codemie/rest_api/a2a/server/codemie_task_manager.py`): calls `agent.invoke_with_a2a_output(assistant_request.text)` at lines 149 and 182; consumes the returned dict's `is_task_complete`/`require_user_input`/`content` keys (see `_process_agent_response`/`_process_error_response`, not read in full here) — a behavior change in what `invoke_with_a2a_output` returns on failure propagates to this consumer.
- **Workflow layer** (`invoke_task`, same file) is the reference pattern already fixed; not itself in scope but used as the template.

### Integration Points

- `generate()` → `BackgroundTasksService().update(...)` (DB-backed background task status).
- `generate()` → `AssistantHealthCheckService._test_assistant_execution()` (health check calls `agent.generate()` directly, no mocking boundary in production code).
- `invoke_with_a2a_output()` → `CodemieTaskManager._invoke_agent()` in `src/codemie/rest_api/a2a/server/codemie_task_manager.py` (A2A protocol surface, Task state COMPLETED/FAILED derived from the dict).
- `_invoke_agent()` → `_stream_graph()` → `self.agent_executor.stream(...)` (the actual LangGraph graph execution boundary where a graph/LLM failure is first raised and then caught).

### Patterns and Conventions

- Internal convention already established by `invoke_task()` / `TaskResult.from_agent_response()`: when `_invoke_agent()` returns a `GenerationResult`, propagate `response.success` verbatim into the wrapper result rather than assuming success. This is the exact pattern the task asks to mirror in `generate()` and `invoke_with_a2a_output()`.
- `_build_generation_result()` is the single constructor for `GenerationResult` within `LangGraphAgent`; both branches of `generate()` currently pass a literal `success=` instead of threading `response.success` through.
- Background-task status is always decided inline at the call site (`generate()`), not derived automatically from `GenerationResult.success` by `BackgroundTasksService` — any fix needs to choose `BackgroundTaskStatus.COMPLETED` vs `BackgroundTaskStatus.FAILED` based on `response.success`, matching `AIToolsAgent.generate()`'s existing pattern of picking the status in the `except` branch.
- Test fixture pattern for bypassing full `__init__` already exists: `tests/codemie/agents/test_mcp_auth_required_propagation.py` builds a `LangGraphAgent` via `object.__new__(LangGraphAgent)` and manually sets only the attributes a given method needs (`_langgraph_agent()` helper, lines 67-84), then mocks `agent._stream_graph` (not `_invoke_agent`) to simulate a failure originating from the graph itself and asserts on `agent._invoke_agent({})` — this is the established pattern for "failure raised by the graph itself, not by mocking `_invoke_agent()`."

---

## 3. Documentation Findings

### Guides and Architecture Docs

- `.ai-run/guides/agents/langchain-agent-patterns.md` — generic guidance to extend/configure existing agent classes rather than build parallel runtimes, and to normalize tool/model outputs; does not mention `GenerationResult.success` propagation specifically.
- `.ai-run/guides/testing/testing-patterns.md` — directs tests to live beside the behavior under `tests/codemie/...`, mirroring `src/`; existing `LangGraphAgent` tests live at `tests/codemie/service/assistant/test_langgraph_assistant.py` and `tests/codemie/agents/test_mcp_auth_required_propagation.py`.
- No guide under `.ai-run/guides/` discusses `BackgroundTaskStatus` semantics or the assistant health check service specifically.

### Architectural Decisions

- No ADRs or inline `NOTE:`/`HACK:`/`DECISION:` markers found in `langgraph_agent.py`, `background_tasks_service.py`, or `assistant_health_check_service.py` touching this behavior.

### Derived Conventions

- Derived from code: when a method wraps `_invoke_agent()`'s `GenerationResult`, the wrapper's own success/failure signal (`TaskResult.success`, background-task status, A2A `is_task_complete`) must be derived from `response.success`, not assumed. `invoke_task()` is the canonical in-repo example.

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/service/assistant/test_langgraph_assistant.py`:
  - `test_generate` (line 327) and `test_generate_with_background_task` (line 346) — both mock `agent._invoke_agent` to return `GenerationResult(..., success=True)` only; neither exercises a `success=False` return from `_invoke_agent()`.
  - `test_generate_exception` (line 239) — mocks `agent._invoke_agent` to **raise** `RuntimeError`, then asserts `BackgroundTasksService().update(..., status="FAILED", ...)` is called. This covers the "exception propagates out of `_invoke_agent`" path, which the task explicitly says is *not* sufficient — it does not cover a `GenerationResult(success=False)` returned without raising (the actual bug path).
  - `test_invoke_task` / `test_invoke_task_with_error` (lines 286, 302) — cover `invoke_task()`'s success/failure propagation, used here as the reference behavior.
  - `test_invoke_agent_returns_generation_result` (line 311) — mocks `agent._stream_graph` directly and checks `_invoke_agent()`'s return shape, but only the success path.
  - No test for `invoke_with_a2a_output()` exists in this file or elsewhere under `tests/codemie/agents/` or `tests/codemie/service/assistant/`.
- `tests/codemie/rest_api/a2a/server/test_codemie_task_manager.py` — `test_invoke_agent_success`/`test_invoke_agent_exception` (lines 292, 319) mock `agent_mock.invoke_with_a2a_output` entirely (via `MagicMock`), so they test `CodemieTaskManager`'s handling of the dict, not `LangGraphAgent.invoke_with_a2a_output()`'s own internal success/failure logic.
- `tests/codemie/agents/test_mcp_auth_required_propagation.py` — `test_langgraph_invoke_agent_reraises_mcp_auth_required_from_stream_graph` (line 125) demonstrates the exact fixture pattern (`_langgraph_agent()` built via `object.__new__`, mocking `agent._stream_graph`) needed to simulate "a failure raised by the graph itself" without mocking `_invoke_agent()` — this is reusable scaffolding for the new tests this task requires.
- `tests/codemie/agents/test_assistant_agent/test_generate_with_background_task.py` — covers `AIToolsAgent.generate()`'s COMPLETED/FAILED background-task update assertions in detail (`mock_background_task_service.update.assert_called_once_with(task_id=..., status=BackgroundTaskStatus.FAILED, final_output=...)`); useful as an assertion-style template for the equivalent `LangGraphAgent` tests this task will add.
- No test file exists for `AssistantHealthCheckService` at all (`grep` for `AssistantHealthCheckService` and `health_check_assistant`/`_test_assistant_execution` under `tests/` returned nothing).

### Testing Framework and Patterns

- `pytest` 8.3.1, `pytest-asyncio`, `pytest-mock`, `pytest-cov`, `pytest-env` (from `pyproject.toml`).
- Mocking style: `unittest.mock.MagicMock`/`patch`/`monkeypatch`, module-path patches like `patch("codemie.agents.langgraph_agent.BackgroundTasksService")` and `patch("codemie.agents.langgraph_agent.time", side_effect=[...])` for deterministic `time_elapsed`.
- Fixture style: pytest fixtures build a real-but-mocked `LangGraphAgent` via its constructor with `create_smart_react_agent` patched (`test_langgraph_assistant.py`'s `agent` fixture), or bypass `__init__` entirely with `object.__new__(LangGraphAgent)` and hand-set only the needed attributes (`test_mcp_auth_required_propagation.py`).

### Coverage Gaps

- No existing test drives a `success=False` `GenerationResult` through `generate()` without going through its `except Exception` block (i.e., no test for the actual bug: `_invoke_agent()` returning `success=False` on a non-raising path).
- No existing test for `invoke_with_a2a_output()` at the `LangGraphAgent` unit level (success or failure).
- No existing test for `AssistantHealthCheckService._test_assistant_execution()` observing `agent.generate()`'s `success` field at all — this entire service has no test coverage today, so any assertion added for "health check must report failure when generate() returns success=False" is new coverage, not a modification of an existing test.
- No test asserts the content of the background-task `FAILED` update's `final_output` specifically for a `GenerationResult(success=False)` returned from `_invoke_agent()` without an exception (as opposed to the `test_generate_exception` case, which is exception-driven).

---

## 5. Configuration and Environment

### Environment Variables

- None found specific to `generate()`, `invoke_with_a2a_output()`, background task status, or the health check service. `config.HIDE_AGENT_STREAMING_EXCEPTIONS` (referenced in `_get_user_error_message`) governs whether the detailed or friendly error message is used as the user-facing `generated`/`content` value, which indirectly affects what text ends up as `final_output` on a `FAILED` background task.

### Configuration Files

- No dedicated config file for background task status transitions or health check thresholds; behavior is driven entirely by code in `background_tasks_service.py` and `assistant_health_check_service.py`.

### Feature Flags and Deployment Concerns

- None found. No feature flag gates `generate()`'s success handling, `invoke_with_a2a_output()`, or the health check's execution test.

---

## 6. Risk Indicators

- `GenerationResult`'s `model_validator` (`warn_inconsistencies`, `src/codemie/chains/base.py:86-102`) only logs a warning for `success=False` with non-empty `generated` — the task's requirement to "retain the user-facing error message as output" on a `FAILED` background task is therefore an *expected*, validator-triggering combination (`success=False` + non-empty `generated` holding the error text); a fix must not try to clear `generated` to satisfy the validator, since that would contradict the task's explicit retention requirement. Worth flagging in review/spec since the validator's warning could be misread as a bug.
- `_invoke_agent()`'s swallow-and-return-False behavior for ordinary exceptions (vs. `AIToolsAgent._invoke_agent`/`generate()`'s raise-based pattern in the sibling class) means `generate()`'s own `except Exception` block only ever triggers for exceptions `_invoke_agent()` doesn't swallow (none observed) — any fix must handle the `success=False` branch primarily on the *return value* of `_invoke_agent()`, not by introducing new raising behavior, to stay consistent with the existing contract that `_invoke_agent()` never raises except for `MCPAuthenticationRequiredException`.
- `invoke_with_a2a_output()` is consumed by `CodemieTaskManager` (`src/codemie/rest_api/a2a/server/codemie_task_manager.py:149,182`) for the A2A protocol; changing its failure-path dict shape (`is_task_complete`, `require_user_input`) when `_invoke_agent()` returns `success=False` without raising is a behavior change on a protocol-facing boundary with no direct unit test today — regression risk is mitigated by the task-manager's own tests only mocking the method entirely, so a logic change inside `invoke_with_a2a_output()` won't be caught by `test_codemie_task_manager.py`.
- `AssistantHealthCheckService._test_assistant_execution()` has zero existing test coverage; adding the required success/failure check on `agent.generate()`'s return value is new test surface, not a modification of a protected regression suite — higher chance of overlooking edge cases (e.g., `agent.generate()` returning `None`/raising vs. returning `success=False`) without being caught by other tests.
- The task explicitly calls out that tests must cover a graph-raised failure "not by mocking `_invoke_agent()` to raise" — the only existing precedent for this exact fixture style is in a different test file (`test_mcp_auth_required_propagation.py`, mocking `_stream_graph`) rather than in `test_langgraph_assistant.py` where the other `generate()`/`invoke_with_a2a_output()` tests live; the new tests need to either reuse that fixture pattern or replicate it in the `test_langgraph_assistant.py`-style fixture, and get the mock target right (`_stream_graph`, or `agent_executor.stream`, not `_invoke_agent`) to actually exercise `_invoke_agent()`'s own except-and-return-False logic.

---

## 7. Summary for Complexity Assessment

The change is localized to the agent runtime layer (`src/codemie/agents/langgraph_agent.py`), touching two methods (`generate()`, `invoke_with_a2a_output()`) whose non-exceptional control flow needs to inspect `response.success` from `_invoke_agent()`'s `GenerationResult` instead of hardcoding `success=True`, plus choosing `BackgroundTaskStatus.FAILED` vs `COMPLETED` accordingly inside `generate()`. A second, smaller touch point is the service layer: `AssistantHealthCheckService._test_assistant_execution()` (`src/codemie/service/assistant/assistant_health_check_service.py`) currently discards `agent.generate()`'s return value entirely and must start reading `.success` to report failure. No schema, migration, or new dependency is implicated — `GenerationResult`, `BackgroundTaskStatus`, and `BackgroundTasksService.update()` already support everything the fix needs; this is a logic correction, not new infrastructure.

The main technical risk is behavioral/test-coverage related rather than architectural: `_invoke_agent()` already swallows ordinary exceptions and returns `GenerationResult(success=False)` without raising (unlike the sibling `AIToolsAgent`), so the bug is specifically about two call sites not reading a field that was already being computed correctly — low design novelty, but the existing test suite for `generate()` only covers (a) full success and (b) exception-raised-and-caught-by-generate()'s-own-except-block, never (c) `_invoke_agent()` returning `success=False` without raising, which is the actual bug path and the scenario the task requires tests to cover using a graph-level mock (e.g., `_stream_graph`) rather than mocking `_invoke_agent()` directly. `invoke_with_a2a_output()` and `AssistantHealthCheckService._test_assistant_execution()` both currently have zero direct unit-test coverage, so the fixes there add new test surface rather than extending a hardened regression suite, raising the chance that an edge case (e.g., `generate()` itself raising inside the health check, versus returning `success=False`) is missed if not explicitly scoped.

---

## 8. External References

None named by the task.
