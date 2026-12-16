# Technical Research

**Task**: workflow resume subworkflow checkpoint langgraph update_state
**Generated**: 2026-12-03
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-16781 follow-up (доработка). Resume inside a sub-workflow fails with KeyError 'checkpoint_ns': update_state reads the child checkpoint (checkpoint_ns 'sub:...') with the root config. The same happens for a child stopped by interrupt_before. This blocks S1 -> main. A red test already exists: tests/codemie/workflows/test_user_token_stop_real_executor.py, marked xfail strict for 16781 — the fix must remove the xfail. Also add the same kind of test for interrupt_before. Branch EPMCDME-16781_subworkflow-resume is cut from S1 (c7dc4955fa, includes 18242 'Stop a recovered run for the user's sign-in token and resume it'). Ticket context: EPMCDME-16781 'Shared local resume for manual and automatic recovery' (shared resume service; resume_locally; recovery_generation write guard). No tests with more than pytest -n 2.
feature_area: workflow resume subworkflow checkpoint langgraph update_state
run_dir: /Users/oleg_sotnichenko/codemie-dev/codemie-16781sw/docs/superpowers/tasks/2026-12-03-EPMCDME-16781-subworkflow-resume
Repo root: /Users/oleg_sotnichenko/codemie-dev/codemie-16781sw. Find the exact line where update_state is called with the root config, how child checkpoint_ns is built, how the xfail test reproduces, and the minimal fix point. Read-only except for writing technical-analysis.md.

---

## 2. Codebase Findings

### Existing Implementations

Purpose: put the user's resume input into the graph state before a resume.
- `src/codemie/workflows/workflow.py:1332` `WorkflowExecutor._inject_resume_input(workflow, config)` calls `workflow.update_state(config, {...})`. Guard at 1324: `resume_execution and user_input`. Called once, from `_run_workflow_execution` at `workflow.py:1364`. Config comes from `_build_graph_config` (`workflow.py:1281`): `configurable={"thread_id": execution_id}` only. No `checkpoint_ns`, no `checkpoint_id`.
- The parent resume has `inputs=None` and no `user_input`, so no `update_state` runs for the parent. The child resume does: `src/codemie/workflows/nodes/sub_workflow_node.py:87-106` `_resume_child` passes `resume_input = json.dumps(state_schema.get(CONTEXT_STORE_VARIABLE, {}))` (always a non-empty string, `"{}"` at least) to `WorkflowExecutor.create_executor(..., resume_execution=True)` and then calls `child_executor.stream()`. So every child resume reaches `update_state`.

Purpose: store and read the checkpoint.
- `src/codemie/workflows/checkpoint_saver.py:36` `CheckpointSaver`. `put` (103-121) keeps ONE checkpoint per execution row, stores the full LangGraph `metadata` (serialized, plus a definition-update-date key), and returns `{"configurable": {"thread_id", "thread_ts"}}` (no `checkpoint_ns`, no `checkpoint_id`). `get_tuple` (63-83) returns `CheckpointTuple(config=<the config it was given>, checkpoint, metadata)`. `list` (85-101) does the same. `put_writes` is a no-op. The saver ignores `checkpoint_ns` entirely.

How the child `checkpoint_ns` appears (verified in the failing run and in the LangGraph source):
- `SubWorkflowNode.execute` runs the child executor synchronously inside the parent node (`sub_workflow_node.py:81/106/145`). LangGraph propagates its runnable config through context vars, so the child's `stream` runs under the parent's namespace `sub:<task_id>`. The child checkpoint is therefore written with `metadata["parents"]` non-empty. The saver stores that metadata as it is.
- On child resume, `update_state` loads the saved tuple (the saver returns the config it got, which has no ns) and then calls `patch_checkpoint_map(next_config, saved.metadata)` in `langgraph/_internal/_config.py:63-76`. When `metadata["parents"]` is truthy it reads `conf["checkpoint_ns"]` and `conf["checkpoint_id"]`. That is the `KeyError: 'checkpoint_ns'`. For a root run `parents` is `{}`, so the branch is skipped and root resume works.

Purpose: reproduce the failure.
- `tests/codemie/workflows/test_user_token_stop_real_executor.py:359-375` `test_sub_workflow_resume_goes_back_into_the_stopped_child[token|mcp]`, `xfail(strict=True)` with the 16781 reason (359-364). It uses `_sub_workflow_run(kind)` (341-344): parent `before -> sub(child) -> after`, child `c_1 -> c_2 -> c_3`, `c_2` needs the token. Pass 1: `run.go(resume=False)` stops (already covered by `test_sub_workflow_stop_keeps_the_sub_workflow_step_next`, 348-356, green). Pass 2: `run.go(resume=True)` must give `calls == ["c_2","c_3","after"]` and `SUCCEEDED`.
- I ran it with `--runxfail` (token case), single process: it fails. The log shows `KeyError: 'checkpoint_ns'` raised from `workflow.py:1332` (`_inject_resume_input`) via `workflow.py:1364`, inside `langgraph/pregel/main.py:2036 bulk_update_state -> patch_checkpoint_map`. The assertion then reports `['c_1','c_2','c_3','after']`. The child node fails and the parent retry path (the test config has `retry_policy max_attempts 3`) starts the sub-workflow again from c_1. I did not trace that retry in detail. Treat "c_1 reruns" as a symptom of the KeyError, not a second bug, until the fix is in.
- Harness helpers in that file: class `Run` (105-214; `go`, `next_steps`, `status`, patches `init_custom_node`, `WorkflowService.get_workflow` / `create_workflow_execution`, `workflow_pool.acquire`), `_definition`, `_chain`, `_parent_with_sub_workflow` (331). Imports from `tests/codemie/workflows/test_checkpoint_execution.py`: `memory_workflow_db`, `create_execution`, `load_execution`, `config_for`, `checkpoint_for`.

Purpose: stop for `interrupt_before` (the second case in the task).
- `workflow.py:525-527` `_compile_graph` adds `interrupt_before` for states with `interrupt_before=True`, plus a `CheckpointSaver`. `_check_for_interruption` (1405-1425) reads `workflow.get_state(config=graph_config)` and raises `InterruptedException`. `_stop_before_unconfirmed_step` (1370-1382) is the automatic-resume twin. `SubWorkflowNode._handle_child_outcome` (153-165) turns a child `INTERRUPTED` into `InterruptedException(interrupted_state=self.node_name)` and keeps `active_sub_execution_id`. The child resume path is the same `_resume_child` -> `update_state`, so the same KeyError applies. Not run by me.
- No existing test covers a child with `interrupt_before` (grep of `interrupt_before` in `tests/codemie/workflows`: the root-only helper `_interrupt_before_step_3` at test file line 926, `test_checkpoint_execution.py:311/339`, `test_workflow_checkpoint_policy.py`, `test_automatic_resume_confirmation_gate.py`).

Other touched code: `src/codemie/workflows/ownership.py` (`Ownership`, bound into the saver at `workflow.py:466/530/1359`); `workflow.py:1494-1505` resume setup in `on_workflow_start` (inputs `None`, `_acquire_ownership`, `start_progress`, `resume_states`).

### Decisions Already in the Code
- Saver keeps a single checkpoint per execution and ignores `checkpoint_ns`/`checkpoint_id` (`checkpoint_saver.py:103-121`). Namespaces are not a storage key. Alternative (LangGraph's native per-ns checkpoints): none found, reason none found.
- Child runs on its own execution row and its own `thread_id` (`child_execution.execution_id`), not as a LangGraph subgraph of the parent. Parent keeps `active_sub_execution_id` to resume the child (`sub_workflow_node.py:81-84, 161`).
- Stored `metadata["parents"]` (written by LangGraph under the parent's ns) is read back on resume with a config built from `thread_id` only. This is the mismatch. The child executor's config is the same `_build_graph_config` as the root's.
- Resume input is injected through `update_state` with the plain config (`workflow.py:1332`), with no `as_node`.

### Task Statements Checked Against the Code
- "update_state reads the child checkpoint (checkpoint_ns 'sub:...') with the root config": holds. Detail: the config has no `checkpoint_ns` key at all, and the saved metadata `parents` is non-empty (LangGraph source and failing run).
- "The same happens for a child stopped by interrupt_before": holds by code path (same `_resume_child`); not reproduced, no test exists.
- "the fix must remove the xfail": the strict xfail on the `[token]` and `[mcp]` params is at test lines 359-364.

### Consumers of Changed Contracts
Searched `checkpoint_ns`, `update_state`, `get_state`, `CheckpointSaver` in `src`:
- `CheckpointSaver.get_tuple/put/list` consumers: LangGraph itself in every compiled workflow graph (root and child), `workflow.py:530`, `_check_for_interruption`, `_stop_before_unconfirmed_step`, `Run.next_steps` in tests (`graph.get_state(config_for(...))`), and `update_last_checkpoint` (`checkpoint_saver.py:127`).
- `update_state` has one production caller (`workflow.py:1332`). Other `checkpoint_ns` users (`agents/tool_confirmation/*`, `repository/conversation_pause_repository.py`, `conversation_checkpoint_saver.py`) belong to the conversation pause saver, a different class. They do not touch workflow execution rows.
- Test fakes of the saver and of `update_state`: not searched beyond `tests/codemie/workflows`.

### Architecture and Layers Affected
Workflow engine (`workflows/workflow.py` executor), checkpoint persistence (`workflows/checkpoint_saver.py`), sub-workflow node (`workflows/nodes/sub_workflow_node.py`). No API, DB model or migration layer was seen in this path.

### Integration Points
LangGraph (`langgraph/pregel/main.py` `update_state`/`bulk_update_state`, `_internal/_config.py` `patch_checkpoint_map`); `WorkflowService` (execution rows); `Ownership` guard on checkpoint writes (16781 write guard).

### Patterns and Conventions
Real-executor tests use `Run` + `memory_workflow_db`, `parametrize("kind", ["token","mcp"])`, and `# noqa: F811` on the fixture. Test file header carries the Apache licence block.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists (`workflows/langgraph-workflows.md`, `testing/testing-patterns.md`, `quality-gates.md`). Not read for the checkpoint specifics. Not checked for sub-workflow checkpoint notes.

### Architectural Decisions
None found in code comments for sub-workflow checkpoint namespaces.

### Derived Conventions
Per-state flags such as `interrupt_before` come from the YAML state dict (`_definition` accepts `"interrupt_before": True`).

---

## 4. Testing Landscape

### Existing Coverage
`test_user_token_stop_real_executor.py` (about 970 lines, 52 tests): sequential, parallel, iteration, sub-workflow stop (green), sub-workflow resume (xfail), recovered flag in a child, interrupt_before at root level. `test_checkpoint_execution.py` provides the fixtures and the in-memory DB.

### Testing Framework and Patterns
pytest 8.4 with xdist. A single test takes about 85 s wall time here (mostly start-up). Use `-n 2` at most. `-o addopts=""` was needed to run a single test.

### Coverage Gaps
No test for a child stopped by `interrupt_before` then resumed. No test of the saver with a non-empty `checkpoint_ns`.

---

## 5. Configuration and Environment

### Environment Variables
None relevant.

### Configuration Files
`pytest.ini`.

### Feature Flags and Deployment Concerns
`customer_config.is_feature_enabled("subWorkflow")` (`sub_workflow_node.py:72`); the test patches it on. `is_workflow_recovery_enabled` is patched per `go(recovery=...)`.

---

## 6. Risk Indicators

- Speculative: minimal fix points, in order of locality. (1) `checkpoint_saver.py` `put` (103-121): drop or empty `metadata["parents"]` before storing, because the saver keeps one checkpoint per execution row and cannot honour parents anyway. (2) `checkpoint_saver.py` `get_tuple`/`list`: return a config that carries `checkpoint_ns` and `checkpoint_id` (`checkpoint["id"]`). (3) `workflow.py:_build_graph_config` / `_inject_resume_input`: pass a config with `checkpoint_ns=""` for the child's own thread. Option 1 does not fix rows already saved in the DB with non-empty `parents`; options 2 and 3 do. Effects on the shared saver and on the `Ownership` write path were not measured.
- The saver is shared by every workflow graph (root, child, pooled graphs via `workflow_pool`), so any change in `put`/`get_tuple` reaches all workflows with checkpoints.
- Rows written before the fix keep `parents` in stored metadata (`checkpoint_saver.py:103`); a fix only in `put` leaves those runs unresumable.
- Retry path hides the KeyError: the parent re-runs the sub-workflow from `c_1` (observed `calls` list). After the fix, check that the retry does not fire.
- `[mcp]` param of the xfail test not run by me; only `[token]`.
- Test run time about 85 s each; `-n 2` limit.
- Pooled child graph: `workflow_pool.acquire` is patched to `None` in the tests, so the pooled path is not covered.

---

## 7. Summary for Complexity Assessment

The failure is one call: `WorkflowExecutor._inject_resume_input` (`workflow.py:1332`), reached by the child resume in `SubWorkflowNode._resume_child` (`sub_workflow_node.py:87-106`, which always passes a non-empty resume input). The config has only `thread_id`. The child's saved checkpoint metadata carries `parents` set under the parent's `sub:` namespace. LangGraph's `patch_checkpoint_map` then reads a missing `checkpoint_ns` key. The root run is not affected because its `parents` is empty. `CheckpointSaver` ignores namespaces and returns the caller's config unchanged.

The change surface is small: one or two production files (`checkpoint_saver.py`, possibly `workflow.py`) and one test file. The saver is shared by all checkpointed workflows. The interrupt_before child case follows the same path but has no test. Test posture is good: a red real-executor test exists, with helpers (`Run`, `_sub_workflow_run`) that a second test can reuse.

Main risks: shared saver behaviour, rows already stored with `parents`, and the parent retry masking the error. No migration or API change was seen.

---

## 8. External References

None named by the task.
