# Spec: a run that needs the user's sign-in token stops and resumes (backend)

Ticket: EPMCDME-18242. Parent: EPMCDME-18224. UI child: EPMCDME-18241 (reads the cause contract in section 1).
Lands in S1: a sub-MR into `EPMCDME-16767_workflow-recovery-pod-loss` (MR !4816), not into main. Base for diff, review and checks: `origin/EPMCDME-16767_workflow-recovery-pod-loss`.
Sources: `story.md` (AC1-AC10, D1-D10, NG1-NG3), `technical-analysis.md`, `probe-prototype.diff`.
SDK status comes from SDK PR #75 (dependency, no work here).

## 1. Cause contract (hard requirement for the UI child)

A stop for a missing user token is an `AUTHENTICATION_REQUIRED` stop. Its cause is in the stop payload.

- **Where**: the stop payload is a JSON string. The backend writes the same string to `WorkflowExecution.output` and to the output of the stopped step (`base_node.py` `_handle_mcp_auth_required`; `workflow_execution_service.py` `mark_authentication_required`). The REST response of the execution GET is `WorkflowExecutionResponse` (`core/workflow_models/workflow_execution.py:664`); it carries `output: Optional[str]` (added in this MR; the table row `WorkflowExecution` already had it). The UI reads the execution `output`, parses it as JSON, and reads the top-level key `cause`. No new status.
- **Field**: top-level key `cause`. Constant in code: `USER_TOKEN_REQUIRED_CAUSE` (`core/exceptions.py:163`). Every reader in the backend uses this constant, not the literal. One helper `parse_stop_cause(output)` sits next to the constant; `workflow_execution_service.py` (now `:516`) and `sub_workflow_node.py` (now `:169`) both use it, so the JSON is parsed in one place. (The prototype parses `payload.get("cause")` inline at those two places; the helper replaces them.)
- **Allowed value now**: `"user_token_required"`.
- **Rule**: key `cause` absent, or any value the client does not know = MCP sign-in request. The UI branches on `cause === "user_token_required"` only. An MCP stop never has the key `cause`.
- **Checked in the code**: `parseMCPAuthRequiredErrorPayload` (`codemie-ui/src/utils/mcpAuth.ts:122`) returns `null` when `servers` is not an array. The new payload has no `servers`, so that function returns `null` for it. Nothing more is claimed about the old UI. Backend (EPMCDME-18242) and UI (EPMCDME-18241) go out together.
- **Why `cause`, not `error`**: MCP payloads already use the top-level `error` with several values (`authentication_required`, `post_auth_401`, `scope_escalation_config_error`). A new key cannot clash with them. The prototype used `payload["error"]`; it is aligned to `cause` before commit.

Example (full payload):

```json
{
  "error": "authentication_required",
  "cause": "user_token_required",
  "step_kind": "provider_tool",
  "node_name": "step_2"
}
```

- `step_kind`: `provider_tool` | `broker_exchange` | `mcp_forward`. Informative. An unknown value is ignored.
- `node_name`: added by BaseNode, as for MCP. When a sub-workflow passes a child stop up, `node_name` is the name of the sub-workflow node (BaseNode overwrites it).
- `error`: kept as `"authentication_required"`.
- The payload must NOT contain a token, a token hash, a header, a URL with a credential, or the raw text of a tool exception (AC6). The three producers build it from constants only.

## 2. One stop mechanism for both kinds of stop (AC9)

**Today (run, not assumed)**: `BaseNode._call_node` catches `MCPAuthenticationRequiredException`, writes the stop and returns `{NEXT_KEY: [END_NODE]}`. `evaluate_conditional_route` ignores `NEXT_KEY` on a simple transition, so the graph runs on: the next steps execute, the checkpoint is finished (`next == ()`), and a resume does nothing. Test that shows it today: `tests/codemie/workflows/test_auth_required_checkpoint_position.py`.

**New**: both stops re-raise. The exception leaves the node, the graph stops, and the stopped step stays as `next` in the checkpoint. A resume runs that step again and goes on.

1. `core/exceptions.py`: `UserTokenRequiredException(payload)` (`:166`, `RETRYABLE = False` already in the prototype). It is NOT a subclass of `MCPAuthenticationRequiredException` (`:146`). `RETRYABLE = False` is added on `MCPAuthenticationRequiredException` too; subclasses, for example `GitLabAuthRequiredException` (`:181`), inherit it. Reason: once the MCP stop leaves the node, the node retry policy (`workflow_models.py:362-383`; `custom_retry_on` honours `RETRYABLE is False` at `:367`; up to 10 attempts) would run the step again. Also in this file: one tuple `RUN_STOP_EXCEPTIONS = (MCPAuthenticationRequiredException, UserTokenRequiredException)`. Every site below uses the tuple, so a future stop type is added in one place.
2. `BaseNode._call_node`: one `except RUN_STOP_EXCEPTIONS` branch before the generic `except Exception`. It calls `_handle_mcp_auth_required` (state and execution get `AUTHENTICATION_REQUIRED`, payload as in section 1) and re-raises. The `return {NEXT_KEY: [END_NODE]}` for this case is removed.
3. `WorkflowExecutor._execute_workflow_stream` (`workflow.py`): one `except RUN_STOP_EXCEPTIONS` branch (prototype: `:1168`) sets `workflow_succeeded = True`. The existing `finish()` then keeps `AUTHENTICATION_REQUIRED` and calls `release_interruption`. **Delete-on-completion (checked in the code)**: with `workflow_succeeded = True` and `stopped = False`, the `finally` block (`workflow.py:1188-1195`) calls `_auto_delete_execution` when `delete_on_completion` is set. That function returns without a delete unless the status is `SUCCEEDED` or `FAILED` (`workflow.py:1563-1570`). `AUTHENTICATION_REQUIRED` is neither, so the execution is NOT deleted: the review finding AR-2 does not hold for the execution row. No guard is added in `_auto_delete_execution`. A test pins it (section 5). The same `finally` block also calls `clear_workflow_trace_context` and `VirtualAssistantService.delete_by_execution_id` (`:1194-1195`); an `INTERRUPTED` run goes through the same lines today and a resume builds them again, so no change.
4. `SubWorkflowNode._handle_child_outcome`: a child that finished `AUTHENTICATION_REQUIRED` makes the parent stop too. With `parse_stop_cause(child output) == USER_TOKEN_REQUIRED_CAUSE` the parent raises `UserTokenRequiredException`; without it, `MCPAuthenticationRequiredException`. `active_sub_execution_id` stays. (AC9 says "any workflow step"; a child MCP stop that let the parent run on would break it.)
5. Pass-through sites. The new exception type must not be wrapped into a failed result at any layer that today re-raises the MCP exception. All sites use `RUN_STOP_EXCEPTIONS`:
   - agent layers: `langgraph_agent.py`, `agent_node.py`, `assistant_agent.py` (list in the analysis, section 2); `_handle_execution_exception` unwraps `original_exc` for it.
   - MCP toolkit layer, `toolkit_service.py`: the re-raise at `:899-900` (before the generic `except` at `:905` that wraps into `MCPToolLoadException`); the `except MCPAuthenticationRequiredException` at `:417`; the placeholder fill re-raise at `:1949-1950` (section 4, row 3). The discovery probe at `:694` returns `None` for a stop and is left as it is: it is not a run path. The plan task re-reads each site before the edit. Without these a stop raised during tool load is wrapped, and the MCP-forward kind ends `FAILED`.
   - Test: a stop raised inside MCP tool load is not wrapped, for both exception types.

**Existing tests that expect `{NEXT_KEY: [END_NODE]}` for an MCP stop, and how they change**

| Test | Today | Change |
|---|---|---|
| `tests/codemie/workflows/test_mcp_auth_required_storage.py:118` and `:143` | `result = node({})`, `assert result == {NEXT_KEY: [END_NODE]}` | `with pytest.raises(MCPAuthenticationRequiredException)`; all payload and `finish_state` / `mark_authentication_required` asserts stay. |
| `tests/enterprise/mcp_auth/test_authentication_required_payload.py:89` and `:121` | same | same. The payload asserts stay (MCP payload is byte-identical, no `cause`). |
| `tests/codemie/workflows/test_base_node_lifecycle.py` near `:1979` (`test_transition_recorded_when_mcp_auth_required`) | `node(state_schema)` returns | wrap the call in `pytest.raises`; the `record_transition` assert stays (it must still run on the stop path). |
| `tests/codemie/workflows/test_base_node_lifecycle.py:986` | `{NEXT_KEY: [END_NODE]}` for a generic failure (`fail()`) | not an MCP stop; unchanged. |
| `tests/codemie/workflows/test_auth_required_checkpoint_position.py` | documents the old behaviour (MCP stop ends the graph, resume repeats nothing) | becomes an ordinary test: after an MCP stop `next == (step_2,)`, `step_3` did not run, resume runs `step_2` and `step_3` only. |
| Agent-layer tests (`tests/codemie/agents/test_mcp_auth_required_propagation.py`, `test_langgraph_truncation.py`) | expect the MCP exception to propagate | unchanged; one case is added for the new type. |

This is a deliberate change of behaviour for everybody: after an MCP stop the following steps no longer run, and the stopped step runs once (no node retry).

## 3. Recovered run (D6) and the flag

**Definition (D6, decision 4)**: a run that automatic recovery restarted, on every restart (also a second recovery). Code: `WorkflowExecutor.automatic_resume`, set only by `service/workflow_recovery/automatic_resume.py`. Manual resume and operator resume build the executor without it.

**Flag**: a `ContextVar` in `rest_api/security/user_context.py` (`set_recovered_run`, `reset_recovered_run`, `is_recovered_run`). Only the ROOT run sets it, from `automatic_resume`. A child executor of a sub-workflow runs on the parent's thread and context and enters the same `_execute_workflow_stream`; it finds the flag set, sets nothing, gets no reset token, and so resets nothing. The root resets it when the run ends (`workflow.py:1203`). A flag cleared in the child's `finally` would be lost for the rest of the parent; this is why the child does not reset it.

Tests (real executor, `test_user_token_stop_real_executor.py`):
- `test_recovered_flag_reaches_a_step_inside_a_sub_workflow_and_is_reset_after_the_root`: the flag is visible to steps of the child; it is reset after the root.
- `test_flag_is_off_for_a_run_that_is_not_recovered_and_for_its_sub_workflow`: a run without `automatic_resume` has the flag off, also in the child.
- `test_recovered_stop_inside_a_sub_workflow_stops_the_parent`: a step in the child has no token; the stop reaches the parent, `next == (sub,)`, status `AUTHENTICATION_REQUIRED`, later steps did not run.
- A second recovery of the same run sets the flag again (the flag is per executor, not stored).

**Tool threads (proven in the plan, by a test, once per kind)**: the three call sites run deep inside tools, possibly on other threads. A `ContextVar` is not copied to a new thread by default. The plan opens with three tests, one for each kind (provider tool, broker exchange, MCP forward): a recovered run, a tool executed through the real tool path of that kind, `is_recovered_run()` read inside the tool thread. If it is `False` there, the executor passes the flag the way it passes the user today, and the test pins that. No detection point is written before its test is green.

## 4. The three detection points

A call site raises only when the flag is on AND there is no user token.

**"No user token" (defined)**: `resolve_current_bearer_token(user)` (`service/security/principal_token_resolver.py:45`) returns `(None, None)`, or a token whose principal type is `USER` or `CLIENT` (`:58-64`). Only a token with principal type `USER` counts as a user token. A client-access token does NOT count: the run must not go on as the application identity for a user-started run. One helper `has_user_token(user)` in that module returns `principal_type == PrincipalType.USER`; the three sites use it. At the placeholder fill (row 3) the token comes from `token_exchange_service.get_token_for_current_user()`, which drops the principal type; there the site reads `get_token_with_principal_type_for_current_user()` (`token_exchange_service.py:151`) and applies the same rule. On the OIDC audience path (`oidc_token_exchange_service.get_exchanged_token`) the plan task checks that a client principal is told apart too. Test per kind: recovered flag on, only a client token present: the stop is raised.

| Kind | Place | "No user token" signal today | New behaviour on a recovered run |
|---|---|---|---|
| Provider tool, bearer | `provider_api_client.py` `_get_auth_credentials` (after the `is_local` mock return and the scheduler fallback) | plain `ValueError(NO_AUTH_TOKEN_MSG)` | raise `UserTokenRequiredException`, `step_kind=provider_tool` |
| Broker exchange | `broker_token_exchange_provider.py` (the branch that returns `None` without a token) | returns `None` | raise, `step_kind=broker_exchange` |
| MCP with token forwarding | `toolkit_service.py` `MCPToolkitService._add_user_token_if_needed` (`:1906`), the code that fills the user-token placeholder; it runs only when `_has_token_placeholder(headers)` is true (`:1924`) | no current user: warning and return (`:1932-1934`); no token: warning and continue (`:1947-1948`) | raise, `step_kind=mcp_forward`, in the two warning branches (and when the token is a client token). The `except Exception` below (`:1951`) must not swallow it: add the stop to the re-raise next to `BrokerAuthRequiredException` (`:1949`). |

The shared function `_get_current_session_binding_hash` (`toolkit_service.py:528`, called at lines 293 and 317 for every MCP server whatever its auth mode) is NOT a detection point and keeps returning `None`. Raising there would stop every recovered run that uses any MCP server. Test (AC5): a recovered run with an MCP server that has no token placeholder and no token ends `SUCCEEDED`.

Normal request without a token and operator resume keep today's behaviour at all three places (AC7). A recovered run that never reaches such a step is unchanged (AC5). Each kind has its own unit test (AC1).

## 5. Resume (AC3, AC4, D8)

Manual resume builds the executor with the requester's `User`, so the current token is in place.

**Owner-only resume (AC10, D10; user decision, answers AR-1)**: resume of an execution in `AUTHENTICATION_REQUIRED` is allowed only for the run owner. Today the handler `resume_workflow_execution` (`rest_api/routers/workflow_executions.py:432`) checks only `READ` on the workflow config (`:445`) and then builds the executor with the requester (`:489`). Another reader would run the rest of the run with his own token. New check, in the same handler right after `validate_execution_workflow(execution, ...)` (`:457`), before any work: when `execution.overall_status == AUTHENTICATION_REQUIRED` and `execution.created_by` is `None` or `execution.created_by.user_id != user.id` (same rule as `WorkflowExecution.is_owned_by`, `workflow_execution.py:627-628`, plus the `None` case), raise `ExtendedHTTPException(code=403, message="Only the run owner can resume this execution", details=<execution id and the reason>, help="Ask the user who started the run to sign in and resume it.")`. The response body has the usual shape `{"error": {"message", "details", "help"}}`. Resume for every other status is unchanged. No admin exception (not decided; out of scope). Tests (router level, `test_owner_only_resume_*`): owner resumes an `AUTHENTICATION_REQUIRED` run (accepted); another user with READ gets 403 and no executor is built; the same other user resumes an `INTERRUPTED` run (accepted, unchanged).

- Real Redis, `tests/enterprise/workflow_recovery_service/test_auth_required_resume_real_redis.py`: after `finish()` on this status, `manual_resume_claim` from another pod is applied (generation 2); a second stop and resume works (generation 3). The record has no owner and no expiry after the stop. Two concurrent manual resumes: one test with two callers; one wins, the other gets the refusal (`proceed_if_refused` returns `True` for a non-active status; the plan task verifies this against the pinned enterprise package). No enterprise change; D7 is not triggered (AC4, AC8).
- Real executor, `test_user_token_stop_real_executor.py`: sequential, first-step and iteration workflows. After the stop `next == (step_2,)`, later steps did not run, status `AUTHENTICATION_REQUIRED`, `release_interruption` is called once. Resume runs `step_2` to the end only; `step_1` does not repeat; final status `SUCCEEDED`. Iteration: the producer does not repeat and the worker runs for all items. The MCP stop gets the same tests (AC9). Each stopped step has a run counter: for both kinds the stopped step runs once before the stop (`test_stopped_step_runs_once_for_both_kinds`; no node retry).
- Delete-on-completion (`test_delete_on_completion_run_survives_the_stop`): a run with `delete_on_completion` stops; the execution row, its states and the checkpoint still exist; resume runs to `SUCCEEDED`; only then the existing delete-on-completion logic applies. This pins section 2 step 3.
- Sub-workflow with an MCP stop in the child: the stop reaches the parent (`next == (sub,)`, status `AUTHENTICATION_REQUIRED`). The resume is the known limit of section 10; the combination is named in section 12.

**AC8**: the automatic detector skips a record with `owner_pod_id is None` (`detector.py:153`). Test: a detector test for an ownerless record, plus the real-Redis test.

**AC6**: a test serializes the checkpoint, the state row, the execution row and the recovery record and asserts the test token string appears in none of them. It runs at three points: (a) after the stop (the token never existed there); (b) after a resume that ends `SUCCEEDED`, with a known test token on the resuming `User`; (c) after a resume that stops again. Points (b) and (c) are the ones that can catch a leak.

## 6. Output after resume (no stop payload is left)

**How `execution.output` is set for a normal run (read from the code)**: `finish()` on success does not write `execution.output`. The field is written in two places only: `fail()` (the error text) and `mark_authentication_required` (the stop payload). For a run that succeeds with no stop, `execution.output` stays empty (`None`), and `_update_assistant_response_in_history(self.workflow_execution.output)` writes an empty message (`assistant_message.message = assistant_response or ""`). The readers fill the gap themselves: `history_materializer._resolve_execution_output` falls back to the thoughts and then to the last state output; `workflow_execution_history_formatter._get_workflow_output` falls back to the last state output.

So a resumed run must end like a normal run: **`execution.output` empty and the history message empty**, and the readers show the output of the last step. It must not hold the last step output copied into the field (the prototype did that; it is a different shape from a normal run and is dropped).

**Rule**: in `finish()`, when the run reaches `SUCCEEDED` and `execution.output` equals the output of a state of this execution whose status is `AUTHENTICATION_REQUIRED` (the stop writes the same string to both), set `execution.output = None` before the history update. This covers both kinds of stop without reading the shape of the payload (MCP payloads have several shapes). Any other output (an edited output, an error text) stays.

Tests: after resume to `SUCCEEDED`: (a) token stop, (b) MCP stop: `execution.output` is `None`, the assistant history message is empty, and the materialized history shows the output of the last step. Both go through the real resume path; the test reads the stop output before `resume_states` changes any state row and compares it with the stored output, so the comparison does not depend on a row that resume already rewrote. (c) a normal run with no stop: the same three asserts, so the shape is pinned against the normal case. (d) an output that is not a stop payload is kept.

## 7. Test plan

| AC | Test |
|---|---|
| AC1 | One unit test per kind (section 4): flag on, no token: raise with `cause` and `step_kind`. Per kind: flag on, only a client token: raise. One real-executor test: the run ends `AUTHENTICATION_REQUIRED`, not `FAILED`. Three tool-thread flag tests (section 3). A stop inside MCP tool load is not wrapped (section 2 step 5). |
| AC2 | Payload test for `cause`, `step_kind`, `node_name`; a test that an MCP stop has no `cause`. |
| AC3 | Real-executor tests (section 5); each done step has a counter and the test fails if it grows. Owner-only resume tests `test_owner_only_resume_*` (section 5; AC10 also). |
| AC4 | Real-Redis test, with the two-caller race case (section 5). |
| AC5 | Recovered run with no token step ends `SUCCEEDED`; recovered run with an MCP server that has no placeholder ends `SUCCEEDED` (section 4). |
| AC6 | Token-absence check at three points (section 5). |
| AC7 | Flag off, no token: same `ValueError` / `None` at the three places; the MCP payload tests keep their payload asserts. |
| AC8 | Real-Redis test and the detector test (section 5). |
| AC9 | MCP stop and token stop: `next` is the stopped step, later steps did not run, resume repeats only that step and continues. `test_stopped_step_runs_once_for_both_kinds` (retry policy off). The table in section 2 lists the changed tests. Stop inside a child reaches the parent for both kinds. `test_delete_on_completion_run_survives_the_stop`. |
| AC10 | Router tests: `test_owner_only_resume_accepts_the_owner`, `test_owner_only_resume_refuses_another_user_with_403_and_builds_no_executor` (HTTP 403, body `{"error":{"message":"Only the run owner can resume this execution","details":"Execution <id> stopped for sign-in and belongs to another user.","help":"Ask the user who started the run to sign in and resume it."}}`), `test_owner_only_resume_fails_closed_when_the_run_has_no_owner` (details: "has no owner on record"), `test_owner_only_resume_leaves_an_interrupted_run_open_to_another_user`. The same rule holds for the MCP cause and the user-token cause. |
| Output after resume | Section 6, tests (a)-(d). |
| Flag | Four tests in section 3, plus the three tool-thread tests. |

Not verified: the local stack gives provider calls a mock token (`provider_api_client.py` `is_local`), so the provider path is checked at unit level only. No run against a real SSO.

## 8. Size

**L.** Reasons: a new stop path through three layers (BaseNode, WorkflowExecutor, SubWorkflowNode) that also changes the MCP stop for everybody, three detection points in different services, a run-level flag that must reach tool threads and sub-workflows, re-raise sites in the agent layers and in the MCP toolkit layer, an owner check in the resume handler, and a cleanup of the output after resume. The review added small parts (retry flag, one tuple, two helpers, the owner check); none moves the size band. `complexity-assessment.json` is not changed.

## 9. Decisions

- Cause is the top-level key `cause`, value `user_token_required`, over reusing `error` (MCP payloads use it). — user
- Both stops re-raise and keep the step as `next`, over `{NEXT_KEY: [END_NODE]}` (routing ignores it). MCP is in scope (decision 2). — user
- A new exception type for the token stop, not a subclass of the MCP one, so each kind is told apart by type and by `cause`.
- `RETRYABLE = False` on both exception types, over leaving the MCP one retryable, so the node retry policy does not run a stopped step again. — user, answers AR-3
- One tuple `RUN_STOP_EXCEPTIONS` at all pass-through sites, over a hand-edited list at each site (answers AR-4).
- `workflow_succeeded = True` in the executor for both, so `finish()` and `release_interruption` stay as they are; no guard in `_auto_delete_execution`, because it already skips a non-terminal status (AR-2 checked in code).
- Recovered flag in a `ContextVar`, set by the root only; a child inherits it and does not reset it (decision 4). — user
- "No user token" means no token with principal type `USER`; a client token does not count, over counting any bearer token. — user, answers AR-7
- The MCP-forward detection point is the placeholder fill (`_add_user_token_if_needed`), over the shared binding-hash function. — user, answers AR-5
- Resume of an `AUTHENTICATION_REQUIRED` run is allowed only for the run owner (`created_by`), over any user with READ on the workflow. — user, answers AR-1
- A sub-workflow child stop of either kind stops the parent.
- Output after resume is cleared to empty, as for a normal run, over copying the last step output.
- No enterprise change (D8). D7 not triggered.
- Lands in S1, not main (decision 1). — user
- The MCP stop inside a sub-workflow child stops the parent and the resume then fails until EPMCDME-16781; accepted as a known combination while EPMCDME-16781 lands in S1 before S1 goes to main. — user, answers AR-6
- D2: the existing `AUTHENTICATION_REQUIRED` status, no new status. D3: manual resume with the current token. D9: the checkpoint holds the stopped step only because the stop now re-raises.

## 10. Deviations from the AC (AC3, AC9)

AC3 and AC9 say: the run continues from the same step and a done step does not run again. Two places do not meet it. Both are accepted by the user.

| Position of the stopped step | What happens | Why | Status |
|---|---|---|---|
| Parallel branches (`state_ids`) | A sibling branch that already finished runs again on resume. Steps before and after the parallel step keep their place. | Whole-step repeat, at-least-once (FR spec 3.2). `CheckpointSaver.put_writes` is a no-op by design (EPMCDME-16756). Test: `test_parallel_branch_stop_repeats_the_whole_parallel_step`. | Known limit, not fixed here. A sibling with an external effect (a write, a message) runs twice. |
| Inside a sub-workflow | The stop reaches the parent (`next == (sub,)`). The resume does not go back into the child: it fails with `KeyError 'checkpoint_ns'` in `WorkflowExecutor._inject_resume_input`. | An existing defect of resume inside a child; it exists without our code (section 11). Fixed in EPMCDME-16781. Test: `test_sub_workflow_resume_goes_back_into_the_stopped_child`, `xfail(strict=True)`, reason names EPMCDME-16781. | Not met here. When EPMCDME-16781 lands, the strict xfail turns red and must be removed. |

Met: first step, a middle step of a sequential workflow, a step inside an iteration.

## 11. Evidence for the sub-workflow defect (for MR !4816)

No S1 code was changed for these runs.

- **`origin/main` (`73342a1ed4`)**: a pod lost in `c_2` inside a child, then a manual resume. The child fails with `KeyError: 'checkpoint_ns'`, the parent gets `SubWorkflowExecutionError`, status `FAILED`, nothing runs. Probe: `probes/main_probe_sub_workflow_resume.py.txt`.
- **S1, automatic recovery of a run lost inside a child**: the child fails with the same `KeyError`; the parent node retries, creates a NEW child, and the run ends `SUCCEEDED`. The new child runs from `c_1`, so the steps of the first child run again.

## 12. Open risks

- **Known and accepted combination**: an MCP stop inside a sub-workflow child now stops the parent (before, the run went on), and the resume then fails with `KeyError 'checkpoint_ns'`. A workflow with a sub-workflow and an MCP sign-in step worked before and ends in a failed resume now. Condition for the acceptance: EPMCDME-16781 lands in S1 before S1 goes to main. Until then the combination is known and accepted. If EPMCDME-16781 slips, this must be raised again before the S1 to main merge.
- The recovered flag may not reach tool threads; the plan proves it first, once per kind (section 3).
- Real SSO and provider calls are not exercised; the local mock token hides the provider path.
- The MCP stop now holds the run: every MCP workflow that relied on "the run goes on after the stop" changes. The UI child must offer resume after MCP sign-in (EPMCDME-18241, Context).
- Parallel sibling repeat can repeat an external side effect.
- **Run with no checkpointer (user decision C, review of !5062, thread 2)**: with workflow recovery off (the default) and no `interrupt_before`, the graph has no checkpointer. An MCP sign-in stop then behaves as before this work: the node writes AUTHENTICATION_REQUIRED and ends, and the graph goes on (`WorkflowExecutionService.stop_is_resumable`, set from `checkpoint_enabled`). A resume of such a run answers 409 `execution has no checkpoint to resume from` and the status stays AUTHENTICATION_REQUIRED. The "checkpoint keeps the stopped step" half of AC9 holds only where a checkpointer exists. Durability for every root run (`durability="exit"`) is a separate ticket.
- **A recovered run ignores a stored exchanged token (review of !5062, thread 4)**: `get_exchanged_token(audience)` can return a cached or TMS token with no subject token. The principal is read from the request context, which is empty on a recovered run, so the run stops for the OIDC-audience MCP path. Failing closed is deliberate: the cache key holds no principal, so a stored token cannot be tied to the user. Needs `TOKEN_EXCHANGE_URL` (empty by default). Fix (store the principal type with the exchanged token) is a separate ticket.
- **Resume refused while the stopped run still ends (thread 3)**: a resume of an AUTHENTICATION_REQUIRED run answers 409 `execution is still ending its stop` while this pod still runs the execution. The stopped run writes no status once the row was taken over by a resume.
- Resume of a stop inside a sub-workflow fails until EPMCDME-16781.
- Owner-only resume: a run stopped for sign-in cannot be resumed by an admin or a colleague. If the owner is gone, the run stays stopped. Not decided here.
- The UI child depends on section 1; a change there needs both repositories.
- Not verified in code: whether a client token is on the context of a recovered run in a real deployment (the rule in section 4 is safe in both cases); the race of two manual resumes (the claim lives in the pinned enterprise package); whether the OIDC audience path keeps the principal type.

## 13. Non-goals

- NG1: Cron and webhook triggers.
- NG2: Storing or refreshing the user's sign-in token on the server.
- NG3: Changes to OAuth integrations and to how MCP authentication through the token store obtains tokens. The MCP stop itself is in scope (AC9).
- No change to the UI or the SDK.
- No fix for the parallel sibling repeat (decision 5) and no fix for resume inside a sub-workflow (EPMCDME-16781).
- No admin or delegate resume of a run stopped for sign-in.
