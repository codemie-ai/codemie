# CodeMinions — Background Jobs & Monitors (EPMCDME-19280) Plan

> **For agentic workers:** Use `superpowers:subagent-driven-development` or `superpowers:executing-plans`. Commit per task using the repository's existing convention.

**Goal:** Implement `codemie` backend support for background commands, subagents, and monitors (vendored E2/E3 contract, atomic ingest dedup/fencing, SQL idle wakefulness, quota/explicit force-stop, Assistant-only follow-up turns, unified activity projection).

**Architecture:** Add `background.task.*`/`background.turn.*` add-only (keep `process.*` for `gateway.summary`); enforce dedup, fencing, and `codeminions_channel_positions.background_hold` in `store_events` without lock-order inversion; split `client_outbox` vs `host_event` openers declaratively; unify live/history frame-home resolution with bounded post-window closure.

**Tech Stack:** Python 3.12, SQLModel/SQLAlchemy, PostgreSQL, Alembic, pytest (`*_pg.py`).

---

## Task 1: Contract sync, event kinds, models, and Alembic migration

Test-first: yes — `test_background_event_kinds_and_visible_aligned` and `test_background_migration_upgrade_downgrade_pg`.

**Files:**
- Modify: `src/codemie/clients/codeminions_contract/`
- Modify: `scripts/codeminions_contract_sync.py:1-96`
- Modify: `src/codemie/service/codeminions/event_kinds.py:20-56`
- Modify: `src/codemie/service/codeminions/sessions/user_kinds.py:148-174`
- Modify: `src/codemie/rest_api/models/codeminions.py:200-291,365-445`
- Create: `src/external/alembic/versions/e19280a1b2c3_codeminions_background_jobs.py`
- Test: `tests/codemie/service/codeminions/test_event_kinds_alignment.py`
- Test: `tests/codemie/service/codeminions/test_codeminions_background_migration_pg.py`

- [ ] **Step 1:** Add alignment assertions scoped to `event_kinds.py`, `BACKEND_ONLY` (including `BACKGROUND_EVENT_IGNORED`), `VISIBLE_KINDS` (swapping `process.*` for the 5 visible `background.*` kinds), and vendored schemas/`PIN` (including frozen v1 fields: `active_background_tasks_overflow`/`pending_deliveries_overflow` on `agent.state`, optional `stop_reason` on `background.task.ended`, structured `deliveries[]` on `background.turn.{started,ended}`, optional `stop_background` on `session.checkpoint`/`session.interrupt`). Create PG upgrade/downgrade test verifying `codeminions_sessions.limit_scope`, `codeminions_channel_positions.background_hold`, `uq_codeminions_events_background_delivery`, and the extended DB partial indexes.
- [ ] **Step 2:** Run `pytest tests/codemie/service/codeminions/test_event_kinds_alignment.py tests/codemie/service/codeminions/test_codeminions_background_migration_pg.py -v` -> FAIL.
- [ ] **Step 3:** Check `../codeminions-runtime/contract` first; if the EPMCDME-19280 E2/E3 schemas + `contract/README.md` are committed there, run `python scripts/codeminions_contract_sync.py --from ../codeminions-runtime/contract`. Otherwise pause/wait for `codeminions-runtime` (or apply the frozen v1 contract temporarily and re-sync via `scripts/codeminions_contract_sync.py` as the authoritative source once `codeminions-runtime` commits). Add `BACKGROUND_TASK_{STARTED,EVENT,ENDED}`, `BACKGROUND_TURN_{STARTED,ENDED}`, and hidden `BACKGROUND_EVENT_IGNORED = "background.event.ignored"` (`event_kinds.py`); swap `process.*` for the 5 visible `background.*` kinds in `VISIBLE_KINDS` (`user_kinds.py`). In `models/codeminions.py`, add `limit_scope: str | None = None` to `CodeMinionsSession`, `background_hold: bool = False` (server default `false()`) to `CodeMinionsChannelPosition`, and `uq_codeminions_events_background_delivery` on `(session_id, payload->>'delivery_id') WHERE kind = 'background.turn.started'` to `CodeMinionsSessionEvent` (leave `SESSION_EVENT_{ACTIVITY,OPENER,TURN}_KINDS_SQL` untouched until Tasks 3 and 5 so existing alignment tests stay green). Create Alembic revision `e19280a1b2c3` (revises `b3c5d7e9f1a2`, `SET LOCAL lock_timeout = '5s'`) adding both columns, the unique index, and rebuilding `ix_codeminions_session_events_activity_kinds` (adding `BACKGROUND_TASK_*` and `BACKGROUND_TURN_*`), `ix_codeminions_session_events_opener_kinds` (adding `BACKGROUND_TURN_STARTED` and `BACKGROUND_TURN_ENDED`), and `ix_codeminions_session_events_turn_kinds` (adding `BACKGROUND_TURN_ENDED` only).
- [ ] **Step 4:** Re-run Step 2 pytest -> PASS.

---

## Task 2: Atomic ingest dedup, post-stop fencing, and background state

Test-first: yes — `test_store_events_delivery_replay_marker_pg`, `test_store_events_stopping_and_stopped_fencing_pg`, `test_store_events_background_hold_agent_state_overflow_precedence_pg`, `test_agent_contexts_and_user_session_view_background_wiring_pg`.

**Files:**
- Create: `src/codemie/service/codeminions/background_state.py`
- Modify: `src/codemie/repository/codeminions_event_repository.py:550-635`
- Modify: `src/codemie/repository/codeminions_agent_contexts.py:120-147`
- Modify: `src/codemie/service/codeminions/sessions/user_kinds.py:57-145`
- Modify: `src/codemie/service/codeminions_chat/user_sessions.py:161-210,776-846`
- Test: `tests/codemie/service/codeminions/test_background_ingest_pg.py`

- [ ] **Step 1:** Create PG tests covering cross-seq/gen `delivery_id` replay, duplicate `(gen, task_id)`/`(gen, task_id, event_id)`, `STOPPING` vs `revoked`/`STOPPED`/`FAILED` suppression, contiguous `acked_seq`, `agent.state` stale-task reconciliation (skipped when `active_background_tasks_overflow > 0`), `background_hold` on `codeminions_channel_positions` (including `active_background_tasks_overflow` and `pending_deliveries_overflow`), and `agent_contexts_in` -> `agent_view` -> `UserSessionView` wiring (`active_background_tasks`, `limit_scope`).
- [ ] **Step 2:** Run `pytest tests/codemie/service/codeminions/test_background_ingest_pg.py -v` -> FAIL.
- [ ] **Step 3:** Create `background_state.py` (`reconcile_background_state`: current-gen `background.task.{started,ended}` authoritative; current-gen non-retired `agent.state` supplies `pending_delivery_ids`, `background_turn_delivery_id`, `active_background_tasks_overflow`, and `pending_deliveries_overflow`, and reconciles stale open tasks when `ordinal > max(background.task.* ordinal)` ONLY if `active_background_tasks_overflow == 0`; `background_hold = bool(active_tasks or active_background_tasks_overflow > 0 or pending_delivery_ids or pending_deliveries_overflow > 0)`; `active_background_tasks = len(active_tasks) + active_background_tasks_overflow`). In `codeminions_event_repository.py` (leaving `channel/ingest.py` transport-only): reset `background_hold=False` in `open_generation` (`:550-584`); inside `store_events` (`:585-635`), keep the `codeminions_channel_positions` guard update/lock first before `_allocate`, read `codeminions_sessions.(state, revoked)` via plain `SELECT` (no session row lock, preserving `sessions -> channel_positions -> event_counters` lock order), rewrite suppressed/duplicate rows to `BACKGROUND_EVENT_IGNORED` (savepoint fallback on `uq_codeminions_events_background_delivery`), re-update the already-locked `codeminions_channel_positions.background_hold`, and add `background_task_started_ordinals`/`background_task_ended_after`. In `codeminions_agent_contexts.py:120-147`, load current-generation `background.task.{started,ended}` rows per session batch into `AgentContext.background_task_events` (default `()`). Extend `AgentView`/`AgentContext` (`user_kinds.py:57-145`) via `reconcile_background_state` with `active_background_task_ids`, `pending_delivery_ids`, `background_turn_delivery_id`, `active_background_tasks`, `active_background_tasks_overflow`, `pending_deliveries_overflow`, and add `limit_scope: str | None = None` to `UserSessionView` (`user_sessions.py:161-210,776-846`), populated in `_build` from `session.limit_scope`.
- [ ] **Step 4:** Re-run Step 2 pytest -> PASS.

---

## Task 3: Idle wakefulness, SQL exclusion, and owner/reconcile observability

Test-first: yes — `test_silent_monitor_survives_idle_and_backstop_pg`, `test_concurrent_tasks_and_pending_delivery_hold_then_resume_pg`, `test_is_quiet_false_during_background_hold_pg`, `test_sql_excludes_background_hold_before_limit_pg`, `test_owner_warns_capacity_when_unowned_remain`.

**Files:**
- Modify: `src/codemie/rest_api/models/codeminions.py:106-109`
- Modify: `src/codemie/repository/codeminions_session_repository.py:120-260,813-860,1800-1850`
- Modify: `src/codemie/service/codeminions/channel/owner.py:293-301`
- Modify: `src/codemie/service/codeminions/sessions/reconcile_channel.py:148-163`
- Test: `tests/codemie/service/codeminions/test_idle_background_pg.py`
- Test: `tests/codemie/service/codeminions/channel/test_owner.py`
- Test: `tests/codemie/service/codeminions/test_event_kinds_alignment.py`

- [ ] **Step 1:** Create PG tests for AC1/AC2/D1/D5, `is_quiet` returning `False` when `codeminions_channel_positions.background_hold=True` (including silent monitor after `agent.turn_end`), SQL exclusion of `background_hold=True` before `LIMIT`, `has_foreground_turn` (open `PAIRED_INPUT_KINDS`), and add owner capacity warning test.
- [ ] **Step 2:** Run `pytest tests/codemie/service/codeminions/test_idle_background_pg.py tests/codemie/service/codeminions/channel/test_owner.py tests/codemie/service/codeminions/test_event_kinds_alignment.py -k "background or unowned or activity" -v` -> FAIL.
- [ ] **Step 3:** In `codeminions_session_repository.py`: add `BACKGROUND_TASK_*`/`BACKGROUND_TURN_*` to `ACTIVITY_KINDS` and `BACKGROUND_TURN_ENDED`, `BACKGROUND_TASK_ENDED` to `QUIET_KINDS`, updating `SESSION_EVENT_ACTIVITY_KINDS_SQL` in `models/codeminions.py:106-109` to match. In `_idle_time_candidates`, outerjoin `CodeMinionsChannelPosition` (`_P`) on `_P.session_id == _S.id` and filter `func.coalesce(_P.background_hold, False).is_(False)` (so both `idle_candidate_ids` and `is_quiet` exclude active background work and pending deliveries at SQL level). Update `_without_open_turns` to check `row.kind in (AGENT_TURN_END, BACKGROUND_TURN_ENDED, BACKGROUND_TASK_ENDED)` so idle resumes after task end without marking open foreground turns quiet. Clear `_P.background_hold = False` in `_retire_channel_position` (`:131-141`) and on suspend/stop/fail transitions before `_record` (preserving `sessions -> channel_positions -> event_counters` lock order). Add `has_foreground_turn(session_id, now)` checking open `PAIRED_INPUT_KINDS` openers (refined to `OpenerSpec.origin == "client_outbox"` in Task 5). Add structured unowned/capacity alerting fields in `owner.py:293-301` and unsettled-backlog logging on `stop_intents` budget expiry (`reconcile_channel.py:148-163`).
- [ ] **Step 4:** Re-run Step 2 pytest and `pytest tests/codemie/service/codeminions/test_event_kinds_alignment.py -v` -> PASS.

---

## Task 4: Quota force-stop, `stop_background`, and `limit_scope` lifecycle

Test-first: yes — `test_quota_force_stops_background_keeping_foreground_grace`, `test_member_limit_sets_limit_scope_and_status_payload_sparing_others`, `test_stop_background_on_all_stop_paths_clear_and_retry`, `test_limit_scope_clears_on_withdraw_abort_continue`.

**Files:**
- Modify: `src/codemie/service/codeminions/quota/policy.py:120-144`
- Modify: `src/codemie/service/codeminions/quota/enforcement.py:77-140`
- Modify: `src/codemie/repository/codeminions_session_repository.py:442-448,1800-1850,1922-1975`
- Modify: `src/codemie/service/codeminions/sessions/events.py:204-234`
- Modify: `src/codemie/service/codeminions/sessions/user_kinds.py:304-357`
- Modify: `src/codemie/service/codeminions/sessions/service.py:846-995`
- Modify: `src/codemie/service/codeminions/sessions/snapshots.py:434-468`
- Modify: `src/codemie/service/codeminions/channel/outbox.py:41`
- Modify: `src/codemie/service/codeminions/sessions/messages.py:145-155`
- Test: `tests/codemie/service/codeminions/quota/test_background_quota_stop.py`
- Test: `tests/codemie/service/codeminions/sessions/test_stop_background.py`

- [ ] **Step 1:** Create tests for AC7/AC8/D4, EPMCDME-19131 AC6 foreground grace, silent monitor after `agent.turn_end` routing via `is_quiet=False` + `has_foreground_turn=False` to immediate `STOP_INTERRUPT`, member-cap isolation + `limit_scope` emitted in `session.status` payload on `-> STOPPED`, `stop_background=True` across all stop/Clear/retry/interrupt paths, bypassing `_abort_busy_limit_stop` when forced, and `limit_scope` clearing.
- [ ] **Step 2:** Run `pytest tests/codemie/service/codeminions/quota/test_background_quota_stop.py tests/codemie/service/codeminions/sessions/test_stop_background.py -v` -> FAIL.
- [ ] **Step 3:** Update `quota/policy.py:128-144`: `stop_policy(session, now, grace_s, quiet, has_foreground_turn)` waits for grace only when `STARTING` or `has_foreground_turn` is `True`; when `not quiet and not has_foreground_turn` (background work, pending deliveries, or background follow-up turns) it immediately returns `STOP_INTERRUPT`. Have `_exhausted_rows` (`enforcement.py:77-140`) return `"project"|"member"` scope into `repo.request_stop`. In `codeminions_session_repository.py`, store/clear `limit_scope` (`clear_limit_intent`, `end_step(..., WORK)`, `continue`) and forward `stop_background` in `_write_interrupt` (`:442-448`) and `retry_checkpoint` (`:1922-1975`). In `sessions/events.py:204-234` (`_stored_stop_reason` / `make_status_recorder`) and `sessions/user_kinds.py:304-357` (`_stopped_fields` / `status_event_for`), read `(stop_reason, limit_scope)` on `new_state == SessionState.STOPPED` and include `"limit_scope": limit_scope` in the `session.status` payload when `stop_reason == LIMIT_REASON`. In `service.py:920-995` (passing `has_foreground_turn` to `stop_policy`) and `snapshots.py:434-468`, pass `stop_background=True` on every `SnapshotReason.STOP` checkpoint/interrupt (`STOP_QUIET`, `STOP_INTERRUPT`, explicit `user`/`admin`) and bypass `_abort_busy_limit_stop` when forced. Add `"stop_background": True` to `OWED_INTERRUPT_PAYLOAD` (`outbox.py:41`) and `messages.py:150`.
- [ ] **Step 4:** Re-run Step 2 pytest -> PASS.

---

## Task 5: Declarative opener/entry model, Assistant-only history, and `turn_claim`

Test-first: yes — `test_host_event_opener_pairs_without_outbox_and_closes_lost`, `test_background_turn_reclaimed_by_backstop_and_excluded_from_foreground_pg`, `test_assistant_only_entry_materializes_repairs_and_bills_pg`, `test_background_turn_claims_idle_chat_and_warns_if_busy_pg`, `test_conversation_service_delete_edit_clear_assistant_only`.

**Files:**
- Modify: `src/codemie/rest_api/models/codeminions.py:94-101`
- Modify: `src/codemie/repository/codeminions_turn_boundaries.py:85-140,175-189,256-360,388-450`
- Modify: `src/codemie/repository/codeminions_session_repository.py:240-260`
- Modify: `src/codemie/service/codeminions_chat/history_pairs.py:88,181-188,280-335`
- Modify: `src/codemie/service/codeminions_chat/history_repair.py:209-216`
- Modify: `src/codemie/service/codeminions_chat/codeminion_turn_materializer.py:140-205`
- Modify: `src/codemie/service/codeminions_chat/turn_end.py:345-359`
- Modify: `src/codemie/service/codeminions/channel/routing.py:80-165`
- Modify: `src/codemie/service/codeminions_chat/turn_claim.py:55-106`
- Modify: `src/codemie/service/codeminions_chat/registration.py:30-60`
- Modify: `src/codemie/service/conversation_service.py:2058-2078`
- Test: `tests/codemie/service/codeminions/test_event_kinds_alignment.py`
- Test: `tests/codemie/service/codeminions_chat/test_background_turn_boundaries.py`
- Test: `tests/codemie/service/codeminions_chat/test_background_history_pairs_pg.py`
- Test: `tests/codemie/service/codeminions_chat/test_background_turn_claim_pg.py`
- Test: `tests/codemie/service/test_conversation_service_assistant_only.py`

- [ ] **Step 1:** Create tests for `OpenerSpec` pairing without outbox, `CloseReason.LOST` on generation advance, 4× backstop reclamation on unclosed `background.turn.started` + `has_foreground_turn` excluding `host_event` openers, stopped-turn billing, Assistant-only `history_pairs`/`history_repair`/`_start`/`_turn_started_at`, `turn_claim` interleaving, `conversation_service` delete/clear/edit, and `test_event_kinds_alignment.py` opener/turn SQL index parity + `client_outbox`-scoped `turn_input_kinds`.
- [ ] **Step 2:** Run `pytest tests/codemie/service/codeminions/test_event_kinds_alignment.py tests/codemie/service/codeminions_chat/test_background_turn_boundaries.py tests/codemie/service/codeminions_chat/test_background_history_pairs_pg.py tests/codemie/service/codeminions_chat/test_background_turn_claim_pg.py tests/codemie/service/test_conversation_service_assistant_only.py -v` -> FAIL.
- [ ] **Step 3:** Add declarative `OpenerSpec(origin, expected_roles, close_on_generation_advance, queues_behind_open_turn)` + `EventMarker.delivery_id` in `codeminions_turn_boundaries.py`; keep `PAIRED_INPUT_KINDS` client-only, put `BACKGROUND_TURN_STARTED` only in `ENTRY_OPENING_KINDS`, `BACKGROUND_TURN_ENDED` only in `TURN_BOUNDARY_KINDS`, and both `BACKGROUND_TURN_{STARTED,ENDED}` in `OPENER_RULE_KINDS` and `_RULE_KINDS`, admit `source=="agent"` in `openers_of`, skip outbox lookup and auto-close `LOST` on generation advance in `read_pairing`. Update `SESSION_EVENT_TURN_KINDS_SQL` (adding `BACKGROUND_TURN_ENDED` only) and `SESSION_EVENT_OPENER_KINDS_SQL` (adding `BACKGROUND_TURN_{STARTED,ENDED}`) (`models/codeminions.py:94-101`) and `test_event_kinds_alignment.py` (`client_outbox` `turn_input_kinds`, `host_event` opener nesting). Refine `has_foreground_turn` (`codeminions_session_repository.py`) to filter `read_pairing(db, session_id).open` by `OpenerSpec.origin == "client_outbox"`. Wire `OpenerSpec`/`expected_roles(kind)` into `history_pairs.py`, `history_repair.py`, `codeminion_turn_materializer.py:_start`, and `turn_end.py:_turn_started_at` (Assistant `date` fallback). Add `set_background_turn_claimer` (`routing.py`), best-effort `claim_for_background` (`turn_claim.py`, warns on `TurnRunning`), and wire in `registration.py`. Fix `conversation_service.py:2058-2078` (`update_conversation_ai_message`) for Assistant-only entries.
- [ ] **Step 4:** Re-run Step 2 pytest -> PASS.

---

## Task 6: Unified frame-home resolver, projection, live closure, and UI fixtures

Test-first: yes — `test_background_projection_outcomes_redaction_neutralise`, `test_frame_last_preserves_running_background_and_ancestors`, `test_paginated_history_post_window_and_terminal_closure_pg`, `test_live_feed_relocation_terminal_status_detail`, `test_gateway_summary_preserves_process_attribution`.

**Files:**
- Create: `src/codemie/service/codeminions_chat/frame_home.py`
- Modify: `src/codemie/service/codeminions_chat/entry_frames.py:34-93`
- Modify: `src/codemie/service/codeminions_chat/feed_minion_source.py:132-245,315-340`
- Modify: `src/codemie/service/conversation/feed_sources.py:95-108`
- Modify: `src/codemie/service/codeminions_chat/chat_projection.py:424-498,553-595,714-730,1005-1028,1178-1298`
- Modify: `src/codemie/service/codeminions_chat/frame_fold.py:68-145`
- Modify: `src/codemie/service/codeminions_chat/codeminion_turn_materializer.py:345-410,520-570`
- Modify: `tests/codemie/service/codeminions_chat/fixtures/live_page_frames.json`
- Test: `tests/codemie/service/codeminions_chat/test_background_projection.py`
- Test: `tests/codemie/service/codeminions_chat/test_background_materializer_pg.py`
- Test: `tests/codemie/service/codeminions_chat/test_background_feed_source.py`
- Test: `tests/codemie/service/codeminions/test_gateway_summary.py`

- [ ] **Step 1:** Create tests for `background.*` projection/outcomes/redaction/`_neutralise` (including structured `deliveries: [{delivery_id, task_id, task_kind, event_id?}]` in `metadata.background_delivery` and optional `stop_reason` in `metadata.background_task`), `frame.last` + non-background `tool_call_update` preservation, collapsed ancestors, paginated post-window + terminal-ordinal closure, live `history_ref=None` terminal `session.status`, `detail.{active_background_tasks, stop_reason, limit_scope}`, `_stopped_note` project vs member copy from `session.status.limit_scope`, and intact `process.*` `gateway.summary`.
- [ ] **Step 2:** Run `pytest tests/codemie/service/codeminions_chat/test_background_projection.py tests/codemie/service/codeminions_chat/test_background_materializer_pg.py tests/codemie/service/codeminions_chat/test_background_feed_source.py tests/codemie/service/codeminions/test_gateway_summary.py -v` -> FAIL.
- [ ] **Step 3:** Create shared `frame_home.py` for `entry_frames.py` and `feed_minion_source.py` (`tool_call_id`, nested subagent `ancestor_tool_call_ids`/`parentToolUseId` chains, `background.task.started` ordinals for `agent:bg:<task_id>`). Update `chat_projection.py`: retire `process.*` projection, project `background.task.*` (validated `agent:<tool_call_id>` with no `:` and ordinal `< event.seq`, else `agent:bg:<task_id>`, nested via `parent_tool_call_id`/`ancestor_tool_call_ids`, `redact_text` on `label`/`summary`/`error`, 4 outcomes + unknown fallback, allow-listing optional `stop_reason` in `metadata.background_task`) and `background.turn.started` (`agent:bg-turn:<delivery_id>`, `in_progress=False`, allow-listing structured `deliveries: [{delivery_id, task_id, task_kind, event_id?}]` in `metadata.background_delivery`), keep `aborted`/`interrupted` gateway-only in `_neutralise`, project `content` + `rawOutput` in `_tool_call_update`, and render project vs member copy in `_stopped_note` from `payload.get("limit_scope")`. Update `frame_fold.py` (`frame.last` and non-background `tool_call_update` leave `background_task.state=="running"` open). Update `codeminion_turn_materializer.py` (`_read` bounded post-window `background.task.ended` query + terminal-ordinal `STOPPED`/`FAILED` closing without mis-closing continued sessions; `persisted_thoughts` retains active thoughts/ancestors). Update `feed_sources.py:100` (`history_ref: dict[str, str] | None = None`) and `feed_minion_source.py` (live terminal `session.status` with `history_ref=None` + `metadata.session_terminal=True` + `aborted=True`, `detail.{active_background_tasks, stop_reason, limit_scope}`). Expand `fixtures/live_page_frames.json` with shared UI cases (running across `frame.last`, non-background `tool_call_update`, all outcomes + `stop_reason`, `metadata.background_delivery` `deliveries[]`, continuing monitor, nested relocation, terminal closure).
- [ ] **Step 4:** Re-run Step 2 pytest and `pytest tests/codemie/service/codeminions_chat/test_frame_fold*.py -v` -> PASS.
