# Technical Research

**Task**: empty-answer chat-history agent-streaming llm-content-extraction (EPMCDME-12260; subtasks 17344, 17346; backend only)
**Generated**: 2026-11-23
**Research path**: filesystem

---

## 1. Original Context

Parent EPMCDME-12260 Bug: "After several successful interactions, all further AI replies become empty in active chat session"; backend scope only (UI subtask EPMCDME-17345 is in another repo).

=== EPMCDME-17344 Backend: Empty Answer Recorded as a Failed Turn ===
Context: Today an empty final answer is logged as a warning, sent as a successful final chunk with no text and saved as a successful turn with an empty answer, on the streaming path and the non-streaming path alike. The background save used after the user disconnects does not read the success flag at all. Two agent types produce answers (the current agent and the older tools agent); the older one never sets a success flag. The next request drops the empty assistant turn from history but keeps the user message, so the model sees a message with no reply. Classified failures already travel as an error chunk with a short error text and are stored as failed; empty answers do not use this path.
Story: As a user chatting with an assistant, I want an empty answer to be recorded as a failed turn with its own error text so that every screen and every later request treats it as a failure and not as a blank success.
AC1: Given a turn whose final answer is empty (no text, or only whitespace, and no text was shown to the user while streaming), when the turn finishes on either agent type, then the final chunk reports a failed turn with an error text specific to empty answers.
AC2: Given a turn that ended in an empty answer, when it is saved on the streaming path, the background save after the user disconnects, or the non-streaming path, then it is stored as failed with the error text on all three paths.
AC3: Given a text answer cut off at the output limit, when the turn finishes, then it is kept as an answer and not marked failed.
AC4: Given a final message that ends in tool calls with no later text, when the turn finishes, then it is treated as an empty answer.
AC5: Given a turn ended in an empty answer, when it is recorded, then a log line and a counter are emitted with the model name, the kind of content the model returned and the finish reason, with a bounded set of label values.
AC6: Given a chat whose last turn failed with an empty answer, when the user sends the next message, then the failed turn and its user message are not part of what the assistant receives.
AC7: Given the user retries a failed empty turn, when the message is sent again, then the new attempt replaces the failed turn in the stored conversation and no second copy of the user message appears.
AC8: Given the user stops a response or closes the chat during generation, when the turn ends, then it keeps its stopped status and no empty-answer failure is recorded, on all three paths.
AC9: Given a turn that fails for another reason (provider error, tool failure, timeout) or a workflow, agent-to-agent, AgentCore or tool-confirmation turn, when it ends, then its chunks, status and messages are unchanged.
Out of scope: finding why the model returns empty (17346); the chat screen; migrating old stored rows; automatic retries.
Decisions: D5 what counts as empty; D6 log and counter labels; D7 record once on the backend, failed turn left out of the next request, retry replaces it.
Constraints: lands first. The terminal chunk and stored status are shared with other producers and consumers; the empty-answer rule applies to assistant chat turns only.

=== EPMCDME-17346 Backend: Find and Fix Causes of Empty Answers ===
Context: Candidates: answer text sits in a block other than the first one the system reads (e.g. a reasoning block), the final message ends in tool calls, a text-only answer is cut off at the output limit, or the empty history shape after a failed turn makes the next turn fail the same way. The ticket suspects a redeploy with the CDK (separate repo, not examinable).
AC1: Given the model returns its answer in several content blocks with a non-text block first, when the turn finishes, then the text of the answer is shown and the turn is not treated as empty.
AC2: Given a chat that was working and then starts returning empty answers because of a cause found by the investigation, when the cause is fixed, then the assistant keeps answering the user's valid messages.
AC3: ticket lists each cause with evidence. AC4: CDK hypothesis confirmed/ruled out or stated as not examinable. (AC3/AC4 are Jira comment work, not code.)
AC5: Given a turn that still ends empty for a cause not fixed here, it is still reported as a failed turn (17344) and not shown as an answer.
AC6: Given turns that return normal answers, their text, status and history are unchanged.

Earlier exploration leads were supplied (verified below). Specific questions: (1) retry with a failed turn's history_index vs upsert; (2) detecting "no text shown while streaming"; (3) where model name / content kind / finish reason are available; (4) whether stored ERROR messages carry an error field the UI reads; (5) tests per touched function.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: extract the answer text from model output**
- `src/codemie/core/utils.py:79-115` `extract_text_from_llm_output(llm_output, return_last=False)`: str as-is; list whose element `[0]` (or `[-1]` if return_last) is a dict -> `.get('text','')`; empty list -> ''; anything else `str(...)`. A non-text first block (thinking, tool_use) yields `''`; later text blocks are never read. A list whose indexed element is not a dict falls to `str(list)`.
- Consumers (all share the single-block rule): `agents/langgraph_event_adapter.py:221` and `:298` (streamed token per message), `:398` (supervisor tool-call message gate for `_on_llm_end`); `agents/langgraph_agent.py:1565` (`_get_last_ai_message_content` final answer), `:2013` (`LangGraphAgent.process_output`); `agents/assistant_agent.py:125`, `:764` (`AIToolsAgent.process_output`); `agents/callbacks/callback_utils.py:94`; `agents/supervisor/history.py:157,178`; `agents/supervisor/coordinator.py:228,253`; `workflows/callbacks/graph_callback.py:34`; `workflows/nodes/state_processor_node.py:138`. Also `assistant_agent.py:624-627` `generate` has its own inline `output[0].get('text','')`. No caller uses `return_last=True` in these hits.
- `agents/langgraph_agent.py:1987` `is_valid_ai_message`: `bool(message.content and isinstance AIMessage)`: a thinking-only content list is truthy, so such a message is "valid" but yields '' text.

**Purpose B: decide/record that the final answer is empty and tell the client**
- `langgraph_agent.py:1281-1290` `_finalize_stream_result`: only `logger.warning("Last AIMessage of agent is empty...")` when `not last_message` (falsy check: whitespace-only text is NOT empty here). Called from `_stream_graph` `:1182`; `_stream_graph` returns `last_message` (str | dict | BaseModel). Fallback `:1176-1180` uses `_last_subassistant_answer` (EPMCDME-14859) before finalize.
- `langgraph_agent.py:876-966` `stream()`: after `_agent_streaming` returns, sends final `StreamedGenerationResult(... last=True, success=True)` unconditionally (`:931-943`); `execution_error`/`agent_error` unset. `_pending_tool_confirmation` returns early (`:922`).
- `langgraph_agent.py:990-1071` `_send_error_to_thread` = the classified-failure pattern: final chunk `success=False`, `execution_error=<error_code>`, `agent_error=AgentErrorDetails(error_code,message)`, `generated` = joined chunks (+ error text only if no content, or token-limit). Messages from `config.AGENT_MSG_*` (`configs/config.py:1174-1188`; no empty-answer text exists).
- `assistant_agent.py:672-717` `AIToolsAgent.stream`: final chunk has no `success` (stays None), `generated="".join(chunks_collector)`; errors go through `send_error_response`. `process_chunk`/`process_output` `:748-765` append `extract_text_from_llm_output(output)` per chunk (can append '').
- Non-streaming: `LangGraphAgent.generate` `:809-873` -> `_invoke_agent` `:1372-1401` (`_build_generation_result(output, success=True)` regardless of content; failure -> `success=False`); `AIToolsAgent.generate` `:614-669` hardcodes `success=True` `:649` (pure-chain branch `:617-620` uses `agent_executor.generate()`).
- Streaming no-text-shown signal: `chunks_collector` (list of every streamed token text; appended via `langgraph_event_adapter.py:498-506` `process_agent_streaming` -> `process_output`, plus `agents/tools/agent.py:99` for sub-agent tools and `_send_error_to_thread`). `_send_error_to_thread:1031` already uses `not "".join(chunks_collector).strip()` as "nothing shown". Tokens reach the user via `agent_streaming_callback.py:165` / `chain_streaming_callback.py:29` (`generated_chunk`). `stream()` holds `chunks_collector` but `_stream_graph` return does not expose it; `_agent_streaming` `:1437` passes it down.
- Handlers (status derivation): `rest_api/handlers/assistant_handlers.py:855-883` `_handle_serve_success` (INTERRUPTED if `generator_queue.cancellation_reason == ABORTED_BY_USER`; ERROR if `getattr(response,"success",None) is False`; else SUCCESS); `hedged_handler.py:430-445` same rule on the hedged path; `assistant_handlers.py:1039-1087` `_drain_and_save_chat_history` (disconnect path): INTERRUPTED or SUCCESS only, never reads `success` (`:1057-1061`); `_handle_drain_error :1009` -> ERROR; `:1157-1259` `_background_generate` and `:1269-1322` `_handle_sync` build `ChatHistoryData(...)` without `status` -> dataclass default SUCCESS (`:126`); `_handle_sync` returns `BaseModelResponse(success=generation_result.success, agent_error=...)` `:1315-1322`. Chunk parsing `_read_streamed_chunk :802-817` keeps the last chunk with `generated is not None` (SimpleNamespace, so `execution_error`/`agent_error` readable via getattr). Other `ChatHistoryData` writers: `assistant_handlers.py:688,774,841,922,1140,1545,1576,1685`, `hedged_handler.py:407,637,795`, `tool_call_resume.py:324` (SUCCESS hardcoded).
- `_resolve_turn_status` (`service/conversation_service.py:461-471`): if last stored message is INTERRUPTED the new status becomes INTERRUPTED.
- Stopped state: `core/thread.py:74-78` `CancellationReason.ABORTED_BY_USER`; `ThreadedGenerator.send` is a no-op once closed (`thread.py:137-140`), so no final chunk reaches the queue after a stop; `_should_stop_streaming` `langgraph_agent.py:1221`; loops break with whatever `last_message` exists ("" possible), then `stream()` still builds and sends the final chunk (dropped if closed).

**Purpose C: finish reason / content kind / model name (for log + counter)**
- Model name: `self.llm_model` on both agents (`langgraph_agent.py:893`, `1714`); `save_chat_history` also computes `served_model` (routed) `assistant_handlers.py:433-435`.
- Finish reason: `AIMessage.response_metadata['stop_reason'|'finish_reason'|'stopReason']`; helpers `is_finish_reason_stop :1708`, `is_finish_reason_tool_calls :1720`, `is_finish_reason_truncated :1723`, `_get_truncation_indicator :1776` (returns raw indicator or None), `_detect_terminal_truncation :1734` sets `self._last_truncated` (only set when message passes the stop/truncated gate in the adapter `:226-229` / `:302-305`; reset at `:776`). The last AI message itself is not retained: `_get_last_ai_message_content` returns text only; the full message is available in `node_state["messages"][-1]` (`:1559`) and in `self._run_messages` (`_record_run_messages`, `_reset_run_messages :1458`).
- Content kind: nothing computes it today (str vs list of block types such as text/thinking/tool_use is not recorded). `AIMessage.tool_calls` / `invalid_tool_calls` check exists: `_has_tool_call_payload :1543-1549`.
- `AIToolsAgent` (LangChain AgentExecutor): no AIMessage retention, `process_chunk` sees `chunk["output"]` only.

**Purpose D: counter / log emission pattern**
- `service/monitoring/base_monitoring_service.py:160` `send_count_metric(name, description, unit, attributes, count, extra_log_fields)`; metric names in `metrics_constants.py` (e.g. `LLM_ERROR_TOTAL_METRIC = "codemie_llm_error_total"` `:48`, emitted via `send_log_metric` in `enterprise/litellm/proxy_router.py:1489` with try/except warning wrapper); `MetricsAttributes` in same module; `ConversationMonitoringService.send_conversation_metric` `conversation_monitoring_service.py:50` (success flag via `_build_conversation_attributes :197`, called from `ConversationService._handle_turn_completion`). Logging convention: `.ai-run/guides/development/logging-patterns.md`.

**Purpose E: build the history the next request sends to the model**
- Entry: `assistant_handlers.py:257-302` (projection mode) -> `ConversationHistoryProjectionService.build_for_request` `service/conversation/history_projection_service.py:76-133`; legacy `:314-351` -> `Conversation.to_chat_history` `rest_api/models/conversation.py:888-938`. Skipped when request already carries history (`:271`, `:327`).
- `to_chat_history`: dedups by `(role, history_index)` keeping the LAST occurrence; ignores `status`; plain mode `_build_plain_chat_history :217-224`. `_group_turns :227-241` groups by `history_index`, last user/assistant per index wins; `_render_turn :339` uses `assistant_message.message or ""`; empty-content messages dropped at `:121-130` (this is the "user kept, assistant dropped" shape). No place reads `GeneratedMessage.status` in history building (grep of `.status` in the projection service shows only tool-record statuses). Stored ERROR turns of ANY cause (timeout, provider error) are today replayed to the model with their error text as the assistant message.
- File collection also by history_index: `core/utils.py:531-597` `_should_include_message`/`_get_unique_messages_from_history` (dedups by `(role, history_index)` last wins).

**Purpose F: store a turn and replace on retry (question 1)**
- `ConversationService.upsert_chat_history` `service/conversation_service.py:539-626`: `request.history_index = _resolve_history_index(...)` (`:357-365`: client-supplied value used as is, else max+1); `replace_latest_variant = request.has_persisted_history_variant()` (`core/models.py:816`, backed by private `_history_variant_persisted`, set by `mark_history_variant_persisted()` at end of upsert `:626`); `Conversation.update_chat_history` `conversation.py:604-613` -> `_build_retained_history :578-602` removes the latest user+assistant message with the same `history_index` ONLY when `replace_latest_variant` is True, then appends the new `[user, assistant]`.
- Answer to (1): `_history_variant_persisted` is per request object (in-progress save then final save of the SAME request replaces). A new retry HTTP request is a fresh object with the flag False, so a retry carrying the failed turn's `history_index` does NOT remove the old pair: it appends a second `[user, assistant]` with the same index (duplicate rows). The read side collapses duplicates by `(role, history_index)` last-wins (`to_chat_history`, `_group_turns`, utils `:575`), which is the "variant" behaviour; the stored `conversation.history` list keeps both copies, and `message_exporter`/UI list reads see them unless they dedupe. Edit/resubmit elsewhere: `remove_conversation_history_index` (router `history.py:56-73`). Whether the UI sends `history_index` on retry is not visible in this repo.

**Other touched code**: `chains/base.py:63-104` `GenerationResult` (no content/empty field; validator warns on success with empty `generated`), `:126-153` `StreamedGenerationResult` (fields `success`, `execution_error`, `agent_error`, `error_details`); `rest_api/models/base.py:595` `ConversationStatus {SUCCESS, ERROR, INTERRUPTED}`; `core/models.py:895` `BaseModelResponse`.

### Decisions Already in the Code
- Failure convention: final chunk `success=False` + `execution_error` code + `agent_error{error_code,message}` (`langgraph_agent.py:1058-1070`); handlers map `success is False` -> `ConversationStatus.ERROR` on streaming (`assistant_handlers.py:867`) and hedged (`hedged_handler.py:433`) only. Recorded reason: docstring `:998-1014` (EPMCDME-14855).
- Stored error text: no dedicated field. For ERROR turns the text goes into `GeneratedMessage.message` (assistant response = `response.generated`); `GeneratedMessage` (`conversation.py:189-231`) has only `status: Optional[str]` (value string) and no `error`/`agent_error`/`execution_error` field; `_build_chat_history_messages` (`conversation.py:~540-575`) writes `status=turn.status.value`. So the UI-visible error text for a failed stored turn is the `message` itself (answer to question 4). `ChatTurnData`/`ChatHistoryData` carry no error field either.
- Truncation convention (EPMCDME-15787): text-only answer cut at output limit is kept (`_has_tool_call_payload :1543`, `_finalize_truncated_text` in adapter `:233`); tool-call truncation raises `TokenLimitExceededException` and is failed. Truncated-with-text is flagged via `_last_truncated`, which feeds `TaskResult.truncated` for workflows.
- Final-answer rule: `_get_last_ai_message_content :1551-1568` ignores any AI message that still has `tool_calls` (EPMCDME-14859); so a final message ending in tool calls leaves `last_message` stale/'' (AC4 shape). `invalid_tool_calls` is not checked there.
- Whitespace: `if not last_message` (truthiness), `.strip()` used in `_send_error_to_thread:1031`; two different definitions of "empty" exist.
- Disconnect decision: drain path only distinguishes INTERRUPTED/SUCCESS (`:1057`), `_handle_drain_error` marks ERROR for exceptions.
- Data direction: "failed turn excluded from the next request" needs stored `status` per assistant message to be read by history builders; today status is stored per assistant message but history is keyed by `history_index` with last-wins, user/assistant paired by index (user message has `status` None unless it is set elsewhere; `_build_chat_history_messages` sets `status` on the assistant message only per grep — user message status not verified). Usual alternative: filter at read in `to_chat_history`/`_group_turns`.

### Task Statements Checked Against the Code
- "empty final answer is logged as a warning": holds (`langgraph_agent.py:1286-1290`; AIToolsAgent logs nothing).
- "sent as a successful final chunk": holds for LangGraphAgent (`:941`); AIToolsAgent final chunk has `success` None (`assistant_agent.py:696-704`), handlers treat None as not failed.
- "saved as a successful turn" streaming/hedged: holds (default branch `:871`, `hedged :434`); sync/background: holds (default SUCCESS, `:1250-1257`, `:1302-1309`).
- "background save after the user disconnects does not read the success flag": holds (`:1057-1061`).
- "older agent never sets a success flag": holds for stream (`assistant_agent.py:696`) but its `generate` hardcodes `success=True` (`:649`) — nuance.
- "next request drops the empty assistant turn but keeps the user message": holds (`history_projection_service.py:121-130`; plain mode builds `AIMessage(content="")` at `:223` for empty text — plain path does not drop it there, verify per mode).
- "Classified failures ... stored as failed": holds for stream/hedged/timeout/drain-error; not for sync/background (`_handle_sync` stores SUCCESS even when `generation_result.success` is False — `:1302-1309`).
- AC7 "new attempt replaces the failed turn ... no second copy": contradicted for stored rows by default: a new request appends (see Purpose F); replacement exists only for same-request (in-progress -> final) saves. Keeps in place: read-side last-wins dedup (`to_chat_history`, `_group_turns`, `core/utils.py:575`; consumers: history building, file collection).
- AC6 "failed turn and its user message not part of what the assistant receives": no status filtering exists today; any failure (AC9 says other failures must stay unchanged) currently replays. Keeps in place the shared history builders (`build_for_request`, `to_chat_history`) used by every chat turn.
- "terminal chunk and stored status are shared with other producers and consumers": holds. Producers of `last=True` chunks: `langgraph_agent.py:931,1058`, `assistant_agent.py:696`, `agents/tools/agent.py:103`, `tool_call_confirmation_mixin.py:219,335`, `handlers` timeout builders (`_build_timeout_result`), workflows. Consumers of `success`/`status`: `assistant_handlers.py:867`, `hedged_handler.py:433`, `ConversationMonitoringService`, `tool_call_resume.py:324`.
- "AgentCore / A2A / workflow / confirmation turns unchanged": `tool_call_resume.py:324` always SUCCESS; `LangGraphAgent.invoke_with_a2a_output :1073`, `invoke_task`, workflow nodes use `extract_text_from_llm_output` and `_invoke_agent` (shared with `generate`). Any change in `_invoke_agent`/`_stream_graph` return semantics reaches those.
- "CDK redeploy suspected": unverified, separate repo not examinable.
- "answer text in a block other than the first": holds as a mechanism (`utils.py:110-111`); not confirmed with recorded model samples in repo (tests may include list-block fixtures: `tests/codemie/core/test_core_utils.py`).

### Consumers of Changed Contracts
- `extract_text_from_llm_output` (if its block rule changes): 14 call sites listed under Purpose A, including workflows, supervisor history/coordinator and callbacks outside chat turns (AC9/AC6 regression surface); tests `tests/codemie/core/test_core_utils.py` (13 hits), `tests/codemie/workflows/nodes/test_state_processor_node.py`, `test_transform_node.py`, `test_base_node_lifecycle.py`, `test_agent_node_context.py`.
- Final chunk `success`/`execution_error`/`agent_error`: read by `_handle_serve_success`, `hedged_handler` (`getattr(response,"success")`), `_read_streamed_chunk`; written by `_send_error_to_thread`, `stream()`, `AIToolsAgent.stream`. UI/other clients read the SSE chunk (outside repo).
- `ConversationStatus` stored value: `GeneratedMessage.status` read by `_resolve_turn_status` (`conversation_service.py:466-471`), `ConversationMonitoringService` success attribute, conversation list/export (`message_exporter.py`), history routers.
- `request.history_index` / `has_persisted_history_variant` / `_build_retained_history`: `upsert_chat_history`, `core/utils.py` file collection (`:531-597`, uses history_index), `a2ui_intake.py` (9 hits), `message_exporter.py` (18 hits), `tool_call_resume.py` (4), `routers/conversation/history.py`.
- `GenerationResult.success`: `_handle_sync :1319`, `invoke_with_a2a_output`, `_format_errors`, workflows (`TaskResult.from_agent_response`), AgentCore executors.

### Architecture and Layers Affected
- Agent layer (`agents/langgraph_agent.py`, `agents/assistant_agent.py`, `agents/langgraph_event_adapter.py`), core util (`core/utils.py`), handler layer (`rest_api/handlers/assistant_handlers.py`, `hedged_handler.py`), service layer (`service/conversation_service.py`, `service/conversation/history_projection_service.py`), model layer (`rest_api/models/conversation.py`, `chains/base.py`, `core/models.py`), monitoring (`service/monitoring/*`), config (`configs/config.py` AGENT_MSG_*).

### Integration Points
- LangGraph streaming (`stream_mode=["updates","messages"]`) -> event adapter -> thread_generator queue -> handler generator -> SSE and DB (Postgres conversation JSON history). Metrics via OTel/log metric helpers. Hedged handler is a second consumer of the same queue.

### Patterns and Conventions
- Error chunk via `_send_error_to_thread`-style `StreamedGenerationResult`; messages as `AGENT_MSG_*` config strings; error codes enum `ExecutionErrorEnum` / `core/errors.py` (`ExceptionClassificationPipeline`, `AgentErrorDetails`).
- Metric pattern: constant in `metrics_constants.py` + `send_count_metric`/`send_log_metric` wrapped in try/except; `limit_string` helper in base_monitoring_service for bounding values.
- Sonar-style cognitive-complexity limits motivate small helpers (comment `langgraph_agent.py:1198-1200`). EPMCDME ticket ids in comments are the convention.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`AGENTS.md` routes to `.ai-run/guides/` (agents/langchain-agent-patterns.md, development/error-handling.md, logging-patterns.md, testing/testing-patterns.md, quality-gates.md). Not read in depth; code is the source of truth for the above. Tests/git only on explicit request per AGENTS.md.

### Architectural Decisions
Inline: EPMCDME-14855 (short agent_error), EPMCDME-14859 (tool-call preamble / sub-agent fallback), EPMCDME-15787 (truncated text kept), EPMCDME-16233 (stream aborted), EPMCDME-14145 (terminal truncation flag).

### Derived Conventions
See Section 2 Patterns.

---

## 4. Testing Landscape

### Existing Coverage (by touched function)
- `extract_text_from_llm_output`: `tests/codemie/core/test_core_utils.py`.
- `LangGraphAgent._stream_graph` / `_finalize_stream_result` / `_get_last_ai_message_content` / fallback: `tests/codemie/agents/test_langgraph_multi_assistant_supervisor.py` (`test_stream_graph_*` ~295-387, `stream()` ~1127-1196); truncation: `test_langgraph_truncation.py` (28 hits incl. `_send_error_to_thread`/`_last_truncated`), `test_langgraph_supervisor_truncation_stops_loop.py`, `test_langgraph_truncation_status_report.py`; event adapter: `test_langgraph_event_adapter.py`; tool confirmation: `test_langgraph_tool_confirmation.py` (stubs `_stream_graph`); `tests/codemie/service/assistant/test_langgraph_assistant.py`; `tests/codemie/agents/test_agent_spend_origin.py` (calls `agent.stream()`).
- `AIToolsAgent`: `tests/codemie/agents/test_assistant_agent.py`, `test_assistant_agent/test_agent_streaming.py` (`test_agent_streaming_with_empty_chunk :118`), `test_agent_error_flow.py` (stream error), `test_invoke_method_error_handling.py`.
- Handlers: `tests/codemie/rest_api/handlers/test_assistant_handlers.py` (16 hits), `test_assistant_handlers_streaming.py` (`_serve_data` queue-empty tests ~491-559, error format tests), `test_hedged_handler.py`, `tests/codemie/rest_api/routers/test_assistant_refresh_flow.py` (history population).
- History/storage: `tests/codemie/service/conversation/test_history_projection_service.py` (26 hits), `tests/codemie/service/test_conversation_service.py` (26 history_index/variant hits), `tests/codemie/rest_api/models/test_conversation_a2ui_history.py`.
- Monitoring: `tests/codemie/service/monitoring/` (per-service tests; `test_skill_monitoring_service.py` etc.). No test for `ConversationMonitoringService` empty counter (new).

### Testing Framework and Patterns
pytest, MagicMock/patch.object on agent internals (`_stream_graph`, `agent_executor`), SimpleNamespace chunks, ThreadedGenerator with queue; `fixtures` per file.

### Coverage Gaps
No test asserts empty-answer behaviour (success flag, status, retry replacement, `status`-aware history); no test for drain path status derivation with `success=False`; no test on multi-block content with non-text first block in agent path; sync/background status not asserted.

---

## 5. Configuration and Environment

### Environment Variables
`HIDE_AGENT_STREAMING_EXCEPTIONS` (`config.py:1191`), `AGENT_MSG_*` (`:1174-1188`), `AGENT_TRUNCATION_STATUS_REPORT_*`, `AI_AGENT_HISTORY_REPLAY_FULL_TOOL_TURNS`/`..._SUMMARIZED_TOOL_TURNS` (history replay).

### Configuration Files
`src/codemie/configs/config.py` (pydantic settings). No empty-answer setting exists.

### Feature Flags and Deployment Concerns
None found for empty-answer; CDK deployment out of reach. History replay mode: `_resolve_history_projection_mode` (PLAIN_CHAT_MODE / TEXT_LEDGER_MODE / NATIVE_TOOLS_MODE) in `assistant_handlers.py:~390-408`.

---

## 6. Risk Indicators

- `extract_text_from_llm_output` is shared by ~14 call sites outside chat (workflows, supervisor history, callbacks); any change to its block rule reaches AC9 surfaces (`core/utils.py:79`).
- "Empty" is defined in two ways today (truthiness `langgraph_agent.py:1286` vs `.strip()` `:1031`); whitespace-only text (D5) differs between them.
- Final chunk is built in `stream()` which does not see `chunks_collector` text or the last AIMessage metadata from `_stream_graph` return; finish reason/content kind are not retained anywhere (`_get_last_ai_message_content` returns text only).
- Structured responses (dict/BaseModel) can be the legitimate final answer (`_update_last_message_if_needed :1253`); `not last_message` semantics differ for these.
- Stop vs empty: `ThreadedGenerator.send` drops chunks after close (`thread.py:137`); AC8 depends on `cancellation_reason` read in handlers on three paths (`ABORTED_BY_USER` exists only on `_serve_data`/drain; background and sync have no such field).
- Status is decided in four separate places (`_handle_serve_success`, hedged `:431`, `_drain_and_save_chat_history`, sync/background default) with differing rules; the drain path and sync/background ignore the success flag.
- Retry replacement is not implemented for new requests (`has_persisted_history_variant` per-object); duplicate stored pairs with the same `history_index` today, relied upon by last-wins readers (message_exporter, a2ui_intake, file collection).
- Speculative: history filtering by stored status in the shared builders would also affect other ERROR turns (AC9) unless distinguished; the stored row has only `status` + `message`, no error code field to distinguish empty-answer failures from other failures.
- AIToolsAgent `generate` hardcodes `success=True` and stream sends `success=None`; pure-chain branches (`is_pure_chain`) return early with other result shapes.
- Plain-chat history path (`_build_plain_chat_history :223`) builds `AIMessage(content="")` for empty text and does not use the empty-content filter at `:121-130`.
- No guide read in depth (`.ai-run/guides/*` only listed); tests exist for neighbouring paths only.

---

## 7. Summary for Complexity Assessment

Layers: agent (LangGraphAgent, AIToolsAgent, event adapter), core utility, REST handlers (streaming, hedged, drain, sync, background), conversation service/model/history projection, monitoring. Roughly 8-10 production files across 5 layers, plus a shared text-extraction helper with ~14 consumers (including workflows and supervisor), and a new metric/log/config message.

Novelty is moderate: the failure-chunk pattern, status mapping and monitoring helpers exist, but three things have no existing mechanism: content-kind/finish-reason capture for the final message, status-aware history exclusion, and replace-on-retry for a fresh request (current upsert appends; replacement is per-request-object only). Stored ERROR rows have no error field, only status + message.

Test posture: neighbouring tests are plentiful (agents, handlers, history projection, conversation service) but none covers empty answers; the three save paths and the stop-vs-empty distinction are untested. Key risks: shared contracts (terminal chunk, status, history builders, `extract_text_from_llm_output`), divergent status derivation across paths, and AC8/AC9 non-regression.

---

## 8. External References

None named by the task (CDK repository named as hypothesis only; separate repo, not examinable and not read).
