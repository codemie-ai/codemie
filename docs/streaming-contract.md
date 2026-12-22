# Streaming contract: Server-Sent Events (SSE)

Assistant and workflow runs can stream as OpenAI-style Server-Sent Events. NDJSON stays the default.

## Where it applies

- Assistant run by id and by slug (`POST /assistants/{id}/model`, `POST /assistants/slug/{slug}/model`)
- Virtual assistant run
- Tool-call resume (`.../tool-call/resume`)
- Hedged assistant runs (they use the same routes)
- Workflow start (`POST /workflows/{id}/executions`) and resume (`PUT /workflows/{id}/executions/{eid}/resume`)

The conversation stream router and A2A stay NDJSON.

## Selecting SSE

SSE is used only when `stream` is `true` and one of these holds:

1. `stream_format` is `"sse"`.
2. The `Accept` header explicitly lists `text/event-stream` with q greater than 0.

Rules:

- `stream_format` wins over `Accept`. `"ndjson"` forces NDJSON even if `Accept` asks for SSE.
- `Accept: */*` does not select SSE.
- With `stream: false`, both `stream_format` and `Accept` are ignored.
- `stream_format` is a body field on every endpoint above, except workflow resume, where it is a Query parameter
  (`?stream=true&stream_format=sse`), because `stream` is a Query parameter there too.
- The conversation routes (`/messages`, `/decisions`) and the IDE `/v1/ide/inference/{assistant_id}` route always
  answer NDJSON: they force `stream_format: "ndjson"`, so neither the field nor `Accept` selects SSE there.
- OpenAI SDKs probably send `Accept: application/json`, so they should set `stream_format` (unverified).

## NDJSON default

Without selection the response is the same NDJSON stream as before (`application/x-ndjson`). The only change is the
`Vary: Accept` header, which is added to streaming responses of these endpoints. The body is identical.

## SSE response

Headers: `Content-Type: text/event-stream; charset=utf-8`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`, `Vary: Accept`.

Each event is `event: <name>` plus `data: <json>`, followed by a blank line. Text deltas have no `event:` line.
The stream always ends with:

```
data: [DONE]
```

This also holds after an error and for a turn that pauses for a tool-call confirmation (no `result` is sent).

## Events

Within one source object, events are emitted in this order:

| Order | Event | Payload |
|---|---|---|
| 1 | `thought` | the `thought` object (tool activity is a thought) |
| 2 | `a2ui` | the interactive-surface payload |
| 3 | `tool_call_pending` | the tool-call confirmation payload; for an interrupted (waiting) `thought`, built from that thought only: `thought_id`, `tool_name` (its `author_name`), `tool_args` (its `input_text` when it is a JSON object), `interrupted`; sent right after that `thought` event |
| 4 | `workflow_step_started`, `workflow_step_finished`, `workflow_step_interrupted` | the workflow state fields plus `workflow_execution_id` |
| 5 | (unnamed) | an OpenAI `chat.completion.chunk` with `choices[0].delta.content`, `finish_reason: null` |
| 6 | `error` | the set fields among `agent_error`, `tool_errors`, `error_details`, `execution_error` |
| 7 | `result` | on a last chunk that carries a final field (`generated`, `success` or an error field); a thought-only last chunk (a pause for confirmation, an unavailable step) sends none: `generated`, `success`, the error fields, `time_elapsed`, `money_spent`, `workflow_execution_id` (unset fields are omitted) |

The first text chunk of a run also carries `delta.role = "assistant"`.

How the answer reaches `delta.content`: a chain that streams sends its text in `generated_chunk`, and each one becomes
a chunk. A LangGraph assistant does not stream tokens yet: its final frame is `generated=<answer>, generated_chunk=""`.
When a run ends (`last`) with a non-empty `generated` and no text chunk was sent, the answer is sent as one
`chat.completion.chunk` before the `result` event. When text chunks were already sent, `generated` is not repeated
(it is still in `result`). Real token streaming for LangGraph is a follow-up.

## Not emitted

Nothing is invented for data the platform does not produce: no token usage, no handoffs, no guardrail or MCP
events, no workflow step output, no `finish_reason`, no event ids and no replay. Internal fields `context`, `debug`
and `routing` are not sent.

## Tool-output hiding

When an assistant hides tool outputs, hiding runs first and conversion second. Hidden tool details are absent from
the SSE stream exactly as from NDJSON. Workflow streams are not hidden today.

## Credentials and refusals

Credentials are the same as for NDJSON. Missing or invalid credentials, forbidden access and unknown assistants or
workflows are refused with a normal HTTP error before any event is sent.

## Failure handling

- Input is framed by JSON object (newlines between objects are optional; a partial object waits for more bytes). Input that cannot be parsed is reported as an `error` event (`error_code: invalid_stream_line`). Later
  objects keep converting and the stream still ends with `[DONE]`.
- If the source fails mid-stream, an `error` event (`error_code: stream_error`) is sent, then `[DONE]`. The message
  is generic unless the error detail level is full, and never contains a traceback. Only the id and slug chat routes
  and the virtual route pass `error_detail_level`; the resume route and both workflow routes do not, so there the
  message is always `Stream failed`. NDJSON drops the connection in this case.
- Client disconnect: the run is not cancelled by the conversion. The existing disconnect handling still finishes
  the run and saves history.

### Workflow failure caveat

A failed workflow keeps today's shape: a System `thought` and a `result` whose text is the error message. No
`error` event is sent, because no structured error field is set at the source. A client cannot tell a failed
workflow from a successful one without reading the text. Marking failures at the source is a follow-up.
