# EPMCDME-16781 Sub-workflow resume Implementation Plan

> Commit per task using the repository's existing convention, subject prefixed `EPMCDME-16781:`. One MR into `EPMCDME-16767_workflow-recovery-pod-loss`, not draft. Run pytest with `-n 2` at most; never run the harness. Each test run is about 85 s, so run only the targeted tests.

**Goal:** Resume of a child workflow stopped inside a sub-workflow goes back into the child and no longer raises `KeyError: 'checkpoint_ns'`.

**Architecture:** The child checkpoint is stored with `metadata["parents"]` set (the child ran under the parent's `sub:<id>` namespace). `update_state` then calls langgraph `patch_checkpoint_map`, which reads `checkpoint_ns` and `checkpoint_id` from a config that has only `thread_id`. Fix at the config used for `update_state`, so rows already stored with `parents` stay resumable. `CheckpointSaver` stays unchanged (it is shared by all checkpointed workflows).

**Tech Stack:** Python 3.12, langgraph, pytest.

**Spec:** none (sdlc-light). Research: `technical-analysis.md` in this directory.

## Acceptance criteria

- [ ] Resuming a sub-workflow whose child stopped for a missing user token or MCP token (`[token]`, `[mcp]`) re-enters the child: calls are `["c_2","c_3","after"]`, status `SUCCEEDED`, and `c_1` is not called again.
- [ ] The same holds for a child stopped by `interrupt_before` on `c_2`.
- [ ] The `xfail(strict=True)` marker for 16781 is removed from `test_sub_workflow_resume_goes_back_into_the_stopped_child`.
- [ ] Root-workflow resume (empty `parents`) behaves as before.
- [ ] No change to `CheckpointSaver`, routes or OpenAPI.

negative-constraints: "No change to routes/OpenAPI" is honored by Task 1 (touches `workflow.py` and tests only). "Keep existing rows resumable" is honored because the fix does not depend on how rows were written.

---

### Task 1: Resume the child with a namespace-aware config

**Files:**
- Modify: `src/codemie/workflows/workflow.py:1322-1338` (`_inject_resume_input`)
- Test: `tests/codemie/workflows/test_user_token_stop_real_executor.py:359-375` (remove xfail), plus one new test next to it

**Test-first:** yes — `test_sub_workflow_resume_goes_back_into_the_stopped_child[token|mcp]` fails with `KeyError: 'checkpoint_ns'` from `workflow.py:1332`; the new `interrupt_before` test fails the same way.

- [ ] **Step 1: Add the interrupt_before test.** In the same file, after the existing resume test, add `test_sub_workflow_resume_goes_back_into_child_stopped_by_interrupt_before`. Build it from `_sub_workflow_run` and `_interrupt_before_step_3` (file line ~926): child `c_1 -> c_2 -> c_3`, with state `c_2` carrying `"interrupt_before": True` (via `_definition`). Pass 1: `run.go(resume=False)` ends interrupted with the sub-workflow step still next. Pass 2: `run.go(resume=True)`. Assert child calls are `["c_2","c_3"]` (no repeated `c_1`), parent calls end with `"after"`, and status is `SUCCEEDED`. If the node needs a confirm step on resume, follow what `_interrupt_before_step_3` does for the root case.
- [ ] **Step 2: Remove the xfail** (lines 359-364) from the existing resume test, and add an assertion that `c_1` appears exactly once in the recorded calls over both passes.
- [ ] **Step 3: Run RED.** `poetry run pytest -n 2 -o addopts="" tests/codemie/workflows/test_user_token_stop_real_executor.py -k "goes_back_into" ` — expect 3 failures (`KeyError: 'checkpoint_ns'`).
- [ ] **Step 4: Fix.** In `_inject_resume_input`, call `workflow.update_state` with a copy of `config` whose `configurable` also has `checkpoint_ns=""` (the child owns its own thread, so its namespace is root) and, if `patch_checkpoint_map` in `langgraph/_internal/_config.py:63-76` also reads it, `checkpoint_id` set from the saved checkpoint (`workflow.get_state(config).config` or the stored checkpoint `id`). Do not change `_build_graph_config` or `CheckpointSaver`. Check that `update_state` writes the new checkpoint through the saver the same way as before (one row, ownership guard intact).
- [ ] **Step 5: Run GREEN.** Same command as Step 3 — expect 3 passed. The parent retry must not fire (no repeated `c_1`).
- [ ] **Step 6: Regression run.** `poetry run pytest -n 2 -o addopts="" tests/codemie/workflows/test_user_token_stop_real_executor.py tests/codemie/workflows/test_checkpoint_execution.py` — expect all green. Then run `make ruff` per `.ai-run/guides/quality-gates.md`.
