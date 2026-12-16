# Technical Research — backend slice (codemie)

Sliced from the parent `technical-analysis.md`. The UI code is in the UI child. External contract produced here: the cause recorded on the stop (read by `codemie-ui`, reference only).

Added by code reading (not run): `finish()` for AUTHENTICATION_REQUIRED calls `_release_recovery_interruption()` (`workflow_execution_service.py:551-552`); enterprise `release_interruption` clears the owner and keeps no expiry (`record_store.py:227`); `manual_resume` needs an existing record without owner (`record_store.py:233`). So no package change looks needed.

**Task**: workflow recovery AUTHENTICATION_REQUIRED bearer token resume
**Generated**: 2026-12-02
**Research path**: filesystem (confirmation pass; user-verified facts re-checked briefly)

---

## 1. Original Context

After automatic recovery of a workflow run on another pod (EPMCDME-16767) the run has no SSO bearer token of the user (token lives only in request ContextVar, authentication.py:165; no refresh token kept). Steps that pass the token on (provider tools auth_type=BEARER in provider_api_client.py:75-80, broker token exchange broker_token_exchange_provider.py:241, MCP user-token placeholder toolkit_service.py:529) get none and the run ends FAILED. Idea: such a step on a recovered run stops the run in AUTHENTICATION_REQUIRED (exists today for MCP only: base_node._handle_mcp_auth_required -> workflow_execution_service.mark_authentication_required); user presses resume in chat; manual resume (workflow_executions.py:411, resume_locally.py) carries a fresh token and continues from the same step. UI: codemie-ui constants/workflows.ts, WorkflowDetailsPage.tsx, ChatAiMessage.tsx, WorkflowExecutionStateControls.tsx, ChatPrompt.tsx. Facts already verified by the user; confirm briefly, do not re-research broadly. Acceptance themes: recovered run needing the bearer token stops in AUTHENTICATION_REQUIRED not FAILED; UI shows waiting state and resume action; manual resume continues from same step with current token (check resume_locally claim accepts AUTHENTICATION_REQUIRED); runs without such step unaffected; token never stored in Redis, DB or checkpoint. Out of scope: cron and webhook triggers. Note: local stack gives provider calls a mock bearer (config.is_local). Also check how a non-MCP exception raised inside a tool reaches BaseNode (does it get wrapped, e.g. TaskException) and how the checkpoint/step restart behaves on resume.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: stop a run in "needs user action" status instead of FAILED.
- `workflows/nodes/base_node.py:305-307` catches `MCPAuthenticationRequiredException` in `BaseNode` run; `_handle_mcp_auth_required` (`:467-483`) adds `node_name` to payload, `finish_state(status=AUTHENTICATION_REQUIRED)`, `mark_authentication_required(output=json)`, fires `on_node_fail` callbacks, returns `{NEXT_KEY:[END_NODE]}`.
- `service/workflow_execution/workflow_execution_service.py:465-495` `mark_authentication_required` writes overall status + output (skipped if aborted); `finish()` (`:~500-525`) preserves AUTHENTICATION_REQUIRED instead of SUCCEEDED.
- Enum `core/workflow_models/workflow_execution.py:51`. It is in neither `ACTIVE_STATUSES` nor `TERMINAL_STATUSES` (`:55-65`).
- Exception family `core/exceptions.py:146` `MCPAuthenticationRequiredException(payload)`; subclasses GitLab/Jira/Confluence/OAuthConnect (`:163-213`) ride the same path. Payload producers: `enterprise/mcp_auth/_post_auth.py:141,742`.
- Re-raise (not wrapped) sites: `agents/assistant_agent.py:496,521,553,652,706`; `agents/langgraph_agent.py:760,797`.
- Tests: `tests/codemie/workflows/nodes/` (mcp auth storage), `tests/codemie/service/workflow_execution/test_workflow_execution_service.py`, `tests/codemie/core/workflow_models/test_status_sets.py`.

Purpose B: where the user bearer token is read (the three named mechanisms plus siblings).
- `rest_api/security/authentication.py:165-166` `set_current_auth_token(user.auth_token)` per request; `rest_api/security/user_context.py:92` `get_current_auth_token`.
- `service/security/principal_token_resolver.py:45-72` `resolve_current_bearer_token(user=None)`: `(user.auth_token if user else None) or get_current_auth_token()` (line 58), then client-principal fallback. Consumers: `service/provider/provider_api_client.py:20,76`; `service/security/token_providers/broker_token_exchange_provider.py:24,241` (returns None when no token); `token_providers/context_token_provider.py:19,70`; `service/security/token_exchange_service.py:27,164`.
- `service/provider/provider_api_client.py:68-82`: `config.is_local` returns mock bearer `"local"` before the auth_type check; BEARER branch with no token raises plain `ValueError(NO_AUTH_TOKEN_MSG)` (`:31,80`).
- `service/mcp/toolkit_service.py:529` `_get_current_session_binding_hash`: sha256 of token, None when no token (no raise).

Purpose C: resume a run.
- `rest_api/routers/workflow_executions.py:411-506` `PUT .../resume`: `prepare` builds `WorkflowExecutor.create_executor(resume_execution=True, user=user, ...)` with the requester's `User` (carries the fresh token); calls `resume_locally(..., ResumeSource.MANUAL, ...)` (`:502`).
- `service/workflow_recovery/resume_locally.py:158-260`: reads row, `_resolve_source` (MANUAL on managed NEEDS_TRIAGE becomes OPERATOR, `:72-84`), `_claim` -> `recovery_hooks.manual_resume_claim` (`enterprise/workflow_recovery_service/hooks.py:126-144`) -> package `service.manual_resume(execution_id)`. `_mark_in_progress` writes IN_PROGRESS (`:101-111`). No status check in this repo's code; the status acceptance is decided inside the pinned `codemie_enterprise.workflow_recovery` package (not read here).
- `proceed_if_refused` (`workflow_executions.py:~490-499`): a refused claim still proceeds when the row status is not in `ACTIVE_STATUSES` (AUTHENTICATION_REQUIRED is not), so a refused manual claim on this status resumes unmanaged.
- Automatic: `service/workflow_recovery/automatic_resume.py:76` builds executor with `resume_execution=True`; no request, so no token in ContextVar (holds the statement).

Other touched code: `workflows/workflow.py:1291-1315` (`_run_workflow_execution`, checkpoint enable, `_inject_resume_input`, `_stop_before_unconfirmed_step` only when `automatic_resume`).

### Decisions Already in the Code
- Token is request-scoped only: ContextVar via `set_current_auth_token` (`authentication.py:165`); no storage found by the resolver path. `user.auth_token` is a field on the `User` object built per request.
- Auth-required is signalled by exception type, translated at BaseNode (`base_node.py:305`); convention: agent layers re-raise `MCPAuthenticationRequiredException` before generic handling (`assistant_agent.py`, `langgraph_agent.py`). Alternative (return failed TaskResult) is what other exceptions get. Reason in code: none found.
- AUTHENTICATION_REQUIRED output is a JSON payload with `node_name` that the UI parses (MCP-shaped: `servers`, `auth_config_id`).
- `is_local` mock bearer wins over token lookup (`provider_api_client.py:72`).

### Task Statements Checked Against the Code
- "token lives only in request ContextVar, authentication.py:165": holds (`authentication.py:165-166`; resolver `principal_token_resolver.py:58`).
- "provider tools BEARER provider_api_client.py:75-80": holds; no token raises `ValueError`, not a typed auth exception.
- "broker exchange :241": holds; returns None (no raise) when no token.
- "MCP placeholder toolkit_service.py:529": line holds for the token read; it yields None hash, no raise (placeholder substitution itself not read).
- "AUTHENTICATION_REQUIRED exists for MCP only": holds (only `base_node.py:306` producer).
- "non-MCP exception inside a tool reaches BaseNode wrapped": holds for agent nodes. `assistant_agent.py:558` / `langgraph_agent.py:797-803` catch generic `Exception` -> `TaskResult.failed_result(original_exc=e)`; `agent_node.py:352` raises `TaskException(..., original_exc=e)` from `post_process_output`. `_handle_execution_exception` unwraps via `actual_exc = e.original_exc` (`base_node.py:~455`) and, apart from `LiteLLMBadRequestError` (calls `fail`), re-raises. A tool-level `ValueError` is also likely turned into a tool-error message by the LangChain tool layer before it reaches the node (unverified: tool `handle_tool_error` config not read). A new exception derived from `MCPAuthenticationRequiredException` would pass the existing re-raise sites; a new unrelated type would be wrapped.
- "manual resume continues from same step": the BaseNode failure path writes the state AUTHENTICATION_REQUIRED and returns `END_NODE` (`base_node.py:307`); whether the checkpoint holds the failing step as `next` is not verified. Checkpoints are written only when `_sync_checkpoint_durability` or interrupt states (`workflow.py:1298-1302`); `_inject_resume_input` (`:1276`) acts only when `user_input` is set.
- "resume_locally claim accepts AUTHENTICATION_REQUIRED": unverified; claim is in package `codemie_enterprise.workflow_recovery` `manual_resume`; this repo imposes no status filter. Existing MCP flow resumes through the same endpoint, but whether that is claimed or goes through `proceed_if_refused` is not shown here. Settle by reading the pinned package or a test (`tests/enterprise/workflow_recovery_service/test_port.py`).
- "run not marked recovered": no field found marking a run as recovered other than `automatic_resume` flag on executor and `recovery_generation` on the row.

### Consumers of Changed Contracts
- `WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED` consumers: backend `base_node.py:478`, `workflow_execution_service.py:493,516`, `ACTIVE_/TERMINAL_STATUSES`; UI `WorkflowDetailsPage.tsx:59` (parses output as MCP payload; a non-MCP payload parses to no servers or "malformed" tracked-nothing per `authCallback` tests), `constants/workflows.ts:24,48`, `common.ts:56,69`, `WorkflowExecutionsListItem` (test `:114-247`).
- `MCPAuthenticationRequiredException` family: BaseNode catch, agent re-raise sites (list above), `enterprise/mcp_auth/*`.
- `resolve_current_bearer_token` consumers: listed under Purpose B; only provider client raises on missing token.
- SDK/harness: not searched for the status string; CLAUDE.md coupling says SDK mirrors backend enums. Speculative: a new status would need this checked; reusing the existing one does not.

### Architecture and Layers Affected

### Integration Points
- `codemie_enterprise.workflow_recovery` package (claim, pinned in `pyproject.toml`).
- Provider API (outbound bearer), broker token exchange, MCP user token.

### Patterns and Conventions
- Typed exception translated at node boundary; payload JSON with `node_name`.
- Guarded writes via `Ownership` (`OwnershipLostError`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/workflows/langgraph-workflows.md`, `integration/mcp-integration.md`, `development/security-patterns.md` exist; grep for `AUTHENTICATION_REQUIRED` in `.ai-run/guides` found none.

### Architectural Decisions
- None found for token storage in workflows.

### Derived Conventions
- See Patterns above.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/workflow_recovery/test_resume_locally.py`, `tests/codemie/rest_api/routers/test_resume_workflow_execution.py`, `tests/codemie/workflows/test_base_node_lifecycle.py`, `test_checkpoint_execution.py`, `test_automatic_resume_confirmation_gate.py`, `tests/enterprise/workflow_recovery_service/test_port.py`, `tests/codemie/service/workflow_execution/test_workflow_execution_service.py`, `tests/codemie/core/workflow_models/test_status_sets.py`.

### Testing Framework and Patterns
- pytest (use `-n 2` per user notes); vitest/RTL in UI.

### Coverage Gaps
- No test found for a missing-token path producing a non-FAILED status; provider client missing-token raise untested here (not searched).

---

## 5. Configuration and Environment

### Environment Variables
- `config.is_local` (`configs/config.py:1481`) drives mock bearer.
- Recovery flag read by `is_workflow_recovery_enabled()` (`codemie.enterprise.workflow_recovery`).

### Configuration Files
- None specific.

### Feature Flags and Deployment Concerns
- Workflow recovery enable flag; the recovery package is released separately and pinned.

---

## 6. Risk Indicators

- Claim acceptance of AUTHENTICATION_REQUIRED sits in the pinned enterprise package, unread (`hooks.py:126`); decides whether a package release is needed.
- Existing mechanism for the same purpose kept in place: MCP-only AUTHENTICATION_REQUIRED path (`base_node.py:305`) with UI parsing its payload (`WorkflowDetailsPage.tsx:59`); see Existing Implementations A.
- `ValueError` from provider client and `None` from broker/MCP are not typed; they reach BaseNode wrapped as `TaskException`/failed `TaskResult` (`agent_node.py:352`), so a distinguishing signal must survive wrapping.
- Speculative: checkpoint may not hold the failing step as next after `END_NODE`; resume-from-same-step needs verification (`workflow.py:1298-1315`).
- Speculative: detecting "recovered run" needs a marker; none exists beyond executor `automatic_resume` and row generation.
- Token must not enter checkpoint/state serialization (`serialize_state` in `base_node.py:_record_incoming_transition`).
- Cross-repo: UI + backend siblings; harness/SDK status mirrors unchecked.

---

## 7. Summary for Complexity Assessment

Layers: workflow node, agent runtime, provider/security services, workflow execution service, resume router and recovery service (backend), plus codemie-ui status constants, workflow details page, chat message and prompt. The MCP AUTHENTICATION_REQUIRED path already provides the status, the node-level handler and the final-status handling; the new work reuses its shape for a non-MCP cause. Unknowns that drive scope: how exceptions from provider/broker/MCP token reads survive the agent-layer wrapping, whether the resume claim accepts this status, and whether the checkpoint restarts the same step.

Technical novelty is low to moderate: no new infrastructure, but the status and payload are MCP-shaped in the UI, and resume semantics partly live in the unread enterprise package. Test posture: recovery, resume and BaseNode lifecycle are well covered; the missing-token path has no tests.

---

## 8. External References

None named by the task (the pinned `codemie_enterprise.workflow_recovery` package was not read; see Section 2).
