# EPMCDME-18890: Evaluation runs execute every dataset item — Spec

Source: `story.md` (Approved, architecture-reviewed). Size S/M, repository `codemie` only.

## Problem

`assistant_evaluation_service.py:147` and `workflow_evaluation_service.py:140` call `langfuse.propagate_attributes(...)` on the client from `require_langfuse_client()`. In Langfuse SDK v4 it is an SDK-level function, so each item raises inside the background task and the assistant or workflow never runs. `/evaluate` still answers 200. Mock-based tests (`MagicMock()` clients, assertions on `mock_langfuse.propagate_attributes`) cannot catch this. The ticket cites `:147` for the assistant; on main the line is `:147` in the file as read today, and the analysis recorded `:146`. The implementer locates it by the call, not the number.

## Approach

1. Add one helper in `src/codemie/enterprise/langfuse/dependencies.py`, exported from `codemie.enterprise.langfuse`. It takes `session_id` and `metadata` and returns a context manager. It returns `contextlib.nullcontext()` when the enterprise package is absent (`HAS_LANGFUSE` false, so no service). Otherwise it imports the SDK's module-level `propagate_attributes` lazily inside the function (`# noqa: PLC0415`, the repo convention) and calls it with the same arguments as today. A failed SDK import or call in that branch is not swallowed (see Decisions). (D7)
2. Both evaluation services call the helper instead of `langfuse.propagate_attributes`. Values stay as they are: per-item UUID `session_id`, `{"assistant_id": ...}` / `{"workflow_id": ...}` metadata. (D3)
3. Before accepting the fix, read the installed `langfuse` 4.15.2: where `propagate_attributes` is exported, its parameter names, and that `get_dataset` / `Dataset.run_experiment` exist with the arguments used. (D5)
4. AC8: the workflow task re-reads the execution after `executor.stream()` (`workflow_evaluation_service.py:158-159`). If its status is failed, raise an error carrying the recorded error so the SDK marks the item failed. The assistant path already raises on handler failure; the implementer confirms that a failed handler result is not returned as `response.generated` text.
5. Repeat the sweep `rg "langfuse\.(start_|propagate)" src/` when fixing. Report any hit other than the proxy `start_span` (`llm_proxy_monitoring_service.py:312`, NG1) on the ticket. Do not fix it here. (D1)

## Acceptance criteria

Carried from the story: AC1 to AC8 apply unchanged. Concrete spec-level checks:

- AC1, AC2, AC3, AC4: on a deployment with Langfuse, a run over a multi-item dataset yields run items with real output, latency above zero and cost, each with its own session id and `assistant_id` / `workflow_id`, and no `propagate_attributes` error in the log. This is a manual check recorded on EPMCDME-18890 per branch before its release. (D4)
- AC5: unit tests of both services run against the real `langfuse` SDK, with no `MagicMock()` standing in for the client or the SDK function. They use `create_autospec(langfuse.Langfuse)` (or equivalent) for the client and check that `langfuse.propagate_attributes` is the object the helper uses, with the expected arguments. They also check the client calls the tasks make (`get_dataset`, `Dataset.run_experiment`) against the real signatures. They fail, not skip, when `langfuse` is missing. CI of `codemie` installs the `enterprise` extra (or `langfuse` directly) where these tests run. The implementer confirms how CI installs it and changes it if not. The two assertions on `mock_langfuse.propagate_attributes.call_args` move to the helper.
- AC6: `test_workflow_evaluation_service_import.py` still passes (no top-level `langfuse` import in the services or the helper). With no enterprise package, the helper returns `nullcontext` and the request is refused as before with 503.
- AC7: `evaluate_assistant` / `evaluate_workflow` phase-1 behavior (400 / 404 / 503) is unchanged.
- AC8: tests for a failed workflow execution and a failed assistant handler show the item raises and the experiment continues with later items.

## Non-goals

- NG1: Fixing the LLM proxy `start_span` export (EPMCDME-18280). (story NG1)
- NG2: Changing request or response shapes, endpoints, or the `codemie-sdk` / `codemie-ui` clients. (story NG2)
- NG3: Reporting per-item failures or progress to the `/evaluate` caller; it keeps answering 200 after validation. (story NG3)
- NG4: Adding checks to `codemie-test-harness`. (story NG4)
- NG5: Changing the Langfuse upgrade story (EPMCDME-14346) or its checklist. (story NG5)
- NG6: Defining which release branches are supported. (story NG6)
- NG7: Moving other Langfuse trace paths (agents, workflow LangChain callback) to another mechanism, including changing `get_langfuse_trace_context`. (story NG7)
- Not adding `langfuse` as a direct dependency in `pyproject.toml`, unless step 3 or the CI check shows CI cannot otherwise have it. That would be raised to the user first.

## Decisions

- Shared helper in the Langfuse integration layer over a direct SDK call in each service, answering how the evaluations attach session and id — user, answers AR-1 (story D7).
- Extend neither `get_langfuse_trace_context` nor `get_propagate_attributes_context`, over reusing them, because they take no `metadata` and live in the closed enterprise service (analysis, `dependencies.py:237-262`).
- No-op only when the enterprise package is absent, over catching `ImportError` or any SDK error around the call, because swallowing would hide the same failure again and defeat AC5.
- The assistant evaluation keeps passing its own `session_id`, over relying on the agent path, because the agent path only sets a session when `LANGFUSE_TRACES` is on (`dependencies.py:237-262`, `agents/utils.py:456`), while an evaluation needs only a Langfuse client. The nested same-session case is an assumption, covered by the AC1 manual check.
- Fix on main, then backport to `release/2.49`, `2.64`, `2.67`, `2.70`, over main only (story D2).
- Sweep repeated and reported, not fixed (story D1).
- Manual real-Langfuse check per branch, owned by the person delivering that branch (story D4).
- Check the SDK API by reading the installed package before acceptance (story D5).
- A recorded workflow failure marks the item failed (story D6).

## Assumptions (unverified here)

- `langfuse.propagate_attributes` exists in 4.15.2 and accepts `session_id` and `metadata`; the SDK is not installed in this workspace. Step 3 verifies it, and a different location or signature changes the helper only.
- Nesting `propagate_attributes` with the same `session_id` set by the agent path causes no conflict.
