# Recovered-run token stop (backend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** A recovered run that needs the user's sign-in token stops in `AUTHENTICATION_REQUIRED` (cause `user_token_required`) and resumes from the same step; the MCP stop uses the same re-raise mechanism.

**Architecture:** Take the uncommitted prototype in the tree as the base and bring it to the spec. Both stops re-raise from `BaseNode`; `WorkflowExecutor` marks the run as stopped, not failed. A `ContextVar` flag marks a recovered run. Three call sites raise only when flag on and no USER token.

**Spec:** `spec.md` in this directory (section numbers below are its sections). Research: `technical-analysis.md`.

**Conventions:** Commit per task using the repository's existing convention, key `EPMCDME-18242`. Never stage `.ai-run/sdlc-factory/doctor.json`. Run tests with `pytest -n 2` on the touched files only. No whole-suite gate, no manual or harness run, no push, no MR, no Jira edits (Stage 7 and the caller own them). Base for diff: `origin/EPMCDME-16767_workflow-recovery-pod-loss`.

## Global Constraints

- Payload key `cause`, value `"user_token_required"`, constant `USER_TOKEN_REQUIRED_CAUSE`; `step_kind` in `provider_tool|broker_exchange|mcp_forward`; `error` stays `"authentication_required"`. No token, hash, header or raw tool error text in the payload (AC6).
- MCP payload stays byte-identical (no `cause`).
- No enterprise package change, no UI/SDK change, no new status.

## Review Focus

- `created_by` is None on the execution: owner check fails closed (Task 6 test).
- Client-only token on a recovered run: stop is raised (Task 5).
- Recovered run with an MCP server without token placeholder: `SUCCEEDED` (Task 5).
- Delete-on-completion run survives the stop (Task 8).
- Two concurrent manual resumes (Task 9).

## Plan notes from review (carry into the tasks)

- The old `AUTHENTICATION_REQUIRED` state row stays as history after resume (Task 7 clears only `execution.output`).
- Merge blocker note for MR !4816, a note only, no code: EPMCDME-16781 must land in S1 before S1 goes to main. Put it in the strict xfail reason (Task 8) and in the final digest.

---

### Task 1: Prove the recovered flag reaches tool threads

**Files:** Modify `src/codemie/rest_api/security/user_context.py` (flag `set_recovered_run`, `reset_recovered_run`, `is_recovered_run` already in the prototype; keep). Test: `tests/codemie/workflows/test_recovered_flag_tool_threads.py`.

**Interfaces:** Produces `is_recovered_run() -> bool` readable inside tool threads.

Test-first: yes — three tests, each runs a recovered run through the real tool path of one kind and reads `is_recovered_run()` inside the tool body; fails if it is `False` there.

- [ ] Write `test_flag_visible_in_provider_tool_thread`, `..._broker_exchange_thread`, `..._mcp_forward_thread`. Each uses the real agent tool invocation path of that kind (provider tool via `provider_api_client`, broker via `broker_token_exchange_provider`, MCP via `MCPToolkitService`/`service/mcp/toolkit.py` tool run), executor built with `automatic_resume=True`. Assert `True` inside the tool, `False` after the root run ends.
- [ ] Run `pytest -n 2 tests/codemie/workflows/test_recovered_flag_tool_threads.py`. If red for a kind: in `workflow.py` pass the flag to the tool thread the way the user is passed today (find with grep for where `user` / `set_current_user` is propagated to threads) and keep the test as the pin.
- [ ] Green on all three before any later task. Commit.

### Task 2: Stop exceptions, re-raise in BaseNode and executor

**Files:** Modify `src/codemie/core/exceptions.py` (`:146-213`), `src/codemie/workflows/nodes/base_node.py` (`:305-307`, `_handle_mcp_auth_required` `:467-483`, `_handle_execution_exception`), `src/codemie/workflows/workflow.py` (`_execute_workflow_stream` ~`:1168`, `:1203`). Tests: `tests/codemie/workflows/test_mcp_auth_required_storage.py:118,:143`, `tests/enterprise/mcp_auth/test_authentication_required_payload.py:89,:121`, `tests/codemie/workflows/test_base_node_lifecycle.py` (~`:1979`), `tests/codemie/workflows/test_auth_required_checkpoint_position.py`.

**Interfaces:** Produces `UserTokenRequiredException(payload)` (not a subclass of the MCP one, `RETRYABLE=False`), `RETRYABLE=False` on `MCPAuthenticationRequiredException`, `RUN_STOP_EXCEPTIONS = (MCPAuthenticationRequiredException, UserTokenRequiredException)`, `parse_stop_cause(output: str | None) -> str | None` next to `USER_TOKEN_REQUIRED_CAUSE`.

Test-first: yes — MCP stop test expects `pytest.raises(MCPAuthenticationRequiredException)` and `next == (step_2,)` after the stop; fails while the node returns `{NEXT_KEY:[END_NODE]}`.

- [ ] Change the existing tests per spec section 2 table (use `pytest.raises`, keep all payload and `record_transition` asserts; leave `test_base_node_lifecycle.py:986` alone). Rewrite the checkpoint-position test to the new behaviour: after an MCP stop `next == (step_2,)`, `step_3` did not run, resume runs `step_2` and `step_3` only.
- [ ] Add tests: `UserTokenRequiredException.RETRYABLE is False` and MCP subclasses inherit it; `custom_retry_on` (`workflow_models.py:362-383`) returns False for both; `parse_stop_cause` for valid, missing key, non-JSON, None.
- [ ] Implement: one `except RUN_STOP_EXCEPTIONS` branch in `BaseNode._call_node` before generic `except Exception`: call the handler, re-raise, remove the `END_NODE` return. In `_execute_workflow_stream` one `except RUN_STOP_EXCEPTIONS` sets `workflow_succeeded = True`. Replace inline `payload.get("cause")` in `workflow_execution_service.py` (~`:516`) with `parse_stop_cause`. Align prototype `payload["error"]` to `cause`.
- [ ] Run the touched tests; commit.

### Task 3: Pass-through sites

**Files:** Modify `agents/langgraph_agent.py` (`:760,:797`), `agents/agent_node.py` (`:352`), `agents/assistant_agent.py` (`:496,521,553,652,706`), `service/mcp/toolkit_service.py` (`:417`, `:899-900`, `:1949-1950`; leave the probe at `:694`), `service/mcp/toolkit.py:185` (MCPTool execution `except Exception`). Tests: `tests/codemie/agents/test_mcp_auth_required_propagation.py`, new `tests/codemie/service/mcp/test_stop_not_wrapped.py`.

Test-first: yes — for both exception types, a stop raised inside MCP tool load and inside MCP tool execution propagates unwrapped; fails because the `except Exception` wraps it into `MCPToolLoadException`/failed result.

- [ ] Grep every `except MCPAuthenticationRequiredException` and `isinstance(..., MCPAuthenticationRequiredException)` under `src/`; classify run path vs not (routers, mcp_tester are not). At run-path sites use `RUN_STOP_EXCEPTIONS` (`isinstance(e, RUN_STOP_EXCEPTIONS)` form). Re-read each site before editing.
- [ ] Add one new-type case to the agent-layer propagation tests; `_handle_execution_exception` unwraps `original_exc` for the tuple.
- [ ] Run tests; commit.

### Task 4: SubWorkflowNode parent stop

**Files:** Modify `src/codemie/workflows/nodes/sub_workflow_node.py` (`_handle_child_outcome` ~`:169`). Test: `tests/codemie/workflows/nodes/test_sub_workflow_stop.py`.

Test-first: yes — child ends `AUTHENTICATION_REQUIRED` with cause `user_token_required` raises `UserTokenRequiredException` in the parent; child with an MCP payload raises `MCPAuthenticationRequiredException`; `active_sub_execution_id` is kept.

- [ ] Write both tests, then implement with `parse_stop_cause(child output) == USER_TOKEN_REQUIRED_CAUSE`. Commit.

### Task 5: `has_user_token` and the three detection points

**Files:** Modify `service/security/principal_token_resolver.py` (new helper near `:45`), `service/provider/provider_api_client.py` (`_get_auth_credentials`, after the `is_local` and scheduler fallback), `service/security/token_providers/broker_token_exchange_provider.py` (~`:241`), `service/mcp/toolkit_service.py` (`_add_user_token_if_needed` `:1906`, warning branches `:1932-1934`, `:1947-1948`, re-raise next to `BrokerAuthRequiredException` `:1949`). Check `service/security/oidc_token_exchange_service.py` `get_exchanged_token` keeps principal type. Tests: `tests/codemie/service/provider/test_provider_api_client_recovered.py`, `tests/codemie/service/security/test_broker_recovered.py`, `tests/codemie/service/mcp/test_user_token_placeholder_recovered.py`.

**Interfaces:** Produces `has_user_token(user=None) -> bool` (true only for principal type `USER`). Uses `get_token_with_principal_type_for_current_user()` (`token_exchange_service.py:151`) at the placeholder fill.

Test-first: yes — per kind: flag on and no token raises `UserTokenRequiredException` with `cause` and the right `step_kind`; flag on with only a client token raises; flag off keeps today's `ValueError` / `None` / warning.

- [ ] Write the tests per kind (3 x: no token, client token, flag off). Add: recovered run with an MCP server that has no placeholder and no token ends `SUCCEEDED` (binding-hash function `:528` untouched). Add: the payload carries no token or tool error text (AC6 point on payload).
- [ ] Implement `has_user_token` and the three raises with payload built from constants only. Run; commit.

### Task 6: Owner-only resume

**Files:** Modify `src/codemie/rest_api/routers/workflow_executions.py` (`resume_workflow_execution` `:432`, after `validate_execution_workflow` `:457`). Tests: `tests/codemie/rest_api/routers/test_resume_workflow_execution.py` (`test_owner_only_resume_*`).

Test-first: yes — another user with READ resuming an `AUTHENTICATION_REQUIRED` run gets 403 (`{"error":{"message","details","help"}}`) and no executor is built; fails because resume is accepted today.

- [ ] Tests: owner accepted; other user 403 with no executor; other user on `INTERRUPTED` accepted; `created_by=None` on `AUTHENTICATION_REQUIRED` gives 403 (decision: fail closed); a run started through the real start handler has `created_by` set (grep where `created_by` is set and name the paths in the commit body).
- [ ] Implement the check with message "Only the run owner can resume this execution" and the help text from spec section 5. Commit.

### Task 7: Clear output after resume

**Files:** Modify `service/workflow_execution/workflow_execution_service.py` `finish()` (before the history update). Tests: `tests/codemie/service/workflow_execution/test_workflow_execution_service.py`.

Test-first: yes — after resume to `SUCCEEDED` (token stop and MCP stop, real resume path) `execution.output is None`, the assistant message is empty and the materialized history shows the last step output; fails while the stop payload stays in the field.

- [ ] Tests (a) token stop, (b) MCP stop (read stop output before `resume_states`; the AUTHENTICATION_REQUIRED row is not rewritten by it), (c) normal run, same three asserts, (d) non-stop output is kept.
- [ ] Implement: on `SUCCEEDED`, if `execution.output` equals the output of an `AUTHENTICATION_REQUIRED` state of this execution, set `None`. Remove the prototype copy of the last step output. Commit.

### Task 8: Real-executor behaviour tests

**Files:** Modify `tests/codemie/workflows/test_user_token_stop_real_executor.py`. Source changes only if a test finds a defect.

Test-first: no — pinning tests; behaviour comes from Tasks 2-7. Any red test is fixed in the owning code, not weakened.

- [ ] Add or keep for both stop kinds: sequential, first-step and iteration workflows (`next == (step_2,)`, later steps not run, `release_interruption` once, resume runs `step_2` to the end, `step_1` not repeated, `SUCCEEDED`; iteration producer not repeated); `test_stopped_step_runs_once_for_both_kinds`.
- [ ] Flag tests (spec section 3): reaches sub-workflow steps and resets after the root; off for a non-recovered run and its child; a second recovery sets it again; recovered stop in a child stops the parent.
- [ ] `test_delete_on_completion_run_survives_the_stop` (row, states, checkpoint kept; resume to `SUCCEEDED`, then normal delete).
- [ ] `test_parallel_branch_stop_repeats_the_whole_parallel_step`.
- [ ] `test_sub_workflow_resume_goes_back_into_the_stopped_child` as `xfail(strict=True)`, reason: "EPMCDME-16781 (merge blocker for S1 to main, MR !4816)"; MCP stop in child reaches the parent.
- [ ] AC6: assert the test token string is absent from checkpoint, state rows, execution row and recovery record at (a) after the stop, (b) after a resume to `SUCCEEDED` with a known token on the resuming `User`, (c) after a resume that stops again.
- [ ] AC1/AC5: recovered run ends `AUTHENTICATION_REQUIRED`, not `FAILED`; recovered run with no token step ends `SUCCEEDED`. Run with `pytest -n 2`; commit.

### Task 9: Real-Redis and detector tests

**Files:** Modify `tests/enterprise/workflow_recovery_service/test_auth_required_resume_real_redis.py`; add the detector case to the existing detector test file under `tests/enterprise/workflow_recovery_service/` (find it; spec cites `detector.py:153`).

Test-first: no — pins existing enterprise behaviour (no package change); a red test is an escalation, not a code fix here.

- [ ] Real Redis: after `finish()` on this status `manual_resume_claim` from another pod applies (generation 2); second stop and resume gives generation 3; record has no owner and no expiry.
- [ ] Two-caller race: two concurrent manual resumes, one wins, the other is refused; verify against the pinned package that `proceed_if_refused` returns `True` for a non-active status.
- [ ] Detector test: a record with `owner_pod_id is None` is skipped (AC8).
- [ ] Run; commit.
