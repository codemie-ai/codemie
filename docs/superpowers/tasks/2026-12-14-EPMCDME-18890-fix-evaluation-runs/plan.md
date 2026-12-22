# EPMCDME-18890: Evaluation runs execute every dataset item — Plan

Spec: `spec.md`. Repository `codemie` only. Commit per task using the repository's existing convention (`EPMCDME-18890: Capital sentence`). Locate call sites by the call, not the line number.

Environment constraints:
- langfuse 4.15.2 is installed in the local Poetry venv; read the SDK there. The running `codemie` Docker container (codemie-enterprise 2.3.50, langfuse 4.15.2) can also be read with read-only `docker exec`. A module-level `langfuse.propagate_attributes(session_id=..., metadata=...)` already worked on 4.15.2 in an earlier local run. `codemie-enterprise` is not in the local venv.
- No task may rebuild, remove or reinstall the `codemie` Docker image or codemie-enterprise (cannot be reinstalled on this machine). If a step seems to need that, stop and ask the user.
- No direct `langfuse` dependency in `pyproject.toml` without asking the user. No top-level `langfuse` import in services or helper. Do not swallow SDK errors. Honor NG1-NG7 from the spec.
- The local stand runs without LiteLLM (`LLM_PROXY_ENABLED=false`). A "no cost header" / $0.00 cost there is expected and is not by itself a code defect.
- Before coding, read `.ai-run/guides/testing/testing-patterns.md`, `testing-service-patterns.md`, `standards/code-quality.md`, `architecture/layered-architecture.md`.

Dependencies and STOP gates:
- Task 1 ends with a STOP: report the cost finding to the user and wait.
- Task 3 and Task 4 must not start until the Task 1 cost finding has been reported to the user (and the user has replied).

## Task 1: Verify the SDK API, CI install, sweep, and trace/cost linkage (D5, AC3, AC5, step 5)

Test-first: no — read-only investigation, no code change.

- [ ] Confirm for langfuse 4.15.2 (local venv or container): `langfuse.propagate_attributes` is exported and its parameters include `session_id` and `metadata`; `Langfuse` has no `propagate_attributes` attribute; `Langfuse.get_dataset` and the dataset's `run_experiment(name=, task=, max_concurrency=)` exist with the arguments both services use. Report the findings to the user; if the location or signature differs, only the helper in Task 2 changes.
- [ ] Read `.gitlab-ci.yml`, `Makefile` (`install-enterprise`, `test` targets) and any other CI config to find how unit tests install deps. If CI does not install the `enterprise` extra (or `langfuse`), stop and raise a direct `langfuse` dependency to the user; do not edit `pyproject.toml` unprompted.
- [ ] Run `rg "langfuse\.(start_|propagate)" src/` and report every hit other than `llm_proxy_monitoring_service.py:312` (NG1) to the user. Do not fix it.
- [ ] Cost / AC3 investigation (READ-ONLY, report findings only, write no code): determine whether the generations of an evaluated item land in the trace linked to the experiment item, or in a separate trace.
  - SDK: read how `Dataset.run_experiment` creates and links the item trace, and how a LangChain `CallbackHandler` invoked inside the task attaches to the current observation versus creating a new trace.
  - Workflow path: `WorkflowExecutor._build_graph_config` (`workflow.py`, ~:1221-1259) with `provider.get_callback_handler()`, `with_langfuse_cost_callback`, and `provider.create_workflow_trace_context(...)` (opens its own parent trace).
  - Assistant path: `handler.process_request(...)` in `assistant_evaluation_service.py`, and how its agent run config gets the Langfuse handler (`agents/utils.py` `get_run_config`, `LANGFUSE_TRACES`, `should_trace_request`).
  - Cost note: with `LLM_PROXY_ENABLED=false` a missing cost header and $0.00 is expected locally; do not report it as a defect on its own. Judge linkage by trace structure (same trace id/parent vs separate trace), not by the cost value.
- [ ] STOP. Report all Task 1 findings, including the trace/cost linkage answer for both paths, to the user and wait before starting Task 3. If the traces are separate, PROPOSE a fix at that point and do NOT implement it unasked.

## Task 2: Add `propagate_attributes` helper to the Langfuse integration layer

Files: `src/codemie/enterprise/langfuse/dependencies.py` (next to `get_langfuse_trace_context`, ~:237), `src/codemie/enterprise/langfuse/__init__.py` (import and `__all__`), tests in `tests/enterprise/langfuse/test_dependencies.py`.

Test-first: yes — with `HAS_LANGFUSE` patched false, `propagate_attributes_context(session_id="s", metadata={"k": "v"})` must return a working `nullcontext` and not import `langfuse`; with it true, the context uses the real `langfuse.propagate_attributes` (assert identity via `patch("langfuse.propagate_attributes", autospec=True)`, called once with `session_id="s", metadata={"k": "v"}`). A third test: an SDK error is not swallowed (patched function raises, exception propagates).

- [ ] Write the failing tests. The real-SDK tests `import langfuse` unconditionally (no `importorskip`) so they fail, not skip, when it is missing. langfuse 4.15.2 is now in the local venv, so run them locally; do not touch the Docker image.
- [ ] Add `get_langfuse_propagate_context(session_id: str, metadata: dict[str, str]) -> ContextManager` (final name is the implementer's, keep it consistent in Tasks 3-4). Behavior: `if not HAS_LANGFUSE: return contextlib.nullcontext()`; else `from langfuse import propagate_attributes  # noqa: PLC0415` inside the function and `return propagate_attributes(session_id=session_id, metadata=metadata)`. No `try/except ImportError`, no top-level `langfuse` import (AC6). Export it from `codemie.enterprise.langfuse`.

## Task 3: Assistant evaluation uses the helper (AC1-AC5, AC8)

Depends on: do not start until the Task 1 cost finding has been reported to the user.

Files: `src/codemie/service/assistant_evaluation_service.py` (`run_dataset_item`, the `langfuse.propagate_attributes(...)` line), `tests/codemie/service/test_assistant_evaluation_service.py` (`TestRunEvaluationTask`, assertions on `mock_langfuse.propagate_attributes.call_args` at ~:92-128).

Test-first: yes — a test where the client is `create_autospec(langfuse.Langfuse, instance=True)` (which has no `propagate_attributes`) must run an item without `AttributeError`, with the helper (patched at `codemie.service.assistant_evaluation_service`) called with the item's UUID `session_id` and `{"assistant_id": assistant.id}`. A second test: when `handler.process_request` fails, the item raises and a fake `run_experiment` continues with later items (AC8).

- [ ] Replace the client-method call with the helper, same arguments. Import the helper from `codemie.enterprise.langfuse` at module top (it has no langfuse import itself).
- [ ] Move the two existing `propagate_attributes` assertions to the helper mock. Replace `MagicMock()` clients in these tests with `create_autospec(langfuse.Langfuse, instance=True)`, and check `get_dataset` / `run_experiment` calls against the real signatures (autospec on the dataset object).
- [ ] Confirm in code that a failed handler result (`process_request` return value on failure) is not returned as `response.generated` text; if it is, raise so the item fails, and cover it in the AC8 test.
- [ ] Confirm the `evaluate_assistant` phase-1 paths (400/404/503) are untouched (AC7).
- [ ] Do not implement any trace-linkage fix here unless the user asked for it after the Task 1 report.

## Task 4: Workflow evaluation uses the helper, returns the real output, and fails the item on a failed execution (AC1-AC5, AC8)

Depends on: do not start until the Task 1 cost finding has been reported to the user.

Files: `src/codemie/service/workflow_evaluation_service.py` (`item_task`, :135-163), `src/codemie/service/conversation/history_materializer.py` (:195-205), `tests/codemie/service/test_workflow_evaluation_service.py` (assertions at ~:251-253), `tests/codemie/service/test_workflow_evaluation_service_import.py` (must still pass unchanged).

Test-first: yes — (a) the same autospec-client test as Task 3 with metadata `{"workflow_id": workflow_config.id}`; (b) when `WorkflowService.find_workflow_execution_by_id` returns an execution with status `WorkflowExecutionStatusEnum.FAILED`, `item_task` raises an error carrying the recorded error text, and a fake `run_experiment` continues with later items; (c) a succeeded execution with empty `output` and a completed state output returns that state output, not None.

- [ ] Replace `langfuse.propagate_attributes(...)` with the helper, same arguments.
- [ ] After `executor.stream()`, where `completed` is read (:158-159): if `completed.status` is `FAILED`, raise (existing `except` logs and re-raises). Find where the failure text is recorded on the execution model (`core/workflow_models/workflow_execution.py`) and include it in the message; do not return it as output.
- [ ] Output fallback: `WorkflowExecution.output` is written only on failure (`workflow_execution_service.py:109`) and auth-required (:379), so on success it is empty and the real output is in `WorkflowExecutionState.output`. When `completed.output` is empty, fall back to the platform's existing last-completed-state output: `_get_last_completed_state_output` (`history_materializer.py:195-205`), exposed through a small public wrapper (e.g. `get_last_completed_state_output(execution_id)`) that only delegates, so the service does not import a private name. Reuse its logic unchanged, including parallel-branch behavior (last non-empty state output ordered by `date`); do not design a new rule. This matches the `output -> last completed state` chain of `_resolve_execution_output` (:181); the `thoughts` step of that chain is history-specific and not used here. Note `_get_workflow_output` (`workflow_execution_history_formatter.py:113`) differs (latest state only, `'N/A'` fallback), so it is not the reuse target. Existing behavior: that helper logs and returns None on a lookup error.
- [ ] Update the existing `propagate_attributes` assertions as in Task 3 and replace `MagicMock()` clients with autospec'd ones.

## Negative-constraint pass

- No top-level `langfuse` import in services or helper (AC6, import test): Tasks 2-4 use a lazy import in the helper only.
- No swallowing of SDK errors (spec Decisions): Task 2 third test. The reused state-output helper's logged-None behavior is existing platform logic, not SDK handling.
- NG1 (proxy `start_span`) not fixed: Task 1 reports only.
- NG2/NG3: no request/response or router changes in any task.
- NG7: `get_langfuse_trace_context` and `get_propagate_attributes_context` untouched.
- No direct `langfuse` dependency unless raised to the user (Task 1).
- Never rebuild/remove/reinstall the `codemie` Docker image or codemie-enterprise (header constraint).
- No trace-linkage fix implemented unasked: Task 1 STOP, Task 3 last step.
- No new parallel-branch output rule: Task 4 reuses the existing helper.
- No whole-suite gate, manual/browser verification, review or commit-artifact task is planned; the calling flow owns those.
- negative-constraints: all above covered; arch-review plan_notes landed in Task 1 (CI) and Tasks 3-4 (AC8, handler failure check).
