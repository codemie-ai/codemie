# EPMCDME-12260 Empty AI Answers (backend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Record an empty final answer as a FAILED turn with its own error text (17344) and fix the extractor that causes some empties (17346).

**Architecture:** One shared helper defines "empty" and the error text; agents emit the existing failure-chunk shape (`success=False`, `execution_error`, `AgentErrorDetails`); handlers map it to ERROR on every save path; history builders skip stored empty-answer failures; upsert replaces them on retry.

**Tech Stack:** Python, pytest, LangGraph/LangChain, FastAPI handlers, OTel-style monitoring helpers.

**Spec:** none (inline requirements = EPMCDME-17344 and EPMCDME-17346 ACs, see `technical-analysis.md` section 1).

Commit per task using the repository's existing convention (`EPMCDME-12260: Description`). Never commit `.ai-run/sdlc-factory/doctor.json`. Per task: `make ruff`, then the narrowest `pytest <file> -p no:xdist`. New files get the Apache license header.

## Acceptance criteria

Not applicable (ACs live in the ticket text in the analysis).

## Global Constraints

- Empty-answer rule applies to assistant chat turns only (LangGraphAgent/AIToolsAgent `stream()` and `generate()`), never `_invoke_agent` callers (workflow, A2A, AgentCore, tool confirmation).
- Other failure kinds, their chunks, stored status and history replay stay unchanged (AC9).
- Metric/log label values must be bounded.

## Assumptions / Design decisions

- (a) One helper `is_empty_answer(value) -> bool` in new `src/codemie/core/empty_answer.py`: None, or str with `.strip() == ""`, is empty; non-empty dict/BaseModel (structured answer) is NOT empty. Replaces the truthiness check in `_finalize_stream_result` and is used by both agents.
- (b) Content kind and finish reason come from the last `AIMessage` in `self._run_messages` (LangGraphAgent; reset where `_last_truncated` is reset, `:776`), captured by `describe_final_message(msg) -> EmptyAnswerInfo(content_kind, finish_reason)`. AIToolsAgent retains no AIMessage, so it reports `unknown`/`unknown`. Bounded values: kind in {`string`, `text_blocks`, `thinking_only`, `tool_calls`, `other`, `none`, `unknown`}; finish reason in {`stop`, `length`, `tool_calls`, `other`, `unknown`}; model name via `limit_string`.
- (c) Empty-answer failures are identified in stored rows by assistant `status == ERROR` AND `message == config.AGENT_MSG_EMPTY_ANSWER` (exact). No schema change, no migration; least invasive. Consequence: the constant is a contract; changing its text orphans old rows (accepted, old rows are out of scope).
- (d) Retry replacement: in `ConversationService.upsert_chat_history`, `replace_latest_variant = request.has_persisted_history_variant() or <latest assistant at request.history_index is an empty-answer failure>`. Existing `_build_retained_history` then removes the failed user+assistant pair. Last-wins readers keep working (one pair remains).
- (e) Stop/abort: agents never declare an empty failure when stop was requested (`_should_stop_streaming()` true or generator closed/`cancellation_reason` set), and handlers check ABORTED_BY_USER before the empty-failure mapping on streaming, hedged and drain paths. Sync/background have no user-stop concept; they only map an explicit empty-answer result to ERROR, so a stop cannot produce one.

## Review Focus

- Whitespace-only final text with no streamed text: failed, not success (Task 1, 2).
- Text truncated at output limit stays SUCCESS (Task 2).
- Final message ending in tool calls with no later text is failed (Task 2).
- Stopped turn with empty output stays INTERRUPTED on all paths (Task 2, 3).
- Non-empty-answer ERROR turns (timeout, provider error) still replay in history (Task 4).
- Streamed text shown but final answer empty is NOT failed (Task 2).

---

### Task 1: Shared empty-answer helper, error text, log and counter

**Files:**
- Create: `src/codemie/core/empty_answer.py`
- Modify: `src/codemie/configs/config.py:1174-1188` (add `AGENT_MSG_EMPTY_ANSWER`), `src/codemie/service/monitoring/metrics_constants.py` (add `EMPTY_ANSWER_TOTAL_METRIC = "codemie_empty_answer_total"`), `src/codemie/service/monitoring/conversation_monitoring_service.py:50` area (add `send_empty_answer_metric`)
- Test: `tests/codemie/core/test_empty_answer.py`, `tests/codemie/service/monitoring/test_conversation_monitoring_empty_answer.py`

**Interfaces:**
- Produces: `EMPTY_ANSWER_ERROR_CODE: str`; `is_empty_answer(value: Any) -> bool`; `is_empty_answer_failure(status: str | None, message: str | None) -> bool`; `@dataclass EmptyAnswerInfo(content_kind: str, finish_reason: str)`; `describe_final_message(msg: BaseMessage | None) -> EmptyAnswerInfo`; `record_empty_answer(model: str, info: EmptyAnswerInfo) -> None` (one `logger.warning` plus one counter via monitoring, wrapped in try/except like `proxy_router.py:1489`).

- [ ] **Step 1: Failing tests.** `test_is_empty_answer` (None, "", "  \n" True; "x", {"a":1} False); `test_describe_final_message` (str, `[thinking]` -> `thinking_only`, `[text]`, tool_calls msg, `response_metadata` `stop_reason`/`finish_reason`/`stopReason` with unknown value -> `other`); `test_record_empty_answer_emits_one_log_and_one_counter` asserting attributes model/content_kind/finish_reason; `test_is_empty_answer_failure_matches_only_constant_with_error_status`.
- [ ] **Step 2:** Run both test files; expect ImportError/FAIL.
- [ ] **Step 3:** Implement per signatures; follow `.ai-run/guides/development/logging-patterns.md`; reuse `is_finish_reason_*`/`_get_truncation_indicator` logic from `langgraph_agent.py:1708-1776` rather than duplicating (extract to the new module only if import-cycle free, else mirror the three key names).
- [ ] **Step 4:** Run tests; expect PASS.
- [ ] **Step 5:** `make ruff`; commit.

Test-first: yes — `test_is_empty_answer` fails because the module does not exist.

### Task 2: Both agents report an empty answer as a failed final chunk

**Files:**
- Modify: `src/codemie/agents/langgraph_agent.py` (`stream()` `:931-943` final chunk; `generate()` `:809-873`; `_finalize_stream_result :1281-1290`; reset of run state `:776`; `_get_last_ai_message_content :1551`), `src/codemie/agents/assistant_agent.py` (`stream` `:696-704`, `generate` `:649`; chain branch `:617-620` untouched)
- Test: `tests/codemie/agents/test_langgraph_empty_answer.py`, `tests/codemie/agents/test_assistant_agent/test_empty_answer.py`

**Interfaces:**
- Consumes: Task 1 helpers.
- Produces: private `LangGraphAgent._build_empty_answer_result(...)` returning the final `StreamedGenerationResult` in the `_send_error_to_thread` shape (`last=True`, `success=False`, `execution_error=EMPTY_ANSWER_ERROR_CODE`, `agent_error=AgentErrorDetails(error_code, message=AGENT_MSG_EMPTY_ANSWER)`, `generated=AGENT_MSG_EMPTY_ANSWER`); `generate()` returns `GenerationResult(success=False, ...)` with the same text.

- [ ] **Step 1: Failing tests** (patch `_stream_graph`, `_invoke_agent`, `agent_executor` like existing tests): empty/whitespace final + no chunks -> failed chunk and one `record_empty_answer` call; empty final but `chunks_collector` has text -> success unchanged; truncated text answer -> success; final AIMessage with tool_calls and no later text -> failed; `_should_stop_streaming` true / closed generator -> no failure, no counter; thinking-only content list -> failed with kind `thinking_only`; AIToolsAgent stream and generate each: empty -> `success=False` + text; non-empty -> unchanged (`success` stays None on stream); structured dict answer -> success.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Condition = `is_empty_answer(last_message) and is_empty_answer("".join(chunks_collector)) and not stop_requested`; when true call `record_empty_answer` once and build the failure result. Keep the existing log in `_finalize_stream_result` but switch its test to `is_empty_answer`, ensuring one empty-answer log line total (the new one; downgrade the old to debug). Retain last AI message in `_run_messages` for `describe_final_message`. Do not touch `_invoke_agent` or tool-confirmation early return (`:922`).
- [ ] **Step 4:** Run both test files plus `test_langgraph_truncation.py` and `test_agent_streaming.py`; expect PASS.
- [ ] **Step 5:** `make ruff`; commit.

Test-first: yes — empty final answer currently yields `success=True`, test asserts `success is False` and the error text.

### Task 3: Handlers store ERROR on every save path and keep INTERRUPTED on stop

**Files:**
- Modify: `src/codemie/rest_api/handlers/assistant_handlers.py` (`_handle_serve_success :855-883`, `_drain_and_save_chat_history :1039-1087` status at `:1057-1061`, `_background_generate :1157-1259`, `_handle_sync :1269-1322`), `src/codemie/rest_api/handlers/hedged_handler.py:430-445`
- Test: `tests/codemie/rest_api/handlers/test_assistant_handlers_empty_answer.py`, extend `test_hedged_handler.py`

**Interfaces:**
- Consumes: `EMPTY_ANSWER_ERROR_CODE`.
- Produces: private `_resolve_turn_status_from_result(response, cancellation_reason) -> ConversationStatus` in `assistant_handlers.py`: ABORTED_BY_USER -> INTERRUPTED first; else `success is False` -> ERROR (streaming/hedged, as today); drain additionally maps an empty-answer result (`success is False` and `execution_error == EMPTY_ANSWER_ERROR_CODE`) to ERROR; sync/background map ERROR only for the empty-answer code (other failures keep today's SUCCESS default, AC9).

- [ ] **Step 1: Failing tests:** streaming save, drain-after-disconnect, background and sync each with an empty-answer final result -> `ChatHistoryData.status == ERROR` and response/generated text is `AGENT_MSG_EMPTY_ANSWER`; same inputs with ABORTED_BY_USER -> INTERRUPTED (streaming, drain); drain with another `success=False` code keeps current status; sync with non-empty provider failure unchanged.
- [ ] **Step 2:** Run; expect FAIL on drain/background/sync.
- [ ] **Step 3:** Implement the helper and use it in the four places; pass `status=` into the `ChatHistoryData(...)` built at `:1250-1257` and `:1302-1309` only when the code matches.
- [ ] **Step 4:** Run the new file and the existing handler tests (`test_assistant_handlers.py`, `test_assistant_handlers_streaming.py`, `test_hedged_handler.py`); expect PASS.
- [ ] **Step 5:** `make ruff`; commit.

Test-first: yes — drain path currently saves SUCCESS for an empty-answer final chunk.

### Task 4: Exclude failed empty turns from model history; retry replaces them

**Files:**
- Modify: `src/codemie/rest_api/models/conversation.py:888-938` (`to_chat_history`, `_build_plain_chat_history :217-224`), `src/codemie/service/conversation/history_projection_service.py:76-133` (`_group_turns :227-241`), `src/codemie/service/conversation_service.py:539-626` (`replace_latest_variant`)
- Test: `tests/codemie/service/conversation/test_history_projection_empty_answer.py`, extend `tests/codemie/service/test_conversation_service.py`

**Interfaces:**
- Consumes: `is_empty_answer_failure(status, message)`.
- Produces: history builders drop BOTH the user and assistant message of any `history_index` whose last assistant row is an empty-answer failure; `ConversationService._latest_pair_is_empty_answer_failure(conversation, history_index) -> bool` used for `replace_latest_variant`.

- [ ] **Step 1: Failing tests:** plain mode and projection mode skip the failed pair and its user message while keeping earlier turns; a stored ERROR turn with a timeout message is still replayed (AC9); a fresh request with the failed turn's `history_index` leaves exactly one user/assistant pair at that index; a fresh request at an index whose latest pair is a normal success still appends as today; file collection (`core/utils.py:531-597`) unaffected.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement filters at the grouping step in both builders (not in file collection); extend the `replace_latest_variant` expression per assumption (d).
- [ ] **Step 4:** Run new tests plus `test_history_projection_service.py`, `test_conversation_service.py`, `test_conversation_a2ui_history.py`; expect PASS.
- [ ] **Step 5:** `make ruff`; commit.

Test-first: yes — failed pair is currently replayed and a retry currently appends a second pair.

### Task 5: EPMCDME-17346 extractor handles a non-text block first

**Files:**
- Modify: `src/codemie/core/utils.py:79-115` (`extract_text_from_llm_output`)
- Test: `tests/codemie/core/test_core_utils.py`

**Interfaces:**
- Produces: same signature; for a list of dict blocks, returns the concatenation of `text` of blocks with `type == "text"` (blocks lacking `type` but having `text` count as text, for backward compatibility); thinking/reasoning/tool_use skipped; a single text block, str input, empty list (`''`) and non-dict lists behave exactly as today; `return_last=True` keeps selecting from the last element when it is a text block, else the last text block.

- [ ] **Step 1: Failing tests:** `[thinking, text]` -> text; `[text, text]` -> joined; `[tool_use]` only -> `''`; `[text]` and plain str unchanged; list of non-dicts still `str(list)`; `return_last` variants; plus one `LangGraphAgent.process_output`-level test in `test_langgraph_empty_answer.py` that a thinking-first answer is not empty (17346 AC1, AC5).
- [ ] **Step 2:** Run; expect FAIL on the thinking-first case.
- [ ] **Step 3:** Implement; run the workflow and supervisor tests listed in analysis section "Consumers" (`test_state_processor_node.py`, `test_transform_node.py`, `test_base_node_lifecycle.py`, `test_agent_node_context.py`) to confirm the ~14 call sites are unaffected. Leave `assistant_agent.py:624-627` inline logic alone unless its test shows the same defect (note in digest).
- [ ] **Step 4:** Run `tests/codemie/core/test_core_utils.py` and the files above; expect PASS.
- [ ] **Step 5:** `make ruff`; commit.

Test-first: yes — `[thinking, text]` input currently returns `''`.

### Task 6: Non-code note (17346 AC3/AC4)

- [ ] Final report only: list the cause found by code (answer text in a non-first block, evidence `core/utils.py:110-111`; tool-call-terminated and truncated shapes handled by Task 2; empty-history shape handled by Task 4) for the user to paste into Jira; state the CDK hypothesis as not examinable (separate repo). No files, no commits.

Test-first: no — documentation hand-off for Jira, no code change.

## Self-review

- negative-constraints: honored. Not failing truncated text (Task 2); no empty failure on stop (Task 2, 3); other failure kinds, workflow, A2A, AgentCore, tool confirmation unchanged (Global Constraints, Task 2 skips `_invoke_agent`, Task 3 limits sync/background mapping, Task 4 matches the constant only); no old-row migration, no automatic retries, no UI (out of scope, none planned).
