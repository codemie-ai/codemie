# Verification scenarios — EPMCDME-18266

12 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-18266_TC_001 | Assistant stream without selection stays NDJSON | P1 | e2e_api | AC3 |
| EPMCDME-18266_TC_002 | Assistant SSE via Accept text/event-stream | P1 | e2e_api | AC1, AC6, AC7, AC10 |
| EPMCDME-18266_TC_003 | Assistant SSE via stream_format sse | P1 | e2e_api | AC1, AC6, AC10 |
| EPMCDME-18266_TC_004 | Accept */* does not select SSE | P1 | e2e_api | AC3 |
| EPMCDME-18266_TC_005 | stream_format ndjson overrides Accept SSE | P1 | e2e_api | AC3 |
| EPMCDME-18266_TC_006 | stream false ignores stream_format and Accept | P1 | e2e_api | AC4 |
| EPMCDME-18266_TC_007 | Workflow start SSE via Accept and via stream_format | P1 | e2e_api | AC2, AC6, AC7, AC10 |
| EPMCDME-18266_TC_008 | Workflow resume SSE via stream_format query parameter | P1 | e2e_api | AC2 |
| EPMCDME-18266_TC_009 | Missing credentials refused before any event | P1 | e2e_api | AC11 |
| EPMCDME-18266_TC_010 | Assistant SSE by slug route | P1 | e2e_api | AC1, AC10 |
| EPMCDME-18266_TC_011 | Virtual assistant SSE | P1 | e2e_api | AC1, AC10 |
| EPMCDME-18266_TC_012 | Tool-output hiding with SSE | P1 | e2e_api | AC9 |

### EPMCDME-18266_TC_001 — Assistant stream without selection stays NDJSON

**Preconditions**

- app running with this branch
- authenticated user

1. POST assistant model with stream true, no Accept → application/x-ndjson, Vary: Accept

- Verification: assert status, headers and body of the streamed response
- Disposition: automate — runs against the live local API

### EPMCDME-18266_TC_002 — Assistant SSE via Accept text/event-stream

**Preconditions**

- app running with this branch
- authenticated user

1. POST with Accept text/event-stream, stream true → text/event-stream with the three headers, typed events and chat.completion.chunk text, ends with data: [DONE]

- Verification: assert status, headers and body of the streamed response
- Disposition: automate — runs against the live local API

### EPMCDME-18266_TC_003 — Assistant SSE via stream_format sse

**Preconditions**

- app running with this branch
- authenticated user

1. POST with body stream_format sse and no Accept → text/event-stream, valid chunks, ends with [DONE]

- Verification: assert status, headers and body of the streamed response
- Disposition: automate — runs against the live local API

### EPMCDME-18266_TC_004 — Accept */* does not select SSE

**Preconditions**

- app running with this branch
- authenticated user

1. POST with Accept */*, stream true → application/x-ndjson

- Verification: assert status, headers and body of the streamed response
- Disposition: automate — runs against the live local API

### EPMCDME-18266_TC_005 — stream_format ndjson overrides Accept SSE

**Preconditions**

- app running with this branch
- authenticated user

1. POST with Accept text/event-stream and stream_format ndjson → application/x-ndjson

- Verification: assert status, headers and body of the streamed response
- Disposition: automate — runs against the live local API

### EPMCDME-18266_TC_006 — stream false ignores stream_format and Accept

**Preconditions**

- app running with this branch
- authenticated user

1. POST with stream false, stream_format sse, Accept text/event-stream → application/json single response

- Verification: assert status, headers and body of the streamed response
- Disposition: automate — runs against the live local API

### EPMCDME-18266_TC_007 — Workflow start SSE via Accept and via stream_format

**Preconditions**

- app running with this branch
- authenticated user

1. POST workflow execution with each selector → text/event-stream, workflow_step_* and result events, ends with [DONE], headers present

- Verification: assert status, headers and body of the streamed response
- Disposition: automate — runs against the live local API

### EPMCDME-18266_TC_008 — Workflow resume SSE via stream_format query parameter

**Preconditions**

- app running with this branch
- authenticated user

1. PUT resume with stream_format=sse; then stream_format=bogus → SSE stream; bogus gives 422

- Verification: assert status, headers and body of the streamed response
- Disposition: automate — runs against the live local API

### EPMCDME-18266_TC_009 — Missing credentials refused before any event

**Preconditions**

- app running with this branch
- authenticated user

1. POST SSE request without credentials → 401 JSON, no event stream

- Verification: assert status, headers and body of the streamed response
- Disposition: automate — runs against the live local API

### EPMCDME-18266_TC_010 — Assistant SSE by slug route

**Preconditions**

- app running with this branch
- authenticated user

1. POST slug model route with Accept text/event-stream → text/event-stream, typed events, ends with [DONE]

- Verification: assert status, headers and body of the streamed response
- Disposition: automate — runs against the live local API

### EPMCDME-18266_TC_011 — Virtual assistant SSE

**Preconditions**

- app running with this branch
- authenticated user

1. POST virtual model route with Accept text/event-stream and inline system prompt → text/event-stream, typed events, ends with [DONE]

- Verification: assert status, headers and body of the streamed response
- Disposition: automate — runs against the live local API

### EPMCDME-18266_TC_012 — Tool-output hiding with SSE

**Preconditions**

- app running with this branch
- authenticated user

1. Run an assistant that has tools with hiding on, SSE → hidden content absent from SSE

- Verification: assert status, headers and body of the streamed response
- Disposition: unverifiable — the only assistant available has no tools, so there is no tool output to hide

