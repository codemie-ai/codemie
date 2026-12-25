# Technical Research

**Task**: codeminions background jobs monitors chat idle quota
**Generated**: 2026-12-23T12:56:00Z
**Research path**: filesystem

---

## 1. Original Context

```
## Story: EPMCDME-19280 — CodeMinions — Background jobs and monitors

**Story**
As a CodeMinions user, I want commands, background subagents and monitors to keep running visibly and report back to my agent so that work continues without me keeping the chat active.

**Background**
A build or a quiet monitor may outlast the assistant's reply. If the sandbox sleeps or the chat shows completion too early, the user cannot rely on the agent to follow up.

**Acceptance Criteria**
- AC1: Given a background command, subagent or monitor is running, when the turn ends and the idle interval passes without messages or output, then the sandbox stays awake even with the chat closed.
- AC2: Given concurrent tasks, when one ends, then the rest continue to prevent idle sleep. If delivery is delayed past the idle interval, the sandbox stays awake until the last task ends and all pending results reach the agent. Normal idle rules then resume.
- AC3: Given work started directly or inside a nested subagent, when the reply ends, then the existing activity view shows In progress at the originating call and indicates ongoing work on collapsed ancestors. Expanding reveals the original hierarchy.
- AC4: Given a running task, when it ends or fails, then its original entry leaves In progress and reflects the reported outcome without implying success from termination alone.
- AC5: Given the initiating turn has ended, when a task returns a result or failure or a monitor reports an event, then the session agent receives it with its task identity without another user message, even with chat closed. A continuing monitor stays active.
- AC6: Given a result was delivered, when the chat reconnects or the same event is replayed, then the task is not duplicated and the agent does not act twice on that event.
- AC7: Given the monthly project or member compute allowance is exhausted, when enforcement runs, then affected background work is forcibly stopped without waiting for completion. Chat shows the limit reason. No late result restarts the session. A member limit leaves other members unaffected.
- AC8: Given a session was explicitly stopped, when a late event arrives, then it cannot resume work or restore an active indicator.

**Out of Scope**
- NG1: Redesigning activity, introducing a task manager or scheduling runs outside chat.
- NG2: Defining quotas or implementing a second enforcement policy.

**Decisions**
- D1: Background timeout → No additional timeout, including for silent monitors — user.
- D2: Presentation → Keep the existing style and nesting. This story blocks EPMCDME-18505 — user.
- D3: Delivery → Deliver results to the agent without a new prompt — user.
- D4: Budget exhaustion → Force-stop affected background work at either limit — user.
- D5: When can idle sleep resume? → Wait for pending result delivery unless stopped explicitly or by enforcement — proposed by PO: architecture review.
- Follow-up reply UX (user upfront decision): When a background task or monitor delivers a result after the initiating turn ended (AC5), the agent's follow-up reply appears as a new assistant reply without a synthetic user message, while updating the originating activity entry in place per AC3/AC4.

**Constraints**
- Integrate with EPMCDME-19131 (already merged on `origin/main` in all 3 repos, commit `9d4049b5aa` in `codemie`). Its AC6 permits an in-flight foreground turn to finish before sandbox release. Background tasks cannot delay release.
- Verify on Substrate with a quiet monitor and overlapping nested tasks.

## Repository Scope (`codemie`)
Own the backend (`src/codemie/service/codeminions/`, `src/codemie/service/codeminions_chat/`, repositories/migrations if needed, and vendored runtime contract) changes for EPMCDME-19280:
1. Coordinate directly with `codeminions-runtime` on the E2/E3 contract additions and sync/vendor the updated contract via `scripts/codeminions_contract_sync.py` from sibling checkout `../codeminions-runtime/contract`.
2. Idle sleep & wakefulness (AC1, AC2, D1, D5): Keep the sandbox awake while any background command, subagent, or monitor is running OR while any pending background result/event delivery has not yet reached the agent, even with the chat closed and no new messages/output (no extra background timeout, D1). Resume normal idle rules once the last task ends and all pending results are delivered.
3. Result/event delivery & idempotency (AC5, AC6, D3, user A1): Support background task/monitor follow-up delivery to the agent without a user message even with chat closed, materializing/projecting the agent's follow-up as a new assistant reply without a synthetic user message, while updating the originating activity entry in place (preserving hierarchy/parent ids for AC3 and accurate outcomes for AC4). Guarantee idempotency on replay/reconnect (no duplicate task entries, no double agent execution).
4. Quota enforcement & explicit stop (AC7, AC8, D4, Constraint on EPMCDME-19131): When project or member monthly compute allowance is exhausted, forcibly stop affected background work without waiting for completion (background tasks cannot delay sandbox release, unlike EPMCDME-19131 AC6 foreground turn grace), surface the limit reason in chat, leave other members unaffected on member limit, and ensure no late event/result can restart or resume a limit-stopped or explicitly stopped session or restore an active indicator.
5. Coordinate directly with `codemie-ui` on the exact chat feed / projection / step / history shapes (especially in-place updates for originating activity entries, collapsed ancestor ongoing-work signals, terminal outcomes vs In progress, and standalone follow-up assistant replies).

Deployment note: `codemie`, `codemie-ui`, `codemie-mcp-connect-service`, and `codeminions-runtime` are released together; do not add backward-compatibility shims or tolerant parsing of old shapes (change the contract directly; only keep shared contract files add-only if overlapping another story's open work).
```

---

## 2. Codebase Findings

### Existing Implementations

- **Idle sleep & wakefulness**:
  - `src/codemie/service/codeminions/sessions/reconcile.py:274-294,381-400` — `Reconciler._idle` runs after `quota`, `limit`, `stop_intents`, `answers`; suspends `work` sessions from `idle_candidate_ids`.
  - `src/codemie/repository/codeminions_session_repository.py:157-177,201-249,813-851` — `ACTIVITY_KINDS`, `QUIET_KINDS`, `_idle_time_candidates`, `_without_open_turns`, `idle_candidate_ids`, `is_quiet`. Checks newest activity event (`agent.turn_end`, `agent.question`, `approval.requested`), ignores `agent.update` in `_METADATA_UPDATES`, filters open turn openers via `read_pairing(db, sid).open` unless newest host event < `IDLE_BACKSTOP_FACTOR` (4) * `CODEMINIONS_IDLE_S`. Gap: ignores background processes/subagents/monitors/pending deliveries; 4x backstop eventually expires open openers.
  - `src/codemie/service/codeminions/channel/owner.py:143-456`, `src/codemie/service/codeminions/channel/poller.py:82-200` — polls `starting`/`work`/`resuming` (and `suspending`/`stopping` in `host`) independent of open chat SSE streams.
- **Background process tracking & projection**:
  - `src/codemie/service/codeminions/event_kinds.py:36-37` — `PROCESS_STARTED = "process.started"`, `PROCESS_ENDED = "process.ended"`; in `VISIBLE_KINDS` (`src/codemie/service/codeminions/sessions/user_kinds.py:164-165`).
  - `src/codemie/service/codeminions/gateway_summary.py:145-156,216-238,348-375` — `is_background_call` (Bash `run_in_background=True` only), `_open_processes`/`open_parents` (generation-scoped), `close_previous`. Used only by `channel/routing.py:83,144-161` for `gateway.summary`.
  - `src/codemie/service/codeminions_chat/chat_projection.py:424-441,477-498,1178-1216` — `page_ids`/`agent_placement` nests `process.*` and subagent `agent.update` (`update._meta.claudeCode.parentToolUseId`) under `agent:<parent_id>` when parent ordinal < event ordinal. `_process_started` creates `agent:process:<id>` (`in_progress=True`); `_process_ended` emits `Finished`/`Stopped`/`Ended` (`in_progress=False`, never `error=True`).
  - `src/codemie/service/codeminions_chat/entry_frames.py:34-93` — `is_tool_step` matches `agent:<toolCallId>` with no second `:`; excludes `agent:process:<id>` from `relocate_late_frames`.
- **Turn pairing, live feed & history**:
  - `src/codemie/repository/codeminions_turn_boundaries.py:100-104,256-360,388-441` — `ENTRY_OPENING_KINDS = (USER_MESSAGE, USER_ANSWER)`, `PAIRED_INPUT_KINDS = (USER_MESSAGE, APPROVAL_DECIDED)`, `pair_openers`, `read_pairing`, `open_openers`. No background/monitor opener kind.
  - `src/codemie/service/codeminions_chat/history_pairs.py:88,280-296` & `codeminion_turn_materializer.py:140-200,440-480` — every history entry is a User+Assistant pair (`_ROLES = (USER, ASSISTANT)`) keyed by `<session_id>:<input_ordinal>` (virtual `0` if session starts without input). No standalone Assistant-only entry.
  - `src/codemie/service/codeminions_chat/feed_minion_source.py:165-232,265-327` — `minion_state` sets `reply="running"` iff `state in POLLABLE_STATES and bool(openers)`. `_tool_step_homes` relocates `tool_call_update` only (not `process.ended`).
  - `src/codemie/service/codeminions_chat/turn_end.py:165-350` — `TurnEndStep` writes `turn_ids`/`file_names` onto the Assistant entry of `span_of(entry_extents, boundary.ordinal)` and settles costs/metrics.
- **Event storage & idempotency**:
  - `src/codemie/repository/codeminions_event_repository.py:16-22,74,100-140` & `channel/ingest.py:55-82` — `ON CONFLICT DO NOTHING` on `UNIQUE (session_id, origin, generation, seq)` with monotonic `ordinal` from `codeminions_event_counters`. No semantic delivery-key dedup across different `seq` or generations.
- **Quota enforcement & explicit stop**:
  - `src/codemie/service/codeminions/quota/enforcement.py:66-142` & `quota/refusal.py:39-61` — `stop_exhausted` records `limit` intent for `WORK`/`SUSPENDED`/`STARTING`/`RESUMING`/`SUSPENDING` in exhausted scope (project total first, then member; member cap leaves other members unaffected).
  - `src/codemie/service/codeminions/quota/policy.py:120-144` — `stop_policy`: quiet or `SUSPENDED` → `STOP_QUIET` (`interrupt=False`); busy `WORK`/`STARTING` → `WAIT` until `stop_requested_at + grace_s` (60s default, `configs/codeminions_limits.py:27`), then `STOP_INTERRUPT`.
  - `src/codemie/service/codeminions/sessions/service.py:900-1035` & `sessions/snapshots.py:456-468` — `_stop_from_work` sends `session.checkpoint` (with `session.interrupt` only when `interrupt=True`); `_abort_busy_limit_stop` aborts `limit` stop on `busy` without an interrupt row and returns session to `WORK`. Explicit stop (`user`/`admin`) runs `session.interrupt` + `session.checkpoint` → `session.stop` → delete → `stopped`. Revoked uses `_hard_stop`.
  - `poller.py:82-104` exits on `revoked`/`suspended`/`stopped`/`failed`; `user_kinds.py:95-120` `agent_view` returns `None` there. `chat_projection.py:1005-1025` `_stopped_note` renders `limit` reason text.
- **Other touched code**:
  - `scripts/codeminions_contract_sync.py:1-96` vendors `contract.py`, `index.json`, `schemas/` to `src/codemie/clients/codeminions_contract/` with `PIN` (currently `aa81094a08d50cb97ac8b9298be142df2f60f23c`).
  - `src/codemie/rest_api/models/codeminions.py:90-112` defines partial indexes (`turn_kinds`, `opener_kinds`, `activity_kinds`, `tool_call_id`, `agent_state`).

### Decisions Already in the Code

- **Vendored contract pinned byte-identically** (`scripts/codeminions_contract_sync.py:45-62`, `channel/answers.py:105`).
- **`event_kinds.py` single registry** (`event_kinds.py:15-17`, verified by `test_event_kinds_alignment.py`).
- **`source: gateway` trust boundary** (`chat_projection.py:21-29,553-575`): only gateway events may emit `interrupted`/`aborted`, error fields, or `apr-`/`gw:`/`llm:` ids.
- **`frame.last` closes all open thoughts** (`frame_fold.py:124-126`, client rule `chat_projection.py:34`). Reason: none found.
- **Immutable `parent_id` & acyclic tree** (`frame_fold.py:68-96`): dangling parents (cross-turn) are dropped to top level.
- **Quota stop never sends `session.stop`** (`../codeminions-runtime/contract/README.md:57-76`, EPMCDME-19131): `session.stop` writes `stopped` into host state and blocks restored messages.
- **Idle backstop `IDLE_BACKSTOP_FACTOR = 4`** (`codeminions_session_repository.py:177,241-249`): caps open-opener hold at 4x `CODEMINIONS_IDLE_S`.
- **User+Assistant history pairs** (`history_pairs.py:88,280-296`): no Assistant-only entry shape exists. Reason: none found.
- **Turn ownership via `turn_claim.turn_alive`** (`codeminions_chat/turn_claim.py:92-102`): `state in POLLABLE_STATES and bool(open_openers(db, session_id))`.

### Task Statements Checked Against the Code

- EPMCDME-19131 merged (`9d4049b5aa`), AC6 foreground grace before release — **holds** in `codemie` (`quota/policy.py:128-144`, `docs/superpowers/tasks/2026-12-16-codeminions-compute-limits/spec.md:27`). Runtime commit `496a278` confirmed; UI repo unverified.
- Quota enforcement "forcibly stop affected background work without waiting for completion" — **contradicted** by EPMCDME-19131 contract (`../codeminions-runtime/contract/README.md:65-68`, forbids `session.stop`), `_stop_from_work` (`service.py:968-988`), and `_abort_busy_limit_stop` (`snapshots.py:456-468`).
- "no extra background timeout, D1" — **keeps an existing mechanism in place**: `IDLE_BACKSTOP_FACTOR = 4` (`codeminions_session_repository.py:177,241-249`), used by `idle_candidate_ids` and `is_quiet`.
- "shows In progress at the originating call ... when the reply ends" (AC3) — **contradicted** by `frame_fold.py:124-126` (`last=True` closes all thoughts) and `entry_frames.py:34-41` (does not relocate `agent:process:*`).
- "reflects the reported outcome without implying success from termination alone" (AC4) — **contradicted** by `chat_projection.py:1203-1215` (never sets `error=True`; schema says "no exit code").
- "new assistant reply without a synthetic user message" — **keeps an existing mechanism in place**: User+Assistant pair model in `history_pairs.py:88,280-296` & `codeminion_turn_materializer.py:140-150`.
- Vendor contract via `scripts/codeminions_contract_sync.py` from `../codeminions-runtime/contract` — **holds** (script and sibling exist; sibling has no EPMCDME-19280 additions yet).
- Coordinate with `codemie-ui` — **unverified** (outside repo scope).

### Consumers of Changed Contracts

- `ACTIVITY_KINDS` / `QUIET_KINDS` / `idle_candidate_ids` / `is_quiet` (`codeminions_session_repository.py`): `sessions/reconcile.py:389`, `sessions/service.py:928`, partial index `ix_codeminions_session_events_activity_kinds` (`models/codeminions.py:106-109`).
- `PROCESS_STARTED` / `PROCESS_ENDED` (`event_kinds.py:36-37`): `user_kinds.py:164-165`, `channel/routing.py:83`, `gateway_summary.py:353,371-373`, `chat_projection.py:134-136,480,1292-1293`.
- `ENTRY_OPENING_KINDS` / `PAIRED_INPUT_KINDS` / `read_pairing` / `open_openers` (`codeminions_turn_boundaries.py`): `codeminions_session_repository.py:248`, `codeminion_turn_materializer.py:57-62,146,164,331`, `feed_minion_source.py:48,257,274`, `history_pairs.py:63,167`, `history_repair.py:41`, `turn_claim.py:43,101`, `turn_end.py:57,209,303`, `user_sessions.py:41,529`, partial index `ix_codeminions_session_events_opener_kinds` (`models/codeminions.py:97-100`).
- `stop_policy` (`quota/policy.py:128`): `sessions/service.py:930`.
- `fold_origin_frames` / `nest_thoughts` / `turn_answer` (`frame_fold.py`): `codeminion_turn_materializer.py:73,440-445,495`.
- Vendored contract (`src/codemie/clients/codeminions_contract/`): `channel/answers.py`, `channel/ingest.py`, `sessions/events.py`, `channel/owner.py`, `test_event_kinds_alignment.py`.

### Architecture and Layers Affected

Contract (`clients/codeminions_contract/`), Models/Indexes (`rest_api/models/codeminions.py`), Repositories (`codeminions_session_repository.py`, `codeminions_turn_boundaries.py`, `codeminions_event_repository.py`), Core Services (`event_kinds.py`, `sessions/reconcile.py`, `sessions/service.py`, `sessions/snapshots.py`, `sessions/user_kinds.py`, `quota/policy.py`, `quota/enforcement.py`, `channel/routing.py`, `channel/poller.py`, `gateway_summary.py`), Chat Bridge (`chat_projection.py`, `frame_fold.py`, `entry_frames.py`, `page_context.py`, `codeminion_turn_materializer.py`, `feed_minion_source.py`, `history_pairs.py`, `history_repair.py`, `turn_end.py`, `turn_claim.py`, `user_sessions.py`).

### Integration Points

`codeminions-runtime` (E2 HTTP + E3 events, version 1), `codemie-ui` (live `FeedService` + expanded `GeneratedMessage` history), `integration_gateway` (`gateway_summary.py`), `conversation.turns` (`turn_claim.py`), post-commit `live_wake` (`codeminions_chat/wake.py` → `PairScheduler` → `TurnEndStep`).

### Patterns and Conventions

Optimistic version-guarded transitions; E3 validation on ingest (unknown kinds pass); pure projection/fold modules with batched `page_context`; sequential error-isolated reconciler steps.

---

## 3. Documentation Findings

- `.ai-run/guides/development/codeminions-local-stand.md` (local stand).
- `docs/superpowers/tasks/2026-12-16-codeminions-compute-limits/spec.md` (EPMCDME-19131).
- `../codeminions-runtime/contract/README.md:57-76` (EPMCDME-19131 quota-stop contract).
- Inline specs: `chat_projection.py:21-35` (trust/merge rules), `codeminions_turn_boundaries.py:15-61` (pairing/restart rules).
- Derived: contract changes commit in `codeminions-runtime` before vendoring via `scripts/codeminions_contract_sync.py`.

---

## 4. Testing Landscape

- **Existing**: 141 files in `tests/codemie/service/codeminions/` (`channel/`, `quota/`, `sessions/`, `test_gateway_summary.py`, `test_event_kinds_alignment.py`) and 46 files in `tests/codemie/service/codeminions_chat/` (`test_chat_projection*.py`, `test_frame_fold*.py`, `test_codeminion_turn_materializer*.py`, `test_history_pairs*.py`, `test_feed_minion_source*.py`, `test_open_openers_pg.py`, `test_turn_end_pg.py`, `test_turn_claim_pg.py`).
- **Framework**: pytest with unit tests + `*_pg.py` PostgreSQL integration tests (SQLite skips `pg_advisory_xact_lock`); shared `fixtures/live_page_frames.json` (`frame_fold.py:30`).
- **Gaps**: background tasks keeping sessions awake past idle/backstop; pending delivery delaying sleep; `in_progress` surviving `frame.last`; Assistant-only follow-up history entries; quota force-stop of background work; late events after explicit/limit stop.

---

## 5. Configuration and Environment

- Env vars (`src/codemie/configs/config.py`): `CODEMINIONS_IDLE_S` (900), `CODEMINIONS_RECONCILE_INTERVAL_S` (60), `CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S` (300), `CODEMINIONS_CHAT_STOP_DEADLINE_S` (10), `CODEMINIONS_OWNER_TTL_S` (15), `CODEMINIONS_OWNER_RENEW_S` (5), `CODEMINIONS_OWNER_SUPERVISOR_PERIOD_S` (5), `CODEMINIONS_OWNER_MAX_SESSIONS` (40).
- Customer config (`src/codemie/configs/codeminions_limits.py`): `limitStopGraceSeconds` (60s default, 3600 max), concurrency & monthly compute hours.
- Feature flag: `feature.codeminions_enabled()` gates `Reconciler`, `MinionFeedSource`, `MinionTurnSender`. Coordinated multi-repo release (no backward-compat shims).

---

## 6. Risk Indicators

- **Speculative: Uncommitted runtime contract** — `../codeminions-runtime/contract` lacks EPMCDME-19280 E2/E3 additions; `codemie` cannot vendor until runtime commits them.
- **EPMCDME-19131 quota-stop tension** — README forbids `session.stop` and `_abort_busy_limit_stop` (`snapshots.py:456-468`) aborts on `busy` without interrupt; AC7/D4 requires force-stopping background work (Section 2).
- **`IDLE_BACKSTOP_FACTOR = 4` vs D1** — `codeminions_session_repository.py:177,241-249` drops open-opener hold after 4x idle time, sleeping silent monitors (Section 2).
- **`frame.last` closes all open steps** — `frame_fold.py:124-126` & client rule (`chat_projection.py:34`) conflict with AC3 (Section 2).
- **History pairs & late-frame relocation** — `history_pairs.py:88,280-296` requires User+Assistant pairs; `entry_frames.py:34-41` excludes `agent:process:*` (Section 2).
- **No semantic dedup beyond `(generation, seq)`** — `codeminions_event_repository.py:16-22`; replays on new seq/generation risk duplication (AC6).
- **Partial index drift** — new activity/opener kinds require matching partial indexes in `models/codeminions.py:92-112` (Speculative: Alembic migration if predicates change).
- **`turn_claim` vs autonomous follow-ups** — `turn_claim.py:92-102` ties turn ownership to `open_openers`.
- **`codemie-ui` unverified** — shared `fixtures/live_page_frames.json` merge contract must stay aligned.
- **Substrate verification** — silent monitors and nested overlapping tasks cannot be validated on SQLite/fake hosts alone.

---

## 7. Summary for Complexity Assessment

EPMCDME-19280 spans nearly every CodeMinions backend layer: vendored contract, partial indexes, repositories (`codeminions_session_repository.py`, `codeminions_turn_boundaries.py`, `codeminions_event_repository.py`), core lifecycle/quota/routing (`reconcile.py`, `service.py`, `snapshots.py`, `quota/policy.py`, `quota/enforcement.py`, `channel/routing.py`, `gateway_summary.py`), and the full chat projection/history stack (`chat_projection.py`, `frame_fold.py`, `entry_frames.py`, `feed_minion_source.py`, `codeminion_turn_materializer.py`, `history_pairs.py`, `turn_end.py`, `turn_claim.py`). It is tightly coupled to coordinated contract changes in `codeminions-runtime` and rendering/merge rules in `codemie-ui`.

Technical novelty is high because three existing assumptions break: (1) `frame_fold.py` and the client merge rule close all `in_progress` thoughts on `frame.last`; (2) `history_pairs.py`/`codeminion_turn_materializer.py` require User+Assistant pairs and `entry_frames.py` excludes `agent:process:*` from relocation; (3) `idle_candidate_ids`/`is_quiet` ignore background tasks and apply a 4x backstop, while EPMCDME-19131 avoids `session.stop` and lets `busy` checkpoints abort without interrupt.

Existing test coverage is strong (141 + 46 files including `_pg` tests), but lacks coverage for persistent background wakefulness, pending delivery holds, `in_progress` across turn end, Assistant-only follow-up entries, semantic replay dedup, and quota force-stop of background work. Top risks are cross-repo contract coordination, reconciling AC7/D4 with EPMCDME-19131, idempotency on replay/reconnect, and live Substrate verification.

---

## 8. External References

- **Sibling runtime contract** — `/Users/yanaasadchaya/orca/workspaces/epmcdme-19280-codeminions-background-jobs-and-monitors/codeminions-runtime/contract` (HEAD `3527ec92aec56c4b7f502cec0f9f85d1f2a20234`).
  - `schemas/v1/*.schema.json`, `contract.py`, `index.json` are byte-identical to `src/codemie/clients/codeminions_contract/` (PIN `aa81094a08d50cb97ac8b9298be142df2f60f23c`); no EPMCDME-19280 additions exist yet.
  - `e3-events.schema.json:497-535`: `process.started` (`process_id`, `parent_id`, `command`) and `process.ended` (`process_id`, `parent_id`, `reason`: `"exited"` | `"stopped"`, "no exit code").
  - `index.json:25`: `host.turn_input_kinds: ["session.agent", "session.message", "session.approval"]`.
  - `README.md:57-76` (EPMCDME-19131 `496a278`): quota stop sends `session.checkpoint` (soft `session.interrupt` after grace), never `session.stop`; `busy` is retryable; no wire field for `limit`.
- **`codemie-ui` / `codemie-mcp-connect-service`** — not inspected (outside scope).

## Facts Added by Review

Researched for the names the spec relies on, after the analysis above was written. Read like the facts layer; where a line here contradicts one above, this one was read later.

- Defined: `src/codemie/agents/supervisor/compat.py:1-37` — re-exports LangGraph supervisor compatibility helpers (`apply_langgraph_supervisor_compatibility_patch`, `METADATA_KEY_PARALLEL_SUBAGENT_PARENT_HANDOFF`, `PARALLEL_SUBAGENT_HANDOFF_ACK_KEY`, and pre-model hooks).
- Unrelated existing uses: webhook metadata/logging in `src/codemie/triggers/bindings/github_webhook_security.py:96,275`, `src/codemie/triggers/bindings/gitlab_webhook_security.py:192`, `src/codemie/triggers/bindings/webhook.py:375,386,479,489`; tested in `tests/codemie/triggers/bindings/test_github_webhook_security.py:145`, `test_gitlab_webhook_security.py:214`.
- Existing conversation/request use: `AssistantChatRequest.background_task: Optional[bool] = Field(default=False)` at `src/codemie/core/models.py:743`. `src/codemie/rest_api/routers/conversation/send.py:114` hardcodes `"background_task": False` on the conversation send route. `ROUTE_FIELDS = frozenset({"conversation_id", "stream", "background_task"})` at `src/codemie/service/conversation/turn_senders.py:63` excludes it from `message_parts(chat)` (`:89-97`). Other grep hits are FastAPI `BackgroundTasks` parameter names (`background_tasks`).
- Defined: `frame_id(source: str, seq: int, index: int) -> str` returning `f"{source}:{seq}:{index}"` at `src/codemie/service/conversation/feed_sources.py:69`; sibling helpers `assistant_frame_id` (`:74`) and `unmirrored_frame_id` (`:80`). Field `FeedFrame.frame_id: str` at `feed_sources.py:88`.
- Behavior: `TurnFramesItem._identify_frames` (`feed_sources.py:108-116`, via `_identified` `:119-126`) assigns `frame_id(source, seq, index)` to each frame in `chat` that lacks one, ensuring the same frame has the same id across streams.
- Consumers: `src/codemie/service/conversation/assistant_frame_stamping.py:32-63`, `src/codemie/service/conversation/assistant_live_text.py:55,199`, `src/codemie/service/codeminions_chat/turn_sender.py:38-40` (shares feed `frame_id` over NDJSON). Tested in `tests/codemie/service/conversation/test_feed_frame_ids.py`, `tests/codemie/service/codeminions_chat/test_turn_sender.py:895,945-968`, `tests/codemie/service/conversation/test_feed_service.py:974`, `tests/codemie/core/test_thread.py:365-369`.
- Defined: `HistoryRef(kind: str, ref: str)` at `src/codemie/rest_api/models/conversation.py:204`; `_HISTORY_REF_PERSISTED_FIELDS` at `:218`; `GeneratedMessage.history_ref: HistoryRef | None = None` at `:269`. Live feed field `TurnFramesItem.history_ref: dict[str, str]` at `src/codemie/service/conversation/feed_sources.py:100`; assistant helper `assistant_ref` at `:56`.
- Behavior on CodeMinions path: `src/codemie/service/codeminions_chat/history_pairs.py:318,326` writes `{kind: "codeminion", ref: "<session>:<input_ordinal>"}` onto User/Assistant pointer entries. `src/codemie/service/codeminions_chat/feed_minion_source.py:218-220,325` (`_entry_ref`) tags each live `TurnFramesItem` with the entry ref of `homes.get(event.seq, event.seq)`. `GeneratedMessage` strips non-reference fields on JSONB persistence when `history_ref` is set (`conversation.py:309-311`).
- Consumers: `src/codemie/service/conversation_service.py:108-148,448-525,1230-1363,2033` (dedup/keys, SQL tombstone bounds parsing `:<digits>$`, billing skip), `src/codemie/service/conversation/history_materializer.py:96-97` (kind dispatch), `src/codemie/service/codeminions_chat/codeminion_turn_materializer.py:320` (expansion key), `history_repair.py:174,190`, `turn_end.py:219,355,369`, `src/codemie/rest_api/handlers/tool_call_resume.py:312`, `assistant_frame_stamping.py:53,65-66`, `assistant_live_text.py:178`.
- Defined: `src/codemie/service/codeminions_chat/entry_frames.py:88-93` (module is 104 lines).
- Consumers: sole production caller is `_fold_session` in `src/codemie/service/codeminions_chat/codeminion_turn_materializer.py:81,387`.
- Defined: `src/codemie/service/codeminions_chat/feed_minion_source.py:223-241`.
- Consumers: sole caller is `MinionFeedSource._items` (`feed_minion_source.py:321`), which passes `homes.get(event.seq, event.seq)` to both `_entry_ref` (`:325`, setting `history_ref`) and `_entry_key` for `is_after_clear` (`:334`).
- Defined: `src/codemie/service/codeminions_chat/codeminion_turn_materializer.py:546-567`.
- Consumers: sole production caller is `_expand` in `codeminion_turn_materializer.py:523`.
- Defined: `SESSIONS_TABLE = "codeminions_sessions"` at `src/codemie/rest_api/models/codeminions.py:50`; SQLModel ORM class `CodeMinionsSession` at `:200-291`. Key constraints: `ck_codeminions_sessions_phase_invariant` (`:64,77-81`), `ck_codeminions_sessions_step_invariant` (`:65,85-91`), `fk_codeminions_sessions_snapshot_in_progress` (`:63`).
- Migrations: created in `src/external/alembic/versions/8b1d5e6f2a90_codeminions_schema.py:62,73,112-115,173-174`; altered in `c7d1f3a5b9e2_codeminions_chat_reset.py:38` and `d4f1a8c6b329_codeminions_compute_limits.py:43`.
- Consumers: `src/codemie/repository/codeminions_session_repository.py` (primary data access), `src/codemie/service/codeminions/sessions/events.py:207`, `src/codemie/service/codeminions_chat/turn_claim.py:44`, and Alembic/model/service tests listed in Section 4.
- Defined: `SourceState.detail: dict[str, Any] | None = None` at `src/codemie/rest_api/models/conversation_feed.py:34,47` (re-exported by `src/codemie/service/conversation/feed_sources.py:45`). Model docstring marks `status` and `detail` as display-only (`conversation_feed.py:38-39`).
- Behavior: populated for CodeMinions by `_state_detail(view, supports_files)` at `src/codemie/service/codeminions_chat/feed_minion_source.py:132-148`, called from `minion_state` (`:190`). Always emits `session_id`, `phase`, `supports_files`, `recovery`, `agent`; conditionally emits `stop_requested`, `failure`, `continue_until`, `stop_reason`, `answer_saved`. `assistant_turns.py:93-94` leaves `detail=None`. `FeedService._assemble` (`feed_service.py:479-498`) and `merge_state` (`feed_sources.py:141-156`) forward `states` into `ConversationState.sources[name]` unchanged; `state_marker` (`feed_sources.py:159-161`) hashes the full `ConversationState` JSON including `detail`.
- Consumers: no backend code reads `SourceState.detail`; wire clients receive it via `ConversationStateItem` on the feed. Direct assertions live in `tests/codemie/service/codeminions_chat/test_feed_minion_source.py:746-822` and `test_feed_session_state_pg.py:171-222`.
- **Single-entry ownership for late tool frames**: `entry_frames.py:88-93` relocates non-text, non-a2ui `agent:<toolCallId>` frames to the entry of their `tool_call` event (dropping them when that home entry is outside `owned`); `feed_minion_source.py:223-241` mirrors the same rule live by rewriting `history_ref` and `is_after_clear` using `_tool_step_homes`. Both rely on `events.tool_call_ordinals` and partial index `ix_codeminions_events_tool_call_id` (`models/codeminions.py:100-101`).
- **`history_ref` pointer format & SQL bound assumption**: `conversation_service.py:448-525` parses `history_ref.ref` as `:<digits>$` (trailing numeric ordinal) for `bounds_json` comparisons; `history_pairs.py:318` writes `<session>:<input_ordinal>`.
- **`SourceState.detail` is display-only by contract**: `conversation_feed.py:38-39` documents `status` and `detail` as display-only; `feed_minion_source.py:34-36` states `status` and `detail.phase` decide lifecycle and `reply` decides turn indicator while `detail.agent` never decides either. However, `feed_minion_source.py:184` does read `view.stop_reason == "revoked"` to set `input = "closed"`, and `state_marker` hashes the entire `SourceState` including `detail` (`feed_sources.py:159-161`).
- **Frame identity stability**: `frame_id` (`feed_sources.py:69`) is derived deterministically from `(source, seq, index)` so dedup holds across live feed and send NDJSON (`test_turn_sender.py:945-968`).
- **`background_task` excluded from chat routing parts**: `routers/conversation/send.py:114` forces `background_task=False` and `turn_senders.py:63` strips it via `ROUTE_FIELDS`.
- **`feed_minion_source`** (`MINION_SOURCE`, `MinionFeedSource`, `minion_state`) is imported by `src/codemie/service/codeminions_chat/registration.py:36`, `turn_claim.py:45`, `turn_sender.py:88`, and 8 test files (`test_feed_minion_source.py`, `test_feed_minion_source_pg.py`, `test_feed_minion_supports_files.py`, `test_feed_session_state_pg.py`, `test_history_live_first_page.py`, `test_reset_feed.py`, `test_turn_claim_pg.py`, `test_turn_sender.py`).
- **`entry_frames`** is imported only by `src/codemie/service/codeminions_chat/codeminion_turn_materializer.py:81`.
- **`persisted_thoughts`** is called only by `codeminion_turn_materializer.py:523`.
- **`SourceState`** is shared across `rest_api/models/conversation_feed.py:34`, `service/conversation/feed_sources.py:45`, `service/conversation/feed_service.py:88`, `service/conversation/assistant_turns.py:76`, and `service/codeminions_chat/feed_minion_source.py:75`.
- **`events.tool_call_ordinals`** is called in `feed_minion_source.py:240`, `codeminion_turn_materializer.py:386`, and `page_context.py:135`.
