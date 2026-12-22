# EPMCDME-18266 SSE adapter Implementation Plan

**Goal:** opt-in OpenAI-style SSE for assistant and workflow streams; NDJSON stays default.
**Spec:** `spec.md`. **Analysis:** `technical-analysis.md`.
Commit per task using the repository's existing convention. Keep cyclomatic complexity <= 15 per function.

New module: `src/codemie/rest_api/sse_adapter.py` (negotiation, converter, finalize helper). Producers, `ThreadedGenerator`, history saving, `strip_response` are not touched.

## Plan decisions (spec and architecture review, user-confirmed)
- AR-3: shared `negotiate(stream, stream_format, accept) -> bool` and `finalize_stream_response(response, negotiated: bool, hide: bool)`. Order: hiding (`strip_response`), then conversion, then headers. Each caller computes `hide` itself and passes it in; no route decides on its own. One merged `NDJSON_MEDIA_TYPE` (`tool_call_resume.py:61`, `routers/utils.py:43`).
- AR-1: an unparseable line (after newline framing) yields an `error` event, the count is logged, later lines keep converting, stream ends with `[DONE]`.
- AR-2: case A, a raising source yields `error` then `[DONE]`, source closed, payload at the existing `error_detail_level`, no raw traceback. Case B, workflow failure keeps today's shape (System thought + `result`, no `error` event); the contract doc states the caveat. Marking failures at the source is out of scope.
- AR-4: converter closes the inner iterator in `finally` (as `strip_stream`, `tool_output_visibility.py:153`); disconnect still hands off to the existing drainer.
- `stream_format` placement: Query param on workflow resume (`workflow_executions.py:432`, beside `stream`); body field on all others: `VirtualAssistantChatRequest` (`assistant.py:1720`, `stream` at :1824; id/slug requests reuse it), `ToolCallResumeRequest` (`assistant.py:1870`, `stream: bool = True` at :1876), `CreateWorkflowExecutionRequest` (`workflow_execution.py:374`).
- `Vary: Accept` is the only header change on NDJSON responses; body byte-identical.
- Plan notes: converter is a per-request state object (`SseConverter.feed(chunk) -> list[str]`) so later slices add ids; a test pins the handled `StreamedGenerationResult` fields.

### Task 1 - Chunk framing probe and characterization tests
**Files:** tests `tests/codemie/service/assistant/test_tool_output_visibility_stream.py`, `tests/codemie/rest_api/routers/test_workflow_stream_serving.py`
- [ ] Inspect body chunk repr for one standard assistant (`_serve_data`, `assistant_handlers.py:952`), one hedged (`hedged_handler.py:381`) and one workflow (`routers/utils.py:312`) run; record whether chunks end in `\n`, hold several lines, or are bare (timeout chunk). Put findings in a comment atop `sse_adapter.py` in Task 3.
- [ ] Add tests pinning today's behavior: `strip_stream` on split/multi-line/bytes chunks and on an unparseable line; `_serve_workflow_stream` always emitting a final `last=True` chunk with `workflow_execution_id`.

Test-first: no - characterization of existing behavior, tests pass on current code.

### Task 2 - Negotiation, request fields, media-type merge
**Files:** `sse_adapter.py` (new: `negotiate`), `rest_api/models/assistant.py` (:1824, :1876), `core/workflow_models/workflow_execution.py:374`, `routers/workflow_executions.py:432`, `handlers/tool_call_resume.py:61`, `routers/utils.py:43`
- [ ] Add optional `stream_format: Literal["sse","ndjson"] | None = None` next to `stream` on `VirtualAssistantChatRequest`, `ToolCallResumeRequest` and `CreateWorkflowExecutionRequest`. On workflow resume add `stream_format: Literal["sse","ndjson"] | None = Query(None)` beside `stream` (:432).
- [ ] `negotiate`: false when `stream` false; `stream_format` wins; else true only if `Accept` lists `text/event-stream` with q>0 (`*/*` does not count).
- [ ] Keep one `NDJSON_MEDIA_TYPE` definition; the other site imports it.

Test-first: yes - table test: `stream` false ignores both; `"ndjson"` beats header; `"sse"` beats `application/json`; `*/*` and `text/event-stream;q=0` give NDJSON; each request model (incl. `ToolCallResumeRequest` with default `stream=True`) parses the field.

### Task 3 - SseConverter
**Files:** `sse_adapter.py`, test `tests/codemie/rest_api/test_sse_adapter.py`
- [ ] `SseConverter` state object: buffers by `\n` across chunks (str and bytes), flushes the tail at end, tracks first text chunk for `delta.role`.
- [ ] Per line emits in spec order: `thought`, `a2ui`, `tool_call_pending`, `workflow_step_started|finished|interrupted` (with `workflow_execution_id`), text delta as unnamed `chat.completion.chunk` (`finish_reason` null), `error` (error fields or assistant timeout chunk), `result` on `last`. Ends with `data: [DONE]`, also after pending confirmation (no `last`).
- [ ] `convert(body_iterator)` generator: unparseable line -> `error` event, count logged, continue; source exception -> `error` (at `error_detail_level`, no traceback) then `[DONE]`; `finally` closes the inner iterator.

Test-first: yes - failing tests: bare timeout chunk without newline yields its `error` before `[DONE]`; two lines in one chunk; one line split across chunks; bytes input; invalid line yields `error`, later lines convert, stream ends `[DONE]`, count logged; source raising yields `error` then `[DONE]` with no traceback text and source closed; closing the output generator calls `close` on the source; handled-`StreamedGenerationResult`-fields test so a new field fails it; event order within a line and across lines.

### Task 4 - finalize helper and assistant routes
**Files:** `sse_adapter.py` (`finalize_stream_response`), `routers/assistant/_ask.py:236` (virtual, `apply_to_response`) and `:339-340`, `routers/assistant/execution.py:277` (tool-call resume)
- [ ] `finalize_stream_response`: non-`StreamingResponse` returned as is; `strip_response` when `hide`; then convert when negotiated (`text/event-stream`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`, `Vary: Accept`); NDJSON responses only gain `Vary: Accept`.
- [ ] Replace inline hide logic at the three sites (id/slug via `_ask_assistant`, virtual, resume) with the helper; each computes `hide` from its existing decision (`_effective_hide_tool_outputs`, `is_any_hidden`) and passes `raw_request.headers.get("accept")`. Hedged is covered because routers wrap its response.
- [ ] Disconnect: on output generator close the converter closes the inner iterator, so the existing `GeneratorExit` path in `_serve_data` still hands off to the drainer.

Test-first: yes - per-route tests (id, slug, virtual, resume, hedged-shaped response) with hiding ON and SSE: output has no hidden tool details (fails if conversion ran before hiding); NDJSON body byte-identical with `Vary: Accept` as the only added header; `*/*` stays NDJSON; auth failure returns HTTP error before any event; closing an SSE response mid-run still triggers the drainer handoff.

### Task 5 - Workflow start and resume
**Files:** `routers/utils.py:274` (`_handle_streaming_execution`), `routers/workflow_executions.py:357,495`
- [ ] `_handle_streaming_execution` takes the negotiated flag and returns its response through `finalize_stream_response` with `hide=False` (workflows are not hidden today). Start passes `request.stream_format`; resume passes the Query `stream_format`; both pass `Accept`.
- [ ] `on_disconnect` handler stays registered and still closes the generator.

Test-first: yes - workflow start (body field) and resume (Query param) with SSE return `text/event-stream`, `workflow_step_*` events, `result` then `[DONE]`; NDJSON unchanged apart from `Vary`; workflow failure yields thought + `result` with no `error` event; disconnect during SSE closes the generator queue.

### Task 6 - Contract document
**Files:** `docs/streaming-contract.md` (new)
- [ ] Cover: selecting SSE (`stream_format` body/Query, explicit `Accept`, `*/*` excluded), NDJSON default (only change `Vary: Accept`), chunk format and `[DONE]`, event catalogue with payloads and order, what is not emitted, hiding behavior, accepted credentials, invalid-line `error` event, source-exception `error`, and the workflow-failure caveat (failure indistinguishable from success without reading text).

Test-first: no - documentation only.

## Acceptance coverage
AC1 T4, AC2 T5, AC3/4 T2+T4, AC5 T4, AC6-8 T3, AC9 T4, AC10 T4, AC11 T4, AC12 T6, AC13-14 T3.

## Negative-constraint pass
- NDJSON unchanged / default: T2 (`*/*`, `stream` false), T4 byte-identical test; only `Vary` added.
- `*/*` does not select SSE: T2.
- No invented events/fields, no `finish_reason`, usage: T3 handled-fields test.
- No change to producers, history, abort, web UI, conversation router, A2A: no task touches them.
- No event ids / replay: T3 keeps a state object only.
- Hiding not bypassed: T4 order test per route.
- Workflows stay unhidden; no workflow `error` event: T5.
- Workflow failure not marked at source: T5 test, T6 caveat.
