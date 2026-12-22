# Technical Research

**Task**: streaming sse assistant workflow
**Generated**: 2026-12-07
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-18266 — [Streaming 1/5] OpenAI-style SSE adapter for assistant and workflow streams. Sub-task of EPMCDME-17698 (2.5 Real-time Streaming). Repository: codemie. Story: As an integration developer building a custom integration or CLI tool against CodeMie, I want to switch an assistant or workflow stream to the OpenAI streaming format with a request parameter, and keep getting today's stream when I do not, so that I can read CodeMie output with standard SSE tooling and a familiar chunk format without breaking any existing consumer. Key points: (1) SSE is selected only by an explicit request parameter; NDJSON stays the default and is returned unchanged. (2) Text deltas as OpenAI chat-completion chunks ending with the done marker; thoughts, tool activity, confirmations, errors and workflow step events as typed SSE events. (3) Hedged assistant runs get the same representation; tool-output hiding and authentication are preserved.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: stream an assistant answer to a client.
- `StandardAssistantHandler._handle_stream` (`src/codemie/rest_api/handlers/assistant_handlers.py:~800-830`) builds a `ThreadedGenerator`, starts `agent.stream` (or `resume_from_interrupt`), wraps it with `_serve_data` and returns `StreamingResponse(content=wrapped_stream, media_type=NDJSON_MEDIA_TYPE)` (:827). Selected by `request.stream` (bool, default False, "stream the response as NDJSON", `rest_api/models/assistant.py:1824`).
- `_serve_data` (`assistant_handlers.py:952`) reads JSON strings from `generator_queue`, yields each `value` unchanged (:1012), saves chat history on end, handles timeout (yields `timeout_result.model_dump_json()`), error and client disconnect (`GeneratorExit` -> background drainer).
- Chunk shape: `StreamedGenerationResult` (`src/codemie/chains/base.py:126`) serialised with `model_dump_json()`. Fields: `generated_chunk` (text delta), `generated` (full text, final), `thought` (`Thought`, base.py:39), `last`, `success`, `agent_error`, `tool_errors`, `error_details`, `execution_error`, `a2ui`, `tool_call_pending` (confirmation), `money_spent`, `routing`, `workflow_state`, `workflow_execution_id`, `time_elapsed`, `context`, `debug`.
- Producers of chunks: `LangGraphAgent.stream` (`agents/langgraph_agent.py:967`, final chunk :1027, error chunk via `_send_error_to_thread`, auth error closes generator with exception :1040), `AgentStreamingCallback` (`agents/callbacks/agent_streaming_callback.py`, thoughts incl. `on_tool_error` :463 with `StreamingEventType` from `core/constants.py:191`: llm_start/llm_end/llm_error/llm_new_token/tool_start/tool_end/tool_error), `ChainStreamingCallback` / `PureChatChain.stream`, `request_user_input` (A2UI), `BedrockAgentExecutor.stream` (single chunk), AgentCore executor (parses upstream SSE into generator), A2A remote path (`_drain_stream`, :1549).
- Other NDJSON StreamingResponse sites in handlers: security-error generator (`assistant_handlers.py:1215`, yields `result.model_dump_json() + "\n"`), A2A remote (:1549), hedged (`hedged_handler.py:561`). `NDJSON_MEDIA_TYPE` is defined twice: `rest_api/handlers/tool_call_resume.py:61` and `rest_api/routers/utils.py:43`.
- NDJSON framing detail: `_serve_data` yields raw `value` (no newline added there; `ThreadedGenerator` is the producer of framing), while workflow and error generators append `"\n"` explicitly. Not fully verified for ThreadedGenerator (`core/thread.py:85`).

Purpose B: stream hedged assistant runs.
- `HedgedAssistantHandler` (`handlers/hedged_handler.py:130`, extends `StandardAssistantHandler`) chosen by `get_request_handler` (`assistant_handlers.py:~1761`) when `assistant.hedging_config` set and customer feature `requestHedging` enabled. `_handle_stream` (:456) races a fast-path tool against the agent; `_stream_agent_path` (:381) yields agent chunks (`yield value`, plus `timeout_result.model_dump_json()`); fast-path win serves its own result chunks; StreamingResponse at :561-573 with `NDJSON_MEDIA_TYPE`. Hedged resume never hedges (assistant_handlers.py:1396).

Purpose C: stream workflow execution to client.
- `POST` workflow execution create with `request.stream` (`core/workflow_models/workflow_execution.py:374`, `stream: bool = False`) -> `routers/workflow_executions.py:322-357` builds `ThreadedGenerator` + `DualQueue` (with `ThoughtQueue` persistence) + `WorkflowExecutor.create_executor`, returns `_handle_streaming_execution` (`routers/utils.py:274`) -> `StreamingResponse(media_type=NDJSON_MEDIA_TYPE, headers Cache-Control no-cache, X-Accel-Buffering no)`.
- `_serve_workflow_stream` (`routers/utils.py:312`) runs `workflow.stream_to_client` in a pool thread, injects `workflow_execution_id` into every chunk, yields `json.dumps(chunk)+"\n"`, always emits a final `last=True` chunk (generated = accumulated `generated_chunk` text, fallback `thought.message`). `WorkflowExecutor.stream_to_client` (`workflows/workflow.py:1292`); step events via `WorkflowStateEvent` (`chains/base.py:113`, types state_start/state_finish/state_interrupted) in `StreamedGenerationResult.workflow_state`; workflow errors sent as a system `Thought` (`workflow.py:1367`).
- Workflow resume streaming: not researched in detail (`ResumeWorkflowExecutionRequest` exists; whether it streams was not confirmed).

Purpose D: hide tool output from stream consumers.
- `strip_stream`/`strip_chunk`/`strip_response` (`service/assistant/tool_output_visibility.py:153,191,198`): wraps `StreamingResponse.body_iterator`, parses each chunk as NDJSON lines (split on "\n" only, :157), drops/reduces tool details. `_ask_assistant` applies it after `handler.process_request` (`routers/assistant/_ask.py:339-340`), `_ask_assistant_resume` (`execution.py:277`), and conversation stream router (`routers/conversation/streaming.py:33`, uses `is_any_hidden`). Decision via `_effective_hide_tool_outputs` (`_ask.py:94`) from master and version `hide_tool_outputs` (fields `assistant.py:372,775,1530`). Not applied to workflow streaming (no hide use in `workflow_executions.py` / `routers/utils.py`).

Purpose E: authentication on stream endpoints.
- Assistant: `Depends(authenticate)` in `routers/assistant/execution.py` (`/assistants/{id}/model`, slug variant `ask_assistant_by_slug`), access check `check_user_can_access_assistant` in `_ask_assistant` (_ask.py:288). MCP auth-required exceptions (`MCPAuthenticationRequiredException`, `BrokerAuthRequiredException`) are raised out of the generator/handler and handled in `_ask_assistant` (_ask.py:342-360) as HTTP errors, and `LangGraphAgent.stream` closes the generator with the exception (:1043).

Purpose F: SSE already in the product.
- No SSE (`text/event-stream`) producer for assistants/workflows found. Only upstream-proxy passthrough (`enterprise/litellm/proxy_router.py:1739`, `core/proxy_routing_headers.py` injects metadata into SSE `message_start`) and AgentCore SSE parsing (`agents/aws_bedrock/agentcore_executor.py`). No OpenAI chat-completion chunk builder for CodeMie-owned streams found. Searched: `text/event-stream`, `sse`, `StreamingResponse(`, `chat.completion`-style terms via streaming/NDJSON queries.

Other touched code: `routers/assistant/execution.py` (route definitions), `rest_api/routers/conversation/messages.py:197,210` and `history.py:297` (other StreamingResponse sites, NDJSON), `routers/a2a.py:167` (A2A streaming).

### Decisions Already in the Code
- Stream format is chosen by a boolean `stream` on the request body, not by Accept header or query param (`assistant.py:1824`, `workflow_execution.py:374`); no existing format-selector parameter.
- Handlers return `StreamingResponse` and output hiding is applied afterwards by the router on the response body iterator, parsing NDJSON (`_ask.py:339`; `strip_response` at tool_output_visibility.py:198). Alternative (hide inside producer): not used. Reason: none found. Fail-closed on unsupported types (logs error, returns unstripped, :204).
- Persistence is independent of delivery: `_serve_data` and `_stream_agent_path` save history from the queue values, not from the client-facing bytes (assistant_handlers.py:1016; hedged_handler.py:435). Workflow persists via `DualQueue`/`ThoughtConsumer`.
- Tool confirmations ride in the same chunk stream as `tool_call_pending`; the turn ends without a final chunk when `_pending_tool_confirmation` (`langgraph_agent.py:1013`).
- Final-chunk contract: `last=True` carries `generated`, `success`, error fields; workflow always emits one (`routers/utils.py:348`). Assistant path emits it from the agent, except pending-confirmation turns.
- Convention: chunk JSON built via `StreamedGenerationResult.model_dump_json()`; consumers decode with `json.loads` (`_read_streamed_chunk`).
- Data direction: text deltas are only stored as `generated_chunk` inside the chunk model, serialised to a JSON string in the queue; the client-facing adapter needs them as OpenAI-shaped objects (re-parse of the JSON string, as the strip layer and workflow serve loop already do).

### Task Statements Checked Against the Code
- "NDJSON stays the default and is returned unchanged": holds as current state (all sites default `stream=False` / NDJSON). Keeps in place: `NDJSON_MEDIA_TYPE` sites at `assistant_handlers.py:829,1217,1553`, `hedged_handler.py:573`, `routers/utils.py:300`, and consumers of NDJSON (UI, SDKs, `strip_stream` NDJSON parser, conversation stream router).
- "SSE is selected only by an explicit request parameter": no such parameter exists today (`stream` is bool). Unverified against SDKs/UI that send `stream` (outside this repository).
- "Hedged assistant runs get the same representation": hedged handler has its own StreamingResponse (`hedged_handler.py:561`) and its own chunk loop; not shared with `_serve_data`.
- "Tool-output hiding preserved": keeps `strip_response`/`strip_stream` in place; it parses NDJSON lines (`tool_output_visibility.py:153-164`), so it sees whatever body_iterator carries.
- "Authentication preserved": holds; `authenticate` dependency and access checks are before handler call.
- "OpenAI chunk format / done marker": outside this repository; no spec or sample in reach. Would be settled by the OpenAI chat-completions streaming reference.
- "Workflow step events": holds; `WorkflowStateEvent` exists (`chains/base.py:113`).

### Consumers of Changed Contracts
- `StreamedGenerationResult` (`chains/base.py:126`): 84 callers across callbacks, agents, bedrock/agentcore, request_user_input, handlers; tests include `test_chain_streaming_callback.py`, `test_base_tool_call_pending.py`, `test_dual_queue.py`, `test_assistant_handlers_a2ui.py`.
- `request.stream` / `AssistantChatRequest` (`assistant.py:~1800`; `VirtualAssistantChatRequest` 18 callers in `execution.py`) and `CreateWorkflowExecutionRequest` (64 callers: triggers/actors/workflow.py, workflow_executions.py, tests).
- `strip_stream` (3 callers: `conversation/streaming.py`, `tool_output_visibility.py`); no covering tests found by codegraph.
- `NDJSON_MEDIA_TYPE` (2 definitions, callers in assistant_handlers.py, hedged_handler.py, routers/utils.py, conversation streaming).
- `_serve_data` / `_stream_agent_path` / `_serve_workflow_stream`: chunk loops; tests `tests/codemie/rest_api/handlers/test_assistant_handlers_streaming.py`, `test_hedged_handler.py`, `test_tool_call_resume.py`.
- `StandardAssistantHandler` (59 callers) incl. `ToolCallResumeMixin` resume path.

### Architecture and Layers Affected
- REST layer: routers `routers/assistant/execution.py`, `_ask.py`, `routers/workflow_executions.py`, `routers/utils.py`; request models `rest_api/models/assistant.py`, `core/workflow_models/workflow_execution.py`.
- Handler layer: `rest_api/handlers/assistant_handlers.py`, `hedged_handler.py`, `tool_call_resume.py`.
- Service layer: `service/assistant/tool_output_visibility.py`.
- Core/streaming: `core/thread.py` (`ThreadedGenerator`), `chains/base.py` models, agent callbacks.

### Integration Points
- Producer thread -> `ThreadedGenerator.queue` -> consumer generator -> `StreamingResponse`.
- Hide layer wraps `body_iterator` after handler returns.
- Client disconnect: `raw_request.state.on_disconnect` (workflow) and `GeneratorExit` (assistant).
- OTel config notes SSE/streaming endpoints flood traces (`configs/otel_config.py:37`).

### Patterns and Conventions
- Sync generators of JSON strings; `model_dump_json()`; `with_captured_origin`, `propagated_span` for threads.
- Cyclomatic complexity gate 15 (Sonar) per root `CLAUDE.md`.
- Guides: `.ai-run/guides/api/rest-api-patterns.md`, `endpoint-conventions.md`, `development/security-patterns.md`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- Guides exist under `.ai-run/guides/api/` (`rest-api-patterns.md`, `endpoint-conventions.md`, `provisioning-api.md`); not read in this pass. No streaming-specific guide found.

### Architectural Decisions
- None found for streaming format; inline comments only (e.g. EPMCDME-16233 abort, EPMCDME-17344 empty answer chunk).

### Derived Conventions
- See Section 2 Decisions and Patterns.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/rest_api/handlers/test_assistant_handlers_streaming.py`, `test_hedged_handler.py`, `test_assistant_handlers_a2ui.py`, `test_tool_call_resume.py`, `test_tool_call_resume_restore.py`.
- `tests/codemie/agents/callbacks/test_agent_streaming_callback.py`, `test_chain_streaming_callback.py`; `tests/codemie/core/test_dual_queue.py`; `tests/codemie/chains/test_base_chain.py`, `test_pure_chat_chain.py`.
- Workflow: tests for `WorkflowExecutor` exist, but codegraph found none covering `WorkflowExecutor.stream`.

### Testing Framework and Patterns
- pytest (per guides); mocks for assistant/user, `ThreadedGenerator` fixtures (`streaming_queue`, `real_thread_generator`).

### Coverage Gaps
- `strip_stream` / `strip_chunk`: no covering tests found by codegraph (an indexing result; not independently confirmed).
- `_serve_workflow_stream` / `_handle_streaming_execution`: no test found in this search.
- `WorkflowExecutor.stream`: no covering tests found.

---

## 5. Configuration and Environment

### Environment Variables
- None found specific to streaming format. `queue_poll_timeout` read via dynamic config (`_get_queue_poll_timeout_seconds`).

### Configuration Files
- `configs/otel_config.py` (streaming endpoints excluded/noted).

### Feature Flags and Deployment Concerns
- Customer feature `requestHedging` gates hedged handler (`assistant_handlers.py:1761`).
- Proxy buffering: workflow stream sets `Cache-Control: no-cache` and `X-Accel-Buffering: no`; assistant stream sets no headers.

---

## 6. Risk Indicators

- Existing mechanism kept in place: NDJSON output and `NDJSON_MEDIA_TYPE` at 5+ sites, see Existing Implementations / Consumers.
- Existing mechanism kept in place: `strip_stream` parses NDJSON; any other body format passes through its parser (Section 2, Purpose D). Speculative: hiding must be verified against a non-NDJSON body, fail-open risk (it passes unparseable lines per `_strip_line`; not read).
- Three separate chunk loops (`_serve_data`, `_stream_agent_path`, `_serve_workflow_stream`) plus security-error and A2A generators: no single shared emit point found.
- Hedged handler has its own `StreamingResponse` and loop, distinct from standard handler.
- Final-chunk rules differ: confirmation-pending turns end without a `last` chunk; workflow always emits one.
- No tests found for `strip_stream` and workflow stream serving.
- Request-parameter name/shape undecided; the existing `stream` is a bool on two request models (`assistant.py:1824`, `workflow_execution.py:374`); `VirtualAssistantChatRequest` is separate.
- Workflow resume streaming and A2A / conversation-stream endpoints not fully researched.
- OpenAI chunk and done-marker format cannot be verified inside this repository.

---

## 7. Summary for Complexity Assessment

The change touches the REST, handler and service layers: two request models, the assistant standard and hedged handlers, the workflow streaming route in `routers/utils.py`, and the tool-output-visibility strip layer. All streaming today is NDJSON built from `StreamedGenerationResult` JSON strings flowing through `ThreadedGenerator` queues; there is no existing SSE or OpenAI-style emitter for CodeMie-owned streams, so the format conversion is new.

The chunk model is rich (text delta, thought, tool_call_pending, errors, a2ui, workflow_state, final result), and it already carries what the story's event kinds need. Five or six separate `StreamingResponse` sites and three chunk loops exist, and the hedged path is separate from the standard path. Tool-output hiding is applied after the fact on an NDJSON body, and authentication is applied before handlers, so both are upstream or downstream of the format.

Test posture is mixed: assistant streaming, hedged and callbacks have tests; `strip_stream` and workflow serving show no covering tests. Key risks: multiple emit points, hiding on a non-NDJSON body, differing final-chunk behaviour, and an unverified external format reference.

---

## 8. External References

None named by the task.
