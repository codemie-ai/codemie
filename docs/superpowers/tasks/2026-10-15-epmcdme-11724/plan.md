# EPMCDME-11724 Iterator Empty List (`next.on_empty`) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** An iterator that resolves an empty list behaves predictably: `on_empty: continue` (default) routes to the first state after the iteration chain; `on_empty: fail` fails the run explicitly.

**Architecture:** New `WorkflowNextState.on_empty`. `continue_iteration` (workflow.py:731) returns a node name (`str`) instead of `[]` when items are empty; `_handle_single_state` (workflow.py:815-832) adds that node to the conditional-edge path map. The post-chain target goes through `get_final_state`, so the finalizer/END routing is reused.

**Tech Stack:** Python, LangGraph 1.1.6, pydantic, pytest.

**Spec:** none (inline requirements); analysis in `technical-analysis.md` beside this file.

Commit per task using the repository's existing convention.

## Acceptance criteria
- Empty iterator list with default config: downstream states run, `ResultFinalizerNode` runs when `enable_summarization_node` is on, run ends SUCCEEDED.
- `next.on_empty: fail`: run ends FAILED with a clear message, never SUCCEEDED.
- `on_empty` accepted by `WorkflowNextState` and `execution_config_schema.yaml` (`fail|continue`, default `continue`); invalid values rejected.
- Non-empty iteration behavior unchanged (TC_IMR_001-018 pass, TC_IMR_016 updated).
- `docs/workflows/04_state_transitions.md` documents the behavior.
- Regression tests: unit plus compiled-graph, with and without `enable_summarization_node`.

## Assumptions (resolved from the analysis)
- "Empty" = resolved `items_to_process == []`: real `[]`, `{"items": []}`, and a missing dict key (`get_iterable_items_by_key`, workflow.py:705-712). The mid-chain branch (`iter_key in state_schema`, :737) wraps one result and is never empty.
- Post-chain target: start at `transition.next.state_id`; while that state's `next.iter_key == iter_key`, follow its `next.state_id` (visited-set guard). The state where the walk stops is the last chain state; the target is its `next.state_id` passed through `get_final_state(..., enable_summarization_node)` (utils.py:284). Resolved lazily, only when the list is empty, from `self.workflow_config.states`.
- If the last chain state routes by `condition`/`switch`/`state_ids`, or a state id is missing, no static target exists. Then `continue` raises the same explicit error as `fail`, with a message that says why. Never silently succeed. Build time never raises (existing workflows keep compiling).
- Nested iteration follows the same rule, driven by the inner transition's `on_empty`. TC_IMR_016 is updated, not deleted.
- Context is forwarded by plain routing: the target runs on the iterator node's graph state (accumulated `context_store` and `messages`). No `Send`.
- Fail error type: new `EmptyIteratorError(Exception)` in `workflows/exceptions.py`. It propagates through `workflow.stream` to `_handle_task_exception` (workflow.py:1248), which gives FAILED.
- Unverified (inference): LangGraph accepts a returned `str` that is a path-map key from a router that otherwise returns `list[Send]`. The Task 3 compiled test confirms it.

## Global Constraints
- Default stays `continue`; `on_empty` has no effect without `iter_key`.
- Logging via `codemie.configs.logger` f-strings. Files keep the Apache license header.
- Test IDs `TC_<AREA>_NNN` with docstrings; new tests in `tests/codemie/workflows/test_iterator_on_empty.py` (TC_IOE_NNN).

## Review Focus
- Chain with 2+ stages sharing `iter_key`: target is the state after the last stage, not the second stage.
- Chain end is `end` with summarization on and off: target is `RESULT_FINALIZER_NODE` or `END`.
- Missing dict key and `{"items": []}` behave like `[]`; non-empty is untouched.
- Chain end uses `condition`: explicit error, not silent success.
- Repro workflow `{"mode":"control"}` still runs `process-item` twice.

---

### Task 1: Schema field and exception

**Files:**
- Modify: `src/codemie/core/workflow_models/workflow_models.py:192` (add field after `iter_key`)
- Modify: `src/codemie/workflows/execution_config_schema.yaml:175` (next to `iter_key`)
- Modify: `src/codemie/workflows/exceptions.py` (append class)
- Test: `tests/codemie/workflows/test_iterator_on_empty.py` (create)

**Interfaces:**
- Produces: `WorkflowNextState.on_empty: Literal["fail", "continue"] = "continue"`; `EmptyIteratorError(Exception)` in `codemie.workflows.exceptions`.

Test-first: yes — `WorkflowNextState(state_id="a", iter_key="k", on_empty="fail")` fails today (field unknown or ignored, so `.on_empty` raises AttributeError); the default must equal `"continue"`, and `on_empty="bogus"` must raise `ValidationError`. Also assert the YAML schema validator (see `workflows/validation/schema.py`) rejects `on_empty: bogus` and accepts `fail`/`continue`.

- [ ] Write the failing model and schema tests (TC_IOE_001-003), run them, see them fail.
- [ ] Add the field with a docstring in the style of `include_in_iterator_context` (workflow_models.py:262-275), the YAML entry `on_empty: {type: string, enum: [fail, continue], default: continue}`, and `EmptyIteratorError`.
- [ ] Run the new tests plus `tests/codemie/workflows/test_backward_compatibility.py`; all pass.

### Task 2: Engine, empty-list routing

**Files:**
- Modify: `src/codemie/workflows/workflow.py:731-791` (`continue_iteration`), `:815-832` (`_handle_single_state`); add helper `_resolve_post_chain_target(self, transition, enable_summarization_node) -> str | None`
- Modify: `tests/codemie/workflows/test_iteration_map_reduce.py:849-879` (TC_IMR_016)
- Test: `tests/codemie/workflows/test_iterator_on_empty.py`

**Interfaces:**
- Consumes: Task 1 field and exception; `get_final_state` from `codemie.workflows.utils.utils`.
- Produces: `continue_iteration(...) -> list[Send] | str` (the `str` is the post-chain node name, only when the list is empty and `on_empty == "continue"`); the signature is unchanged.

Test-first: yes — with `states=[fetch(iter_key=items -> proc), proc(-> summarize), summarize(-> end)]` and `ITER_SOURCE='{"items": []}'`, `continue_iteration` must return `"summarize"`; today it returns `[]`.

- [ ] Write failing unit tests (TC_IOE_004-010):
  - `[]` returns the target.
  - `{"items": []}` and a missing key both return the target.
  - Two-stage chain returns the state after the last stage.
  - Chain end `end` returns `END` when summarization is off, `RESULT_FINALIZER_NODE` when on.
  - `on_empty="fail"` raises `EmptyIteratorError`.
  - Chain end with `condition` raises `EmptyIteratorError`.
  - Non-empty input still returns `Send`s.
- [ ] In `continue_iteration`, after the `isinstance(list)` check (:755-756), add an empty branch. It logs, raises `EmptyIteratorError` when `on_empty == "fail"` or the target is unresolved, and otherwise returns the target. The message names the state id and `iter_key`.
- [ ] In `_handle_single_state`, when `iter_key` is set, resolve the target at build time (swallow resolution failure, which yields `None`) and add it to `transition_nodes` when present. The router lambda is unchanged, so TC_WST_014 stays valid.
- [ ] Update TC_IMR_016: configure `states` on the config mock so the target resolves, and assert the returned target string. Rename it to `..._empty_inner_collection_routes_to_post_chain_target` and update the docstring to say the old contract (`[]`) is intentionally superseded.
- [ ] Run `test_iteration_map_reduce.py`, `test_workflow_state_transitions.py`, `test_iterator_on_empty.py`; all pass.

### Task 3: Compiled-graph regression tests

**Files:**
- Test: `tests/codemie/workflows/test_iterator_on_empty.py`

**Interfaces:**
- Consumes: Task 2 behavior via `WorkflowExecutor.init_workflow_edges` (workflow.py:793).

Test-first: yes — the first case fails on the pre-fix engine because `summarize` and the finalizer never run and the graph ends after `fetch-items`.

- [ ] Build `StateGraph(AgentMessages)` with stub function nodes (`fetch-items`, `process-item`, `summarize`, `RESULT_FINALIZER_NODE`). Wire edges with `executor.init_workflow_edges(graph, real_config)` (patch `WorkflowExecutionService`). `fetch-items` returns `{ITER_SOURCE: '{"items": []}'}` and each stub appends its name to a visited list.
- [ ] Cases (TC_IOE_011-014):
  - Empty list, summarization off: visited is `[fetch, summarize]`.
  - Empty list, summarization on: visited is `[fetch, summarize, finalizer]`.
  - Empty list with `on_empty="fail"`: invoking raises `EmptyIteratorError`.
  - Control, `["alpha","beta"]`: `process-item` runs twice, then `summarize` and the finalizer.
- [ ] If LangGraph rejects `iteration_source` as a non-channel key, use a state schema subclassing `AgentMessages` with that extra field, or a real `TransformNode`. Record which one was used in a test comment. If a returned `str` is rejected, adjust the Task 2 routing here and re-run Task 2 tests.
- [ ] Run the whole file; all pass.

### Task 4: Docs and repro workflow

**Files:**
- Modify: `docs/workflows/04_state_transitions.md` (add an `on_empty` entry under "Iteration Properties" ~:321-327, and fix the notes at :570-580 to state the empty-list rule)
- Modify (optional): `docs/superpowers/tasks/2026-10-15-epmcdme-11724/repro-workflow.yaml` (comments or example for `on_empty: fail`)

Test-first: no — documentation only.

- [ ] Document: `on_empty: continue|fail`, default `continue`. State what counts as empty (`[]`, empty `{"items": []}`, missing key). State the post-chain target rule, including multi-stage chains and finalizer routing. State that an unresolvable target (chain end uses condition/switch) raises an explicit error. Add a short YAML example for each mode.
