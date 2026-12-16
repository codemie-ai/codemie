# Technical Research

**Task**: workflow auth-stop resumable
**Generated**: 2026-12-04
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-18242, repo /Users/oleg_sotnichenko/codemie-dev/codemie (use this as projectPath for codegraph). Add a "resumable" field to the AUTHENTICATION_REQUIRED stop payload written by BaseNode._handle_mcp_auth_required (src/codemie/workflows/nodes/base_node.py:577). Write "resumable": false into the payload when resume is impossible (no checkpointer / recovery flag off). Take the decision from WorkflowExecutionService.stop_is_resumable (attribute; see base_node.py:346 for how it is already read, set in src/codemie/workflows/workflow.py:1353, default True at workflow_execution_service.py:118); do not duplicate the logic. When resume is possible do NOT write the field: absence means "can continue" (old records). Add tests for both cases. Work directly on branch EPMCDME-16767_workflow-recovery-pod-loss.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: the stop payload tells the reader whether the run can continue.
- `src/codemie/workflows/nodes/base_node.py:577` `_handle_mcp_auth_required(exc, execution_state_id, current_node_name)`: builds `{**exc.payload, "node_name": current_node_name}`, `json.dumps` it once (line 584), passes the same string to `finish_state(..., status=AUTHENTICATION_REQUIRED)` (585) and `mark_authentication_required(output=...)` (590), then calls `callback.on_node_fail`. No `resumable` field today.
- Callers of it (all in base_node.py): `_call_node` 324 (direct stop), 331 (stop wrapped in `TaskException`, unwrapped as `e.original_exc`), `_stop_during_setup` 361. Accepts `MCPAuthenticationRequiredException | UserTokenRequiredException`, so the user-token stop also goes through it.
- Existing "can it resume" signal: `WorkflowExecutionService.stop_is_resumable` (`src/codemie/service/workflow_execution/workflow_execution_service.py:118`, default `True`, comment "False when the run has no checkpointer"). Set per run in `src/codemie/workflows/workflow.py:1353` as `checkpoint_enabled = bool(self._interrupt_before_states or self._sync_checkpoint_durability)`; `_sync_checkpoint_durability` = recovery enabled, or resume with checkpoints (1346-1350). Set only if the executor has a `workflow_execution_service`.
- Only reader today: `base_node.py:339-347` `_stop_only_ends_node`: `getattr(self.workflow_execution_service, "stop_is_resumable", True)`, then `isinstance(stop, MCPAuthenticationRequiredException) and resumable is False`. It uses `is False` and a `getattr` default.
- Server-side refusal of an unresumable stop: `src/codemie/rest_api/routers/workflow_executions.py:449-463` `_refuse_resume_of_unresumable_stop` returns 409 "execution has no checkpoint to resume from" when `execution.checkpoints` is empty (a separate check on stored checkpoints, not on the flag). Owner check at 427.
- Other readers of the stored payload: `src/codemie/service/workflow_execution/stop_output.py:25-48` `_is_stop_payload` matches the run output to the AUTHENTICATION_REQUIRED state row by `json.loads(state.output) == payload` (equality of the parsed dict, so an added key is safe as long as the run output and state output hold the same string); `src/codemie/workflows/nodes/sub_workflow_node.py:167` reads a finished child with that status; `workflow.py:1089-1098, 1183` reads `stop_recorded`.

Other touched code: `src/codemie/core/workflow_models/workflow_execution.py:51` (status enum, no change); `WorkflowExecutionService.mark_authentication_required` at `workflow_execution_service.py:474` (stores the output, no change).

### Decisions Already in the Code
- Convention: the flag is read as `getattr(service, "stop_is_resumable", True)` and compared with `is False` (base_node.py:346-347). Reason: node tests use `MagicMock()` as the service, where `getattr` returns a truthy MagicMock; `is False` keeps those tests on the "resumable" path. A plain truthiness check on a MagicMock service would read as resumable too, but `not resumable` would not distinguish; the `is False` form is the one in use. Recorded reason: none beyond the docstring at 339-345.
- The flag is applied only to the MCP stop for control flow (`isinstance(stop, MCPAuthenticationRequiredException)`); the user-token stop is not tied to it in `_stop_only_ends_node`. The docstring says only the MCP stop can reach a run with no checkpointer. The task text says to write the field on the payload from `_handle_mcp_auth_required`, which serves both stop types.
- Absence of a key means "default"; `"node_name"` is already added the same way (base_node.py:583). Old records carry no `resumable` key.
- Payload is serialised once and the same string goes to the state row and the execution (base_node.py:584-590).

### Task Statements Checked Against the Code
- "stop_is_resumable attribute, set at workflow.py:1353, default True at workflow_execution_service.py:118, read at base_node.py:346": holds (all three lines match).
- "resume impossible = no checkpointer / recovery flag off": holds with a nuance. `workflow.py:1350` is `interrupt_before` states OR sync checkpoint durability (recovery on, or resume with checkpoints). Recovery off with `interrupt_before` set keeps the flag `True`.
- "do not duplicate the logic": holds, the flag is already computed in one place and has one reader; no second computation found.
- "absence means can continue (old records)": holds; no reader of the payload checks a `resumable` key (searched `"resumable"` in `src`: none).
- "_handle_mcp_auth_required at base_node.py:577": holds.

### Consumers of Changed Contracts
The contract is the JSON string of the AUTHENTICATION_REQUIRED payload.
- `stop_output.py:44` dict equality state row vs run output: both come from the same string, still equal with the new key.
- UI/SDK readers of `execution.output` / state output: not searched in this repo. Outside this repository: `codemie-ui`, `github-codemie-sdk` (unverified; grep for `node_name` / `authentication_required` payload readers there would settle it).
- Tests that assert the exact payload and use a real executor: `tests/codemie/workflows/test_user_token_stop_real_executor.py:631` `payload == {**TOKEN_PAYLOAD, "node_name": "step_2"}` (and 720, 844 key reads); `tests/enterprise/mcp_auth/test_authentication_required_payload.py:88,120` (checks `node_name` in a payload, enterprise side). Whether the real-executor run has `stop_is_resumable` True decides if line 631 still passes (it should: field is omitted when resumable).
- `tests/codemie/workflows/test_mcp_auth_required_storage.py:109-141` use `MagicMock()` as the service; `stop_is_resumable` there is a truthy MagicMock, not `False`.

### Architecture and Layers Affected
- Workflow runtime node layer: `BaseNode` (`src/codemie/workflows/nodes/base_node.py`). Reads state from the service layer (`WorkflowExecutionService`) set by the executor (`workflows/workflow.py`).

### Integration Points
- BaseNode -> `WorkflowExecutionService.finish_state` / `mark_authentication_required` (payload string persisted twice).
- Executor `WorkflowExecutor._run_workflow_execution` -> service attribute.

### Patterns and Conventions
- Payload keys added by the node by dict-merge before `json.dumps`.
- Feature-flag read via `getattr(..., default)` and `is False`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/workflows/langgraph-workflows.md` (workflow patterns), `.ai-run/guides/testing/testing-patterns.md`, `.ai-run/guides/standards/code-quality.md`. Not read in detail; no guide mentions the stop payload.

### Architectural Decisions
- None found for `resumable`. Recorded reasons are code comments at base_node.py:339-345, workflow.py:1351, workflow_execution_service.py:117.

### Derived Conventions
- See Section 2, Patterns.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/workflows/test_mcp_auth_required_storage.py`: node stop stored with `MagicMock` service; asserts payload keys, `finish_state`/`mark_authentication_required` outputs equal.
- `tests/codemie/workflows/test_user_token_stop_real_executor.py`: real executor, token stop payload equality (631), resume cycles.
- `tests/codemie/workflows/test_auth_required_checkpoint_position.py`, `tests/codemie/workflows/test_base_node_lifecycle.py` (line 756 checks `node_name` in the call), `tests/codemie/workflows/nodes/test_base_node_runtime_contracts.py`.
- Tests for `_stop_only_ends_node` / `stop_is_resumable=False`: none found by name (searched `stop_is_resumable` in `tests`: no match).

### Testing Framework and Patterns
- pytest; node tests subclass `BaseNode`, raise the stop in `execute`, pass `MagicMock()` service with `start_state.return_value`, then `json.loads(service.mark_authentication_required.call_args.kwargs["output"])`.

### Coverage Gaps
- No test sets `stop_is_resumable` to `False` and none checks a `resumable` key.

---

## 5. Configuration and Environment

### Environment Variables
- Recovery flag is read via `workflow_recovery.is_workflow_recovery_enabled()` (workflow.py:1347); env var name not looked up.

### Configuration Files
- None for the payload.

### Feature Flags and Deployment Concerns
- Workflow recovery flag and `interrupt_before` states decide `checkpoint_enabled`.

---

## 6. Risk Indicators

- `MagicMock` service in existing node tests: a truthiness check would misread `stop_is_resumable`; the existing code uses `is False` (base_node.py:347). Speculative: reuse the same form to keep these tests unchanged.
- `_handle_mcp_auth_required` serves both MCP and user-token stops; the existing control-flow read restricts to the MCP stop (base_node.py:347). The field behaviour for the token stop is not stated by the task beyond the shared function.
- `tests/codemie/workflows/test_user_token_stop_real_executor.py:631` and `tests/enterprise/mcp_auth/test_authentication_required_payload.py` assert exact payloads; Speculative: a real-executor run with the flag `False` would change them.
- Downstream readers in `codemie-ui` and `github-codemie-sdk` of the stop payload not checked (outside this repo); unverified.
- Flag vs stored checkpoints: the router refusal (`workflow_executions.py:457`) uses `execution.checkpoints`, not `stop_is_resumable`; two signals for "cannot resume" exist.

---

## 7. Summary for Complexity Assessment

One layer is touched: the workflow node (`BaseNode._handle_mcp_auth_required`, one method, about 3 lines of payload merge). The decision already exists as `WorkflowExecutionService.stop_is_resumable`, set once in the executor and read once in the same class (`_stop_only_ends_node`). No new schema, config or migration facts were found; the payload is an untyped JSON string, and its parsed-equality reader (`stop_output.py`) is unaffected.

Technical novelty is low: it follows the existing dict-merge pattern (`node_name`) and the existing flag-read idiom. Test posture: the node stop path has storage tests with a `MagicMock` service and real-executor token-stop tests; no test sets `stop_is_resumable=False` or checks a `resumable` key, so both required cases are new tests, and the existing `MagicMock` tests show the way.

Key risks: MagicMock-truthiness in existing tests, whether the token stop should carry the field, and unchecked UI/SDK readers outside this repo.

---

## 8. External References

None named by the task.
