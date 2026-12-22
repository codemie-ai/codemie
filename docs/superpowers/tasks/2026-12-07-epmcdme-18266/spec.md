# EPMCDME-18266 — OpenAI-style SSE adapter for assistant and workflow streams

## Goal

An integration developer can get an assistant or workflow stream as Server-Sent Events: OpenAI chat-completion chunks for text, typed events for everything else, ending with `data: [DONE]`. Without an explicit opt-in the NDJSON stream is returned exactly as today.

## Approach

One new conversion stage, applied at the router after the response is built and after tool-output hiding. It wraps `StreamingResponse.body_iterator`, parses each NDJSON line (a `StreamedGenerationResult` JSON, `chains/base.py:126`) and re-emits it as SSE. Producers, `ThreadedGenerator`, history saving and `strip_response` (`service/assistant/tool_output_visibility.py:198`) are not touched. Because routers wrap the handler's response, the hedged path (`hedged_handler.py:561`) gets the same output with no hedged-specific code (story AC5, D6).

Two shared helpers hold all new logic, so no route decides on its own:
- `negotiate(...)` decides SSE vs NDJSON in one place: `*/*` does not count, `stream_format` wins over `Accept`.
- `finalize_stream_response(...)` applies, in order, tool-output hiding, then conversion, then the headers. Each caller computes the hide flag and passes it in.

`NDJSON_MEDIA_TYPE`, defined twice today (`handlers/tool_call_resume.py:61`, `routers/utils.py:43`), is merged into one constant.

Wiring points: `routers/assistant/_ask.py:339-340` (replaces the direct `strip_response` call), `routers/assistant/execution.py:277` (resume), the virtual-assistant route, and `_handle_streaming_execution` (`routers/utils.py:274`) for workflow start and resume. The conversation stream router and A2A stay NDJSON.

## Selecting SSE

SSE is used only when `stream` is true AND one of:
- `stream_format` = `"sse"`; or
- `Accept` explicitly lists `text/event-stream` with q>0 (a `*/*` wildcard does not count).

`stream_format` is optional (`"sse"` | `"ndjson"`) and wins over the header; `"ndjson"` forces NDJSON. Neither set: NDJSON, `application/x-ndjson`, unchanged. With `stream` false the field and header are ignored (story AC4, D4).

Where `stream_format` lives: a body field on the assistant requests (`AssistantChatRequest` `assistant.py:1824`, the virtual and tool-call-resume requests) and on `CreateWorkflowExecutionRequest` (`workflow_execution.py:374`). Workflow resume (`PUT /workflows/{id}/executions/{eid}/resume`) takes `stream` as a Query parameter and its optional body (`ResumeWorkflowExecutionRequest`: `user_input`, `file_names`) has no `stream`, so there `stream_format` is a Query parameter too.

`Vary: Accept` is added to streaming responses of in-scope endpoints. On NDJSON responses it is the only header change; the body is identical.

Assumption (unverified): OpenAI SDKs probably send `Accept: application/json`, so they need `stream_format`. `EventSource` is GET-only and does not apply. The server reads no `Accept` today and the web UI sends none, so the UI is unaffected.

## Wire format

SSE response headers: `Content-Type: text/event-stream`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`, `Vary: Accept`.

Framing: the converter splits input by newline across chunks (it buffers, accepts bytes and str, and flushes the tail at the end). The assistant timeout chunk (`_build_timeout_result`) is bare JSON with no trailing newline, so the tail flush is what converts it.

Per input line, events are emitted in this fixed order:
1. `thought` — the `thought` field (tool activity is a thought).
2. `a2ui` — the `a2ui` payload.
3. `tool_call_pending` — the confirmation payload.
4. `workflow_step_started` / `workflow_step_finished` / `workflow_step_interrupted` — from `workflow_state` (`chains/base.py:113`), with `workflow_execution_id`.
5. Text delta — an unnamed `data:` line holding an OpenAI `chat.completion.chunk` (`id`, `object`, `created`, `model`, `choices[0].delta.content`, `finish_reason` null). The first text chunk of a run also carries `delta.role = "assistant"`.
6. `error` — when `agent_error`, `tool_errors`, `error_details` or `execution_error` is set, or on the assistant timeout chunk. Payload: those fields.
7. `result` — on `last=true`: the final fields (`generated`, `success`, error fields, `time_elapsed`, `money_spent`, `workflow_execution_id`).

After the last input line the stream ends with `data: [DONE]`. This also holds after an error and for a confirmation-pending turn (which has no `last` chunk, `langgraph_agent.py:1013`): the stream ends with `[DONE]` after `tool_call_pending`. Nothing is emitted for data the platform does not produce (token usage, handoffs, guardrails, MCP events, workflow step output) and `finish_reason` is not populated (story NG5).

Failure handling:
- A line that still cannot be parsed after framing emits an `error` event, the count of such lines is logged, and later lines keep converting. This event does not abort the stream, which still ends with `[DONE]`.
- If the source iterator raises, the converter emits an `error` event then `data: [DONE]`, closes the source and logs. The payload follows the existing error detail level (`error_detail_level`) and never carries a raw traceback. NDJSON drops the connection in this case; SSE ends cleanly.
- A workflow failure keeps today's shape: a System thought and a `result` whose text is the error message, with no `error` event, because no structured error field is set at the source. Clients cannot tell failure from success without reading the text; the contract document says so. Marking failures at the source is a follow-up outside this slice.
- When the output generator closes (client disconnect), the converter closes the inner iterator; the existing disconnect handling still hands off to the drainer so the run finishes and history is saved.

Event names and payload fields are the contract later slices extend; they add ids and do not rename or reshape (D5). The OpenAI chunk and done marker follow the public chat-completions streaming reference, which cannot be checked in this repo.

## Preserved behavior

- Tool-output hiding: conversion runs after `strip_response`, so hidden content is absent from SSE (story AC, D3). Workflow streams are not hidden today and stay so.
- Authentication and access checks run before the handler, unchanged; refusals are normal HTTP errors before any event. MCP auth exceptions keep today's handling (`_ask.py:342-360`).
- Persistence, abort and disconnect handling are independent of the delivery format and unchanged.

## Contract document

Add the first part of the streaming contract doc under `docs/`: how to select SSE, NDJSON default, chunk format and `[DONE]`, event catalogue with payloads, what is not emitted, how hiding applies, the workflow-failure caveat, accepted credentials.

## Acceptance criteria

1. Assistant run (by id, by slug, virtual, tool-call resume) with `stream: true` and `stream_format: "sse"` or explicit `Accept: text/event-stream` returns `text/event-stream`. (story AC1)
2. Workflow start and resume with the same selection (`stream_format` in the body on start, as a Query parameter on resume) return SSE of the same shape. (story AC2)
3. Without selection, `Accept: */*`, or `stream_format: "ndjson"`, the NDJSON stream is identical in content type and body; `Vary: Accept` is the only added header. (story AC3)
4. With `stream` false, the field and header change nothing. (story AC4)
5. A hedged run returns the same SSE representation. (story AC5)
6. Text deltas are OpenAI `chat.completion.chunk` objects; the stream ends with `data: [DONE]` after the final result, including after errors and pending confirmations. (story AC6)
7. Thoughts, tool confirmation, interactive surface, errors, workflow step events and the final result are typed events with the names above, in production order. (story AC7)
8. No event or field is invented for data the platform does not produce. (story AC8)
9. With tool-output hiding on, hidden content is absent from SSE; each in-scope route has a test with hiding on and SSE. (story AC9)
10. SSE responses carry `Cache-Control: no-cache`, `X-Accel-Buffering: no`, `Vary: Accept`. (story AC10)
11. Missing or invalid credentials, forbidden and unknown assistants or workflows are refused before any event, as for NDJSON. (story AC11)
12. The contract document covers the listed topics. (story AC12)
13. Lines split across chunks and the unterminated timeout chunk convert correctly; an unparseable line yields an `error` event and the stream continues and ends with `[DONE]`.
14. A source iterator that raises yields an `error` event then `[DONE]`, with no raw traceback.

## Non-goals

- Event ids, retained history, `Last-Event-ID` replay, reconnect events (story NG1).
- Re-attach registration for workflow or hedged runs (story NG2).
- The Python reference client (story NG3).
- Durable or cross-instance replay (story NG4).
- OpenAI request-schema, tools, token-usage and finish-reason compatibility (story NG5).
- Any change to the NDJSON stream, the web UI or abort mechanisms (story NG6).
- New instrumentation, including workflow step output on the wire (story NG7).
- Agreeing the event catalogue with the customer (story NG8).
- Credential expiry during a stream (story NG9).
- SSE for the conversation stream router and the A2A router.
- Marking workflow failures at the source (follow-up).

## Decisions

- Content negotiation (explicit Accept, or `stream_format`) over a body-only or query-only parameter — how SSE is selected — user
- `stream_format` overrides the header, and `"ndjson"` forces NDJSON — user
- A wildcard `Accept: */*` does not select SSE — user
- Scope: assistant by id, slug, virtual, tool-call resume, hedged, workflow start and resume; conversation router and A2A stay NDJSON — user
- Event names `thought`, `a2ui`, `tool_call_pending`, `workflow_step_started|finished|interrupted`, `error`, `result` — user
- An error ends with an `error` event then `[DONE]` over silently closing the stream — user
- A confirmation-pending turn ends with `[DONE]` after `tool_call_pending` — user
- The converter frames input by newline across chunks; the first unparseable line emits an `error` event, the count is logged, later lines keep converting and the stream still ends with `[DONE]`, over skipping bad lines silently — user
- A raising source iterator ends with an `error` event then `[DONE]` at the existing error detail level, over dropping the connection as NDJSON does — user
- A workflow failure keeps today's shape (System thought plus `result`, no `error` event) over adding a source marker in this slice — user
- Shared `negotiate` and `finalize_stream_response` helpers (hiding, then conversion, then headers; hide flag passed by each caller) and one merged `NDJSON_MEDIA_TYPE`, over per-route logic — user
- `stream_format` is a Query parameter on workflow resume and a body field on every other in-scope endpoint — user
- The converter closes the inner iterator when its output closes, and disconnect still hands off to the drainer — user
- One converter wrapping the response body at the router, after hiding, over per-producer SSE emitters — keeps hiding on NDJSON and covers hedged for free (D3, D6)
- `Vary: Accept` is added to streaming responses of in-scope endpoints, including NDJSON ones, over only SSE ones — the same URL varies by header
- First text chunk carries `delta.role` over omitting the role — matches the OpenAI chunk format
- `finish_reason` stays null over mapping `last` to `stop` — finish-reason compatibility is out of scope
- Typed events in a line are emitted in a fixed order, text before error and result — deterministic output

## Risks

- OpenAI chunk format unverifiable in repo; follow the public reference.
- `strip_stream` and workflow serving have no tests; the plan must add them before relying on them.
- OpenAI SDK `Accept` behavior is unverified.
- Workflow failures are indistinguishable from success without reading the text, until the follow-up.
