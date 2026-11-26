# Technical Research

**Task**: workflow execution api unicode sanitize
**Generated**: 2026-11-20
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-13304 (Bug): "Philips API v2.33.0 fails to run code review workflow when pr_description contains unsupported surrogate emoji characters. The workflow request includes pr_description extracted automatically from PR descriptions (often LLM-generated). Repro payload: {"pr_description": "📚"} (lone/unpaired surrogates after JSON decode). Actual: workflow fails with `'utf-8' codec can't encode characters in position 265-266: surrogates not allowed`. Expected: no low-level UTF-8 exception; the API handles emoji / invalid surrogate sequences gracefully; if input can't be accepted, return a clear user-friendly validation error. Acceptance criteria: (1) code review workflow doesn't fail with the utf-8 surrogate error for emoji/surrogate-like input; (2) backend sanitizes, normalizes or safely validates pr_description before workflow execution; (3) if invalid Unicode can't be accepted, return a clear validation error not an internal Python encoding exception; (4) covers auto-extracted/LLM-generated PR descriptions; (5) regression tests for pr_description with emoji and invalid surrogate sequences. Preferred direction (user-agreed): sanitize lone surrogates at the API boundary (replace with U+FFFD) rather than reject; 422 only as fallback. Find where workflow execution input (e.g. user_input / pr_description / workflow variables) enters the API, where the failing UTF-8 encode happens (persistence, logging, LLM call, ES/Postgres write), and whether other free-text workflow inputs share the same path."

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: keep lone surrogates in free-text request input from crashing the run.
- `src/codemie/rest_api/main.py:1842` `_json_safe` — only on the 422 error response path; encodes with `backslashreplace` so JSONResponse does not crash when a validation error echoes a surrogate. Does not touch accepted input. Used by `_sanitize_error` (main.py:1855) and `validation_exception_handler`.
- `src/codemie/repository/cli_analytics/postgres/otlp.py:~420` — sanitizer for PostgreSQL: drops NUL, replaces unpaired surrogates with U+FFFD via `text.encode("utf-16","surrogatepass").decode("utf-16","replace")` (re-pairs escaped pairs first). This is the only existing replace-with-U+FFFD implementation. Private to the CLI analytics module; no consumers outside it found.
- `src/codemie/core/run_attributes.py:87-98` — rejects (not sanitizes) unpaired surrogates in `attributes` values: `RunAttributesError "must not contain unpaired surrogates"`. Wired into `CreateWorkflowExecutionRequest` via `RunAttributesValidatorMixin`; yields 422. Covered by `tests/codemie/core/test_models_assistant_chat_request.py:106` and `test_run_attributes.py`.
- No sanitizer is applied to `user_input` anywhere (searched `surrogate`, `ufffd`, `FFFD`, `surrogatepass` in `src`).

Purpose B: where workflow input enters.
- `pr_description` appears nowhere in `src`, `tests`, `docs` or `.ai-run` (grep). It is not a typed field: it is a key inside the JSON string sent as `user_input` (or a client-side variable name).
- `src/codemie/core/workflow_models/workflow_execution.py:326` `CreateWorkflowExecutionRequest.user_input: Optional[str] = ""` (plain str, no validator); `:353` `ResumeWorkflowExecutionRequest.user_input: str | None`. Starlette/pydantic JSON decode of an escaped lone `\ud83d` yields a str with a lone surrogate and does not fail.
- Route `src/codemie/rest_api/routers/workflow_executions.py:281` passes `request.user_input` into `WorkflowService.create_workflow_execution` (`src/codemie/service/workflow_service.py:316`), then `:328`/`:346` into `WorkflowExecutor.create_executor` (streaming uses `execution.prompt`, the history-augmented value). Resume route: `:429-430` `append_user_message_on_resume(execution, body.user_input)` (workflow_service.py:680) and `:454` executor.
- Inside `create_workflow_execution`: `_augment_user_input_with_history` (workflow_service.py:333), then `GeneratedMessage(message=user_input, message_raw=user_input)` at `:352-361` (persisted in execution history and conversation).
- Executor `src/codemie/workflows/workflow.py`: `self.user_input` (`:347`); `HumanMessage(content=user_input)` (`:1206`, `:1131`); `parse_from_string_representation(user_input)` (`:1208`, `src/codemie/workflows/utils/utils.py:112`) builds the context store (the "workflow variables" such as pr_description); `USER_INPUT` state key (`:1234`); `transform_node.py:272` `json.loads(user_input)`.
- The failing encode site is not identified in the code (no stack trace in the ticket). Candidate sinks that encode to UTF-8 and consume this string: DB write of `GeneratedMessage`/execution history, LLM HTTP request body built from `HumanMessage`/context variables, logging, and the thoughts/streaming queue. The position "265-266" in the error implies the string being encoded is a rendered prompt or payload, not the raw `pr_description`. Unverified; needs a reproduction.

### Decisions Already in the Code
- Rejection for `attributes` surrogates (`run_attributes.py:43`, "Invalid attributes return 422 and nothing runs") vs. sanitising for OTLP analytics (`otlp.py:28`, U+FFFD). Two opposite conventions exist; the reason is not recorded for workflow input. Rejection is for identifiers/metadata, sanitising is for ingested telemetry.
- Request-model-level validation is the convention for body fields: `RunAttributesValidatorMixin` and `FileNamesCountValidatorMixin` on `CreateWorkflowExecutionRequest`; `field_validator(..., mode="before")` appears in `workflow_execution.py:320`.
- 422 handler `validation_exception_handler` already tolerates surrogates in echoed input (`tests/codemie/rest_api/test_main_validation_handler.py`).
- `user_input` is stored as a plain string and parsed ad hoc as JSON by the executor; there is no typed schema for `pr_description`.

### Task Statements Checked Against the Code
- "pr_description ... enters the workflow request": contradicted in shape. No field of that name exists; it is inside `user_input` or a JSON blob (workflow.py:1208, transform_node.py:272).
- "sanitize at the API boundary": the boundary models are `CreateWorkflowExecutionRequest` and `ResumeWorkflowExecutionRequest` (workflow_execution.py:326, 353). Other entry points that build `user_input` outside these two routes exist (see next subsection), so a validator on the two models alone does not cover them.
- "failing encode is in persistence/logging/LLM": unverified; no stack trace and no repro in the repository. A repro through the route with `{"user_input": "{\"pr_description\": \"\\ud83d\"}"}` would settle it.
- "Expected clear 422 as fallback": holds as a mechanism; the 422 path already survives surrogates (`main.py:1845`).
- Repro payload `{"pr_description": "📚"}`: a correctly paired emoji is valid UTF-8; the failing case needs an unpaired half after JSON decode. Holds as an interpretation only.

### Consumers of Changed Contracts
Changing what `user_input` carries (sanitising at the model) affects:
- `workflow_executions.py:281, 328, 346, 429-430, 454` (create/resume routes).
- `src/codemie/triggers/actors/workflow.py:38` builds `CreateWorkflowExecutionRequest(user_input=task).dict()`; it passes through model validation, so a model-level sanitizer would cover triggers.
- Callers that call the service directly and bypass the request models: `workflows/nodes/sub_workflow_node.py:115` (child execution input derived from parent state), `service/workflow_evaluation_service.py:143`, `workflows/workflow.py:292` and `:1241` (executor creating an execution). A model validator does not run for these.
- Other free-text that shares the path: resume `user_input`, `tags`, `session_id`, `conversation_id`, `file_names` (list of str, no surrogate check) on the same models; `attributes` already rejected.

### Architecture and Layers Affected
- API/router: `workflow_executions.py`; request models in `core/workflow_models/workflow_execution.py`; global 422 handler in `rest_api/main.py`.
- Service: `WorkflowService.create_workflow_execution`, `append_user_message_on_resume`.
- Workflow runtime: `WorkflowExecutor`, `transform_node`, `sub_workflow_node`.

### Integration Points
- PostgreSQL (execution history, conversation), LLM provider calls through LangChain `HumanMessage`, thought queue/streaming, Langfuse tracing (tags/session_id). The encoding site among these is unverified.

### Patterns and Conventions
- Pydantic mixins on request models for cross-field validation; typed exceptions to 422 via `RequestValidationError`; `ExtendedHTTPException` for route-raised errors.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/` exists; relevant: `development/security-patterns.md` (input validation), `api/rest-api-patterns.md`, `testing/testing-api-patterns.md`, `integration/cli-analytics-events.md` (contract for the OTLP sanitiser). No guide covers Unicode handling for workflow input.

### Architectural Decisions
- `run_attributes.py:43` docstring records the reject-with-422 behaviour for attributes. `otlp.py:28` docstring records the U+FFFD behaviour. None for `user_input`.

### Derived Conventions
- Body-field rules live on the request model; tests go through `AsyncClient(ASGITransport(app=app))` with mocked `WorkflowService`.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/rest_api/routers/test_workflow_executions.py` (create success `:122`, attributes rejection 422 `:169` asserting the service is not called), `test_resume_workflow_execution.py`, `test_workflow_executions_*.py`.
- Surrogate tests: `tests/codemie/rest_api/test_main_validation_handler.py`, `tests/codemie/core/test_models_assistant_chat_request.py:106`, `tests/codemie/core/test_run_attributes.py`, `tests/codemie/repository/cli_analytics/postgres/test_otlp.py`.

### Testing Framework and Patterns
- pytest (+ pytest.ini), pytest-asyncio, httpx AsyncClient with ASGITransport, MagicMock fixtures (`mock_workflow_service`, `mock_ability`, `request_headers`, `mock_workflow_executor`).

### Coverage Gaps
- No test sends a surrogate or emoji in `user_input` for create or resume. No test of `parse_from_string_representation` or `transform_node` with surrogates. No end-to-end test of the persistence/LLM sink.

---

## 5. Configuration and Environment

### Environment Variables
- None found relevant to this area.

### Configuration Files
- None governing input sanitisation.

### Feature Flags and Deployment Concerns
- None found. Affected version per ticket: 2.33.0 (external deployment, not verifiable here).

---

## 6. Risk Indicators

- Failing encode site is unconfirmed; a sanitiser at the wrong layer may leave the crash in place (workflow.py:1206-1234, workflow_service.py:352-361).
- Speculative: a validator on `CreateWorkflowExecutionRequest` alone misses direct service callers (`sub_workflow_node.py:115`, `workflow_evaluation_service.py:143`, `workflow.py:1241`) and sub-workflow inputs derived from LLM output.
- Speculative: `pr_description` is nested JSON inside `user_input`; a plain-string replacement handles it only if applied to the raw string before JSON parsing, and JSON-escaped `\ud83d` sequences in the string text are not lone surrogates until decoded.
- Two conflicting conventions exist (reject for attributes, sanitise for OTLP); the OTLP helper is private to `cli_analytics` (`otlp.py`), with no shared utility.
- The resume route (`ResumeWorkflowExecutionRequest.user_input`) and other str fields (`tags`, `session_id`, `file_names`) share the same unguarded path.
- Task statement "pr_description" field does not exist in the code (Section 2, statements).

---

## 7. Summary for Complexity Assessment

Layers: API request models and routers, WorkflowService, workflow executor. Input enters as the plain `user_input` string on `CreateWorkflowExecutionRequest` and `ResumeWorkflowExecutionRequest`, then flows unchanged into persisted history, LangChain messages and the JSON-parsed context store. No sanitiser covers it. The only U+FFFD routine lives privately in `repository/cli_analytics/postgres/otlp.py`; `run_attributes.py` rejects instead.

Technical novelty is low: pydantic validators and a known replace routine exist. Uncertainty is the exact failing encode site, plus entry points that bypass request models (sub-workflow, evaluation, trigger-created executions go through the model, the others do not).

Tests: the router test module and surrogate-handling tests give templates, but no coverage exists for surrogates in `user_input`. No config or flag changes found.

---

## 8. External References

None named by the task.
