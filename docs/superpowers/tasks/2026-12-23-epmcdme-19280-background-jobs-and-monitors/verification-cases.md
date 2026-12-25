# Verification scenarios — EPMCDME-19280

14 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-19280_TC_001 | Silent background command, subagent, or monitor keeps work session awake past idle and 4x backstop | P1 | e2e_api | AC1 |
| EPMCDME-19280_TC_002 | Concurrent background tasks and pending deliveries hold sleep until all finish, then normal idle resumes | P1 | e2e_api | AC2 |
| EPMCDME-19280_TC_003 | SQL idle candidate query excludes background_hold sessions before the row limit including overflow counters | P1 | e2e_db | AC1, AC2 |
| EPMCDME-19280_TC_004 | Direct and nested background tasks stay in_progress at originating call after reply end and across pagination | P1 | e2e_api | AC3 |
| EPMCDME-19280_TC_005 | Invalid tool_call_id falls back to agent:bg:<task_id> with redacted text and gateway-only aborted flag | P2 | e2e_api |  |
| EPMCDME-19280_TC_006 | Task end or failure updates originating step in place with exact outcome without implying success | P1 | e2e_api | AC4 |
| EPMCDME-19280_TC_007 | Task results and continuing monitor events deliver Assistant-only follow-up entries with chat closed | P1 | e2e_api | AC5 |
| EPMCDME-19280_TC_008 | Reconnect and replay never duplicate tasks, follow-up replies, or agent actions | P1 | e2e_api | AC6 |
| EPMCDME-19280_TC_009 | Project quota exhaustion force-stops background work without grace and reports project limit_scope | P1 | e2e_api | AC7 |
| EPMCDME-19280_TC_010 | Member quota exhaustion preserves foreground grace, spares other members, and clears limit_scope on recovery | P1 | e2e_api | AC7 |
| EPMCDME-19280_TC_011 | Explicit stop, Clear, and interrupt send stop_background true, close live steps, and block late events | P1 | e2e_api | AC8 |
| EPMCDME-19280_TC_012 | Conversation edit, delete, and clear handle standalone Assistant-only follow-up entries cleanly | P2 | e2e_api |  |
| EPMCDME-19280_TC_013 | Alembic migration e19280a1b2c3 adds background columns, unique index, and extended partial indexes | P2 | e2e_db |  |
| EPMCDME-19280_TC_014 | Read-only conversation detail exposes background fields while process.* stays retired from chat projection | P2 | e2e_api |  |

### EPMCDME-19280_TC_001 — Silent background command, subagent, or monitor keeps work session awake past idle and 4x backstop

**Preconditions**

- authenticated member test account with an active CodeMinions work session
- chat view is closed after agent turn ends

1. start a silent background command, subagent, or monitor emitting background.task.started and let agent.turn_end complete → session stays in work state with active_background_tasks >= 1 and background_hold true
2. advance past the normal idle timeout and 4x IDLE_BACKSTOP_FACTOR without emitting further task output → session is not suspended or reclaimed by the idle sweeper while the task remains open

- Verification: check session state, idle sweep eligibility, and conversation detail.active_background_tasks (spec AC1, D1)
- Disposition: automate — critical path for idle wakefulness

### EPMCDME-19280_TC_002 — Concurrent background tasks and pending deliveries hold sleep until all finish, then normal idle resumes

**Preconditions**

- authenticated member test account with an active CodeMinions work session

1. start two concurrent background tasks and end only the first while leaving a pending delivery in agent.state.pending_delivery_ids → session remains awake and is_quiet stays false while the second task or pending delivery is open
2. emit background.task.ended for the second task and finish the pending delivery via background.turn.ended → active_background_tasks becomes 0, background_hold clears, and normal idle suspension resumes

- Verification: observe session state transitions and idle eligibility across overlapping task and delivery completion (spec AC2, D5)
- Disposition: automate — critical path for concurrent task and delivery wakefulness

### EPMCDME-19280_TC_003 — SQL idle candidate query excludes background_hold sessions before the row limit including overflow counters

**Preconditions**

- local PostgreSQL database migrated to revision e19280a1b2c3
- work session has codeminions_channel_positions.background_hold set true via active tasks or overflow counters

1. seed idle-eligible sessions alongside background_hold sessions exceeding the idle query batch cap and trigger idle candidate selection → background_hold sessions are excluded in SQL before LIMIT without crowding out eligible idle sessions
2. read back codeminions_channel_positions.background_hold for a session with active_background_tasks_overflow > 0 and an agent.state at higher ordinal → background_hold stays true and stale-task reconciliation is skipped while overflow > 0

- Verification: act via event ingest and verify codeminions_channel_positions rows with read-only SELECT (spec Idle wakefulness)
- Disposition: automate — verifies SQL-level idle exclusion and overflow safety

### EPMCDME-19280_TC_004 — Direct and nested background tasks stay in_progress at originating call after reply end and across pagination

**Preconditions**

- authenticated member test account with a CodeMinions conversation containing parent and nested tool calls

1. emit background.task.started referencing a valid tool_call_id and nested parent_tool_call_id/ancestor_tool_call_ids, then emit frame.last and a non-background tool_call_update → task thought stays nested at agent:<tool_call_id> with in_progress true and background_task.state running; collapsed ancestors retain active work
2. fetch paginated conversation history via GET /v1/conversations/{id} → open task remains visible at its originating entry and closes only if a matching post-window background.task.ended or terminal session close exists

- Verification: assert live frame fold state and paginated GET /v1/conversations/{id} response (spec AC3, D2)
- Disposition: automate — critical path for activity nesting and persistence

### EPMCDME-19280_TC_005 — Invalid tool_call_id falls back to agent:bg:<task_id> with redacted text and gateway-only aborted flag

**Preconditions**

- authenticated member test account with an active CodeMinions work session

1. ingest background.task.started with a tool_call_id containing a colon or referencing no prior tool call, secret-shaped text in label/summary/error, and host-supplied aborted true → projected thought uses id agent:bg:<task_id>, secret-shaped values are redacted, and aborted is neutralised unless set by the gateway

- Verification: inspect projected thought id, redacted fields, and metadata allow-list (spec Projection, nesting & outcomes; chat_projection.py)
- Disposition: automate — edge case for projection sanitisation and fallback placement

### EPMCDME-19280_TC_006 — Task end or failure updates originating step in place with exact outcome without implying success

**Preconditions**

- authenticated member test account with active background tasks in a CodeMinions conversation

1. emit background.task.ended for each outcome: completed, failed, stopped, and unknown → completed sets in_progress false and error false; failed sets error true; stopped sets in_progress false and error false (aborted true only on gateway close); unknown renders neutral ended state without implying success

- Verification: assert projected metadata.background_task.state, in_progress, error, and aborted flags for all four outcomes (spec AC4)
- Disposition: automate — critical path for honest outcome reporting

### EPMCDME-19280_TC_007 — Task results and continuing monitor events deliver Assistant-only follow-up entries with chat closed

**Preconditions**

- authenticated member test account with a CodeMinions conversation and closed chat

1. emit background.task.event for a continuing monitor followed by background.turn.started (with deliveries[]) and background.turn.ended → GET /v1/conversations/{id} contains a standalone Assistant-only entry (role assistant, distinct historyIndex, entryKey kind codeminion, no synthetic user entry) and structured metadata.background_delivery
2. check minion_state and continuing monitor status → minion_state reports running during the follow-up turn and idle between turns while the continuing monitor stays running

- Verification: verify GET /v1/conversations/{id} entries, entryKey format, and minion state transitions (spec AC5, D3)
- Disposition: automate — critical path for autonomous follow-up delivery

### EPMCDME-19280_TC_008 — Reconnect and replay never duplicate tasks, follow-up replies, or agent actions

**Preconditions**

- authenticated member test account with an existing background task and delivered background.turn.started

1. replay the same background.turn.started delivery_id on a new seq and generation, plus duplicate (generation, task_id) task start/end and duplicate (generation, task_id, event_id) monitor events → store_events writes hidden background.event.ignored markers at contiguous seqs so acked_seq advances, no duplicate Assistant entry is created, and no second agent action runs

- Verification: verify contiguous acked_seq, single history entry per delivery_id, and absence of duplicate task thoughts (spec AC6)
- Disposition: automate — critical path for idempotent delivery and replay safety

### EPMCDME-19280_TC_009 — Project quota exhaustion force-stops background work without grace and reports project limit_scope

**Preconditions**

- authenticated member test account in a project with active background tasks or a background follow-up turn and no foreground client_outbox turn

1. exhaust the project quota and run quota enforcement → policy selects immediate STOP_INTERRUPT with stop_background true (no grace), bypassing _abort_busy_limit_stop
2. inspect session.status and conversation detail after stop completes → stop_reason is limit, limit_scope is project, and stopped copy identifies the project limit while late background events are blocked

- Verification: check emitted interrupt payload, session.status payload, conversation detail, and stopped note copy (spec AC7, D4)
- Disposition: automate — critical path for project quota force-stop

### EPMCDME-19280_TC_010 — Member quota exhaustion preserves foreground grace, spares other members, and clears limit_scope on recovery

**Preconditions**

- two authenticated member test accounts in the same project: one with a foreground turn and one with a background-only session

1. exhaust quota for the first member while leaving the second member under quota → first member foreground turn receives grace (has_foreground_turn true) while background-only work for that member stops with limit_scope member; second member session keeps running unaffected
2. clear the limit intent or continue the stopped session after quota recovery → codeminions_sessions.limit_scope is cleared back to null

- Verification: verify policy outcomes, member isolation, session.status limit_scope, and cleared limit_scope after recovery (spec AC7, EPMCDME-19131 AC6)
- Disposition: automate — critical path for member cap isolation and foreground grace preservation

### EPMCDME-19280_TC_011 — Explicit stop, Clear, and interrupt send stop_background true, close live steps, and block late events

**Preconditions**

- authenticated member test account with an active session and open background task

1. trigger explicit user/admin stop (and verify Clear pending_reset / in-chat stop interrupt payloads) → stop_background true is written on SnapshotReason.STOP checkpoint/interrupt, _write_interrupt, and retry_checkpoint; live session.status emits history_ref null with metadata.session_terminal true and aborted true
2. send late background.task.started, background.task.event, background.turn.started, and agent.update events while STOPPING and after STOPPED → STOPPING rejects new start/event/turn-start while allowing ended/stopped/checkpoint.done; STOPPED/FAILED/revoked suppresses all host background.* and agent.update as hidden marker rows without restoring in_progress

- Verification: verify stop_background forwarding, live terminal closure event, and post-stop event suppression (spec AC8)
- Disposition: automate — critical path for explicit stop fencing

### EPMCDME-19280_TC_012 — Conversation edit, delete, and clear handle standalone Assistant-only follow-up entries cleanly

**Preconditions**

- authenticated member test account with a conversation containing an Assistant-only background follow-up entry

1. read, edit, and delete/clear the Assistant-only entry via conversation API endpoints → operations succeed without assuming a preceding user entry, and entryKey preserves trailing :<digits>$ SQL matching

- Verification: exercise GET/PUT/DELETE conversation endpoints on an Assistant-only entry (plan Task 5, conversation_service.py)
- Disposition: automate — edge case verifying existing conversation mutations on Assistant-only entries

### EPMCDME-19280_TC_013 — Alembic migration e19280a1b2c3 adds background columns, unique index, and extended partial indexes

**Preconditions**

- local PostgreSQL database at revision b3c5d7e9f1a2

1. run forward Alembic migration to e19280a1b2c3 → migration succeeds with lock_timeout 5s and creates codeminions_sessions.limit_scope, codeminions_channel_positions.background_hold, uq_codeminions_events_background_delivery, and updated activity/opener/turn partial indexes

- Verification: run forward migration and inspect schema metadata with read-only SELECT queries (spec Migration)
- Disposition: automate — verifies forward database migration shape

### EPMCDME-19280_TC_014 — Read-only conversation detail exposes background fields while process.* stays retired from chat projection

**Preconditions**

- running backend API serving a conversation with historical process.* and background.* events

1. call GET /v1/conversations/{id} for the conversation → response includes sources.codeminion.detail with active_background_tasks, stop_reason, and limit_scope, and chat projection excludes process.* events while gateway.summary retains them

- Verification: read-only GET /v1/conversations/{id} asserting detail schema and absence of projected process.* frames (spec Runtime Contract, Projection)
- Disposition: automate — read-only API contract check

