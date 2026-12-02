# Technical Research (sliced) — Backend: find and fix causes of empty answers

**Sliced from**: ../../technical-analysis.md (EPMCDME-12260). **Scope**: `codemie` only. Other repositories and slices appear only as contracts.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: "Every prompt gets a non-empty reply or a visible error" (producing the final text).
- `codemie:src/codemie/agents/langgraph_agent.py:1549-1566` `_get_last_ai_message_content` — final text of a turn = last "agent"/"supervisor" update message, only if `is_valid_ai_message` (`:1984`, `bool(message.content and AIMessage)`) AND no `tool_calls`; text via `extract_text_from_llm_output`. Otherwise `""`. Structured output via `generate_structured_response`.
- `codemie:src/codemie/core/utils.py:78-114` `extract_text_from_llm_output` — list content returns `llm_output[0].get('text','')` (index 0 unless `return_last`; no caller passes `return_last`, grep). A first block without a `text` key (e.g. thinking / tool_use block) yields `""`. Non-str/list falls to `str(...)`.
- `langgraph_agent.py:1095-1185` `_stream_graph` — loops chunks; `last_message` stays `""` if no chunk qualified. Only fallback: `_last_subassistant_answer` (supervisor mode, `:1172-1178`). Then `_finalize_stream_result` (`:1279-1290`): on empty `last_message` only `logger.warning("Last AIMessage of agent is empty...")`; no exception, no error chunk.
- `langgraph_agent.py:874-964` `stream()` — after `_agent_streaming`, always sends final `StreamedGenerationResult(generated=result, last=True, success=True)` (`:930-943`), including when `result == ""`.
- `codemie:src/codemie/chains/base.py:126-155` `StreamedGenerationResult` — `generated: Optional[str]=None`, `success` default `None`, `execution_error` default `None`.
- `langgraph_agent.py:376-` / `agents/assistant_agent.py:684-` (`AIToolsAgent.stream`) — legacy agent: final chunk `generated="".join(chunks_collector)`, no `success`, no empty check; `AIToolsAgent.process_output` appends `extract_text_from_llm_output(output)` (`:748-752`). `AIToolsAgent.generate` (`:600-640`) returns `success=True` with `output.get('output','')`, `output[0].get('text','')` for list output.
- Sync path: `langgraph_agent.py:807-872` `generate()` → `_invoke_agent` (`:1370-1399`) → `GenerationResult(success=True)` regardless of empty `output`; `rest_api/handlers/assistant_handlers.py:1317-1370` `_handle_sync` saves `string_response` and returns `success=generation_result.success`. `calculate_tokens(json.dumps(output))` runs on empty output (`:841`).

Purpose B: "A failure is shown, logged and retryable" (error path).
- `langgraph_agent.py:988-1069` `_send_error_to_thread` — on exception: classifies via `handle_agent_exception` (`codemie:src/codemie/enterprise/litellm/proxy_router.py:1428`, also emits `LLM_ERROR_TOTAL_METRIC` log metric at `:1451`), sends final chunk `success=False`, `execution_error`, short `agent_error`. Appends error text to `generated` only when no text streamed or on token-limit/max-tool-error.
- Error classes mapped: `core/error_constants.py:103,127,211,235-238,298` (context length / `ContextWindowExceededError`) → `LITELLM_MSG_CONTEXT_LENGTH` (`configs/config.py:1132`); `AGENT_MSG_*` texts `configs/config.py:1156-1170`.
- Truncation: `core/exceptions.py:302` `TokenLimitExceededException`; `langgraph_event_adapter.py:35-49` `get_truncation_indicator` (`finish_reason` length/max_tokens, `stop_reason` max_tokens); tool-call truncation raises (`langgraph_agent.py:1750-1870`), text-only truncation is "kept" (`langgraph_event_adapter.py:_finalize_truncated_text`, logs `truncated_response ... action=kept`). Consecutive tool errors: `AI_AGENT_MAX_CONSECUTIVE_TOOL_ERRORS=5` (`config.py:933`) → `MaxConsecutiveToolErrorsExceededException` (`langgraph_agent.py:1963`).
- Swallowed/quiet paths: `StreamAbortedException` in `stream()` (`:947-951`) and `_invoke_agent` (`:1390-1396`, returns `success=False` with `""`) send **no** error chunk (by design, EPMCDME-16233: listener already gone). Callback failures in `LangGraphCallbackBridge` are logged only (`langgraph_event_adapter.py:67-160`).
- Stream stall: `handlers/assistant_handlers.py:_serve_data` `queue.Empty` after `AI_AGENT_QUEUE_POLL_TIMEOUT_SECONDS` (`config.py:943`, default derived from longest tool timeout + 120 s margin) → `_build_timeout_result`, saved `ConversationStatus.ERROR`.

Purpose C: "History is preserved and replayed on the next turn".
- Persist: `assistant_handlers.py:458-505` `save_chat_history` → `ConversationService.upsert_chat_history` (`service/conversation_service.py:507`). `_handle_stream` first saves a placeholder with `in_progress=True` (`:~727`). Final save in `_handle_serve_success` (`:903-931`): status `INTERRUPTED` if user-aborted, `ERROR` if last chunk `success is False`, else `SUCCESS`; `response=response.generated`.
- Chunk reader `_read_streamed_chunk` (`:850-865`): replaces the tracked result whenever `generated is not None`, so `""` overwrites prior text and is stored as the assistant message with status SUCCESS.
- Background drainer `_drain_and_save_chat_history` (`:1087-1135`) (client disconnected mid-stream): status is SUCCESS unless user-aborted; it does **not** consult `response.success`, so a `success=False` terminal chunk is saved as SUCCESS on this path.
- Replay: `_populate_conversation_history` (`:237-303`) → `ConversationHistoryProjectionService.build_for_request` (`service/conversation/history_projection_service.py:72-130`), flag `AI_AGENT_CONVERSATION_REPLAY_V2_ENABLED=True` (`config.py:945`; also dynamic config key). Messages with falsy `content` are dropped (`:117-127`; `_render_turn:263-290`, `_should_append_assistant_message:395-398` returns False for empty text); same rule in `agents/agent_runtime_utils.py:73-90` `filter_history` (legacy path `:77-80`). Test: `tests/codemie/agents/test_langgraph_truncation.py:466 test_filter_history_removes_empty_messages`. Result: a persisted empty assistant turn leaves its user message in replayed history with no assistant counterpart.
- Legacy replay: `rest_api/models/conversation.py:878-` `to_chat_history` (keeps `message.message or ""`, so empty strings pass to `transform_history` `agent_runtime_utils.py:54-70`, then `filter_history` drops them).
- Size control: `ConversationHistoryCompactionService` (`service/conversation/history_compaction_service.py`), wired in `langgraph_agent.py:255` and `assistant_agent.py:460`, gated by `AI_AGENT_HISTORY_COMPACTION_ENABLED=False` default (`config.py:951`; trigger tokens 120000). Tool replay windows: `AI_AGENT_HISTORY_REPLAY_FULL_TOOL_TURNS=4`, `..._SUMMARIZED_TOOL_TURNS=6` (`config.py:946-947`) — history shape changes after N=4/6 tool-using turns.

### Decisions Already in the Code

- Empty assistant text is treated as "nothing to replay": filtered from history (`history_projection_service.py:117-127`, `agent_runtime_utils.py:73-90`); alternative: keep a placeholder or drop the whole turn; reason: none found (tests at `test_langgraph_truncation.py:466`).
- Empty final answer is a warning, not a failure: `langgraph_agent.py:1286-1290` logs `warning`; no `success=False`. Reason: none found.
- Text-only answer cut at output-token limit is kept, not failed: comment `langgraph_agent.py:1531-1534` cites EPMCDME-15787; `_finalize_truncated_text` logs `action=kept`.
- A preamble with `tool_calls` is never the turn's final answer: `langgraph_agent.py:1560-1562` (EPMCDME-14859).
- Aborted/closed stream sends no error: EPMCDME-16233 comments at `langgraph_agent.py:742,824,947,1076,1155`.
- Error text for the client is the short `agent_error` (not stacktraces, not partial model output): `_send_error_to_thread` docstring (EPMCDME-14855); UI mirrors it in `_classifyTerminalChunk` docstring.
- Convention for new failure signals: terminal chunk `success`/`execution_error`/`agent_error` (`chains/base.py:126-155`) → UI `_classifyTerminalChunk`; persisted as `ConversationStatus.ERROR` by `_handle_serve_success`.
- Conversation turn model: user and assistant rows keyed by `(role, history_index)` (`conversation.py:878-`, `history_projection_service.py:_group_turns:142-157`); an empty assistant row is stored, not omitted.

### Where an empty reply can originate (map, backend `codemie`)

1. Provider returns empty content with `finish_reason=stop` and no tool calls: `is_valid_ai_message` false → `last_message=""` → success chunk (`langgraph_agent.py:1549-1566,1984`).
2. Content is a list whose first block has no `text` (thinking/tool_use/other types): `extract_text_from_llm_output` returns `""` (`core/utils.py:108-110`); same in `AIToolsAgent.generate` (`assistant_agent.py:~616`) and `process_output`.
3. Last message is an AIMessage with `tool_calls` and the loop ends without a later text message: excluded by `not message.tool_calls` (`:1560`).
4. Output-token truncation with no text: text-only truncation is kept as-is (even if empty) (`langgraph_event_adapter.py:_finalize_truncated_text`).
5. Structured response path: `value.get("generate_structured_response")` may be falsy/non-string (`:1563-1565`); `generated` is `json.dumps` of dict/BaseModel (`:918`).
6. Supervisor mode: empty final supervisor turn is replaced by the sub-agent answer only if one exists (`:1172-1178`).
7. Quiet exits: `StreamAbortedException` / closed generator (`:947-951`, `:1219-1227`) produce no chunk; `_should_stop_streaming` break leaves `last_message` partial/empty.
8. Callback exceptions are logged, not raised (`langgraph_event_adapter.py:67-160`).
9. Persisted-then-dropped: a previously empty assistant turn is dropped at replay (`history_projection_service.py:117-127`), changing the next request's message sequence.

### Consumers of Changed Contracts

Contract: terminal stream chunk (`success`, `execution_error`, `agent_error`, `generated`, `last`) and persisted `ConversationStatus`/assistant `message`.
- Producers: `langgraph_agent.py:930,1057` (LangGraphAgent); `assistant_agent.py:684` (AIToolsAgent, no `success`); `agents/tools/agent.py:107`; `agents/tool_confirmation/tool_call_confirmation_mixin.py:220,318,335`; A2A handler `assistant_handlers.py:1448-1700`; workflows `workflows/workflow.py:1276`, `workflows/callbacks/graph_callback.py:42-115`; `agents/aws_bedrock/agentcore_executor.py`.
- Consumers (backend): `assistant_handlers.py:850-865` `_read_streamed_chunk`, `:903-931`, `:1087-1135`, `:1317-1370`; `core/thought_queue.py:61` (`StreamedGenerationResult.model_validate`); `ConversationService.upsert_chat_history`.
- Consumers (UI, reference only, `codemie-ui`): terminal chunk `success`/`execution_error`/`agent_error`/`generated`/`last` and persisted `ConversationStatus` on the assistant message.

### Task Statements Checked Against the Code

- "initial turns are processed, subsequent replies fully empty; UI not cleared, no error shown" — **holds as reachable**: a turn whose last AI message is empty ends `success=True, generated=""` (`langgraph_agent.py:930-943`), is saved SUCCESS with `""` (`assistant_handlers.py:850-865,903-931`), and the UI classifies it as not an error (`chatGeneration.ts:2175-2189`) and leaves `response` unset (`:2005-2010`). Root cause producing the empty message: unverified (see below).
- "may appear after deploying/redeploying the agent using Codemie CDK" — **unverified**: CDK is in an external repo (`codemie-ai/codemie-cdk`) not in the workspace; nothing in `codemie` references CDK (`grep -i cdk` in src/docs/deploy-templates: no hits). What would settle it: CDK repo's deploy output vs the backend's `deploy-templates/` and backend logs at the time of failure.
- "after N turns every reply is empty (persistent)" — **unverified as a cause chain**; code facts that bear on persistence: empty replies are dropped from replay (a user message appears without its assistant reply), tool-replay windows change after 4/6 tool turns, compaction is off by default, no history-size cap otherwise found. A context-window error on the model would take the error path (classified `LITE_LLM_CONTEXT_WINDOW_EXCEEDED_ERROR`), not the empty path.
- "no error or retry option is presented" — **holds** for the stream path as above; for the sync/non-stream path the UI shows `DEFAULT_ERROR_MESSAGE` for an empty `generated` (`chatGeneration.ts:1950-1961`).
- "Failure scenarios (including deployment impacts) are logged" (AC4) — partially present: exceptions emit `LLM_ERROR_TOTAL_METRIC` (`proxy_router.py:1451`); the empty-reply case emits only the `logger.warning` at `langgraph_agent.py:1288`; no metric/log tied to deployment.
- Related EPMCDME-10568 / EPMCDME-8794 — **unverified** (Jira not in reach); no code marker for either ID in `codemie/src` or `codemie-ui/src` was checked beyond the grep above.


---

## 4. Testing Landscape

### Existing Coverage
- Backend: `tests/codemie/agents/test_langgraph_event_adapter.py`, `test_langgraph_truncation.py` (incl. `test_filter_history_removes_empty_messages:466`), `test_langgraph_truncation_status_report.py`, `test_assistant_agent/test_agent_streaming.py` (`test_agent_streaming_with_empty_chunk:118` — empty chunk only), `service/assistant/test_langgraph_assistant.py`, `core/test_core_utils.py` (covers `extract_text_from_llm_output`).

## 5. Configuration and Environment

### Environment Variables
`AI_AGENT_CONVERSATION_REPLAY_V2_ENABLED` (True; also dynamic key `AI_AGENT_CONVERSATION_REPLAY_V2_ENABLED_KEY`), `AI_AGENT_HISTORY_COMPACTION_ENABLED` (False), `AI_AGENT_HISTORY_COMPACTION_TOKEN_LIMIT` (120000), `AI_AGENT_HISTORY_REPLAY_FULL_TOOL_TURNS` (4) / `..._SUMMARIZED_TOOL_TURNS` (6), `AI_AGENT_QUEUE_POLL_TIMEOUT_SECONDS` / `..._MARGIN_SECONDS` (120), `AI_AGENT_MAX_CONSECUTIVE_TOOL_ERRORS` (5), `HIDE_AGENT_STREAMING_EXCEPTIONS` (False), `AGENT_MSG_*`, `LITELLM_MSG_CONTEXT_LENGTH`, `LITELLM_REQUEST_TIMEOUT` (5.0), `AGENT_TRUNCATION_STATUS_REPORT_ENABLED` (True). All in `codemie/src/codemie/configs/config.py:928-1173`.

### Configuration Files
`codemie/litellm_config.yaml` (model/proxy config), `codemie/deploy-templates/`, `codemie/config/` — not read for this task.

### Feature Flags and Deployment Concerns
Replay v2 and compaction flags above. No CDK reference in `codemie` or `codemie-ui`; the CDK repo is external.

---

## 6. Risk Indicators

- Empty terminal outcome is classified success on three layers: `langgraph_agent.py:930-943` (`success=True`), `assistant_handlers.py:903-931` (SUCCESS), `chatGeneration.ts:2175-2189` (no error). See "Where an empty reply can originate".
- `StreamedGenerationResult.generated` defaults to `None` and `success` to `None` (`chains/base.py:126-155`); `AIToolsAgent.stream` never sets `success` (`assistant_agent.py:684`), so UI's "missing success is not a failure" rule applies to it.
- Drainer path saves SUCCESS ignoring `success=False` (`assistant_handlers.py:1087-1135`), so error turns after client disconnect are stored as success — related to EPMCDME-8794-type misleading UI (unverified).
- Persisted empty assistant turn plus replay filtering (`history_projection_service.py:117-127`, `agent_runtime_utils.py:73-90`) alters the next request's message sequence. Speculative: this could make an empty outcome self-perpetuating for some providers; no test or log evidence found.
- `extract_text_from_llm_output` first-block-only behaviour (`core/utils.py:108-110`) with providers returning multi-block content. Speculative: could be a source of empty text for thinking-enabled models.
- Persisted `status=error` not rendered in UI (`ChatAiMessage.tsx`), so reload of an error/empty turn shows a blank AI bubble (verified by grep only, not by running the UI).
- Quiet exits (`StreamAbortedException`, closed generator) intentionally send no chunk (EPMCDME-16233); any change to "always emit an outcome" must keep that behaviour.
- Shared contracts have many producers (workflows, A2A, AgentCore, tool confirmation) and a shared page consumer; terminal-chunk or `ConversationStatus` changes reach all of them.
- CDK/deploy hypothesis cannot be examined in this workspace (external repo); no backend logging ties empty replies to a deployment event.
- Documentation gap: no ADR for empty-reply semantics; related Jira tickets not accessible.

---

