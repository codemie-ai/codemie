# Technical Research

**Task**: codeminions sandbox lifecycle admission quota
**Generated**: 2026-12-16
**Research path**: filesystem

---

## 1. Original Context

Story EPMCDME-19131 CodeMinions Compute Limits. Backend scope: project and per-member concurrency admission across start/continue/wake/recovery and across replicas (AC1, AC5, AC8); monthly compute accounting in UTC months with idempotent lifecycle updates (AC2, AC3); 80% warning via existing chat projection (AC4); enforcement and stop reason `limit` (AC6, AC7); durable answer to a pending question while stopped (AC9). Constants for four thresholds (project/member concurrency, project/member monthly compute) and warning threshold live in backend policy constants (D5). Preserve installation-wide per-user ceiling with its own refusal reason (D7). Alembic migration if needed.
AC1: concurrent activation via any start/wake/continue/recovery path: only requests fitting both project and member concurrency thresholds get capacity; refused member sees which limit reached; refusal preserves existing session state; installation-wide per-user safeguard still applies with its own refusal reason.
AC2: only sandbox size coefficient 1; concurrency weight 1; monthly compute usage = running duration * coefficient; accrues once to owning project and once to owner within that project; inactive time zero; scopes isolated across projects.
AC3: UTC calendar months; running across month boundary splits time; duplicate lifecycle update or reconcile after backend restart does not duplicate time.
AC4: crossing 80% warning before exhaustion -> affected owners with active sessions get warning identifying scope via existing chat; persists on reopen; no duplicate for same recipient, scope and month.
AC5: usage reaches project cap or member cap -> new activations in exhausted scope refused with quota reason; member cap leaves other members eligible.
AC6: at cap, affected sessions accept no new agent turns; in-flight turn finishes then checkpoint+release sandbox with stop reason `limit`; idle or waiting-for-user-input session checkpoints and stops immediately; owners see why; project cap applies to all project sessions.
AC7: session stopped for monthly quota can continue from checkpoint after new month if ordinary access, retention, and quota checks pass.
AC8: activation failure or release: when cleanup confirms resource absent, slot freed; pending/uncertain allocations can't be used to admit above thresholds.
AC9: quota-stopped session with unanswered question: owner's answer stored durably against the question without starting a sandbox; on later resume continues with saved answer; repeated submission/restore doesn't apply twice; protected-action approval remains subject to ordinary authorization.
Decisions: D6 sessions running at rollout count immediately for concurrency, accrue runtime from policy activation, continue over threshold until capacity frees. D8 waiting-for-input at exhaustion: checkpoint and stop immediately; persist later reply w/o sandbox activation. D9 reuse sleeping-question behavior, fall back to conversation context; fresh approval for protected actions.
Other constraints: another coordinator (EPMCDME-19144 chat parity) touches codeminions_chat/user_sessions.py, turn_sender.py, sessions/service.py, feed_minion_source.py, history_pairs.py and adds session.reset runtime message and reset_* columns/epoch/phase/lease on codeminions_sessions; keep Clear possible on a limit-stopped session and drop any stored answer on Clear.
Out of scope: admin UI, overrides, dashboards, queuing/auto-restart.

---

## 2. Codebase Findings

Python 3.x, FastAPI, SQLModel/SQLAlchemy on PostgreSQL (SQLite in some tests), Alembic in `src/external/alembic`. Code root `src/codemie/service/codeminions` (backend session engine) and `src/codemie/service/codeminions_chat` (chat bridge).

### Existing Implementations

**Purpose: cap how many sessions a user/project may hold (concurrency admission)**
- Installation-wide per-user ceiling: `configs/config.py:243` `CODEMINIONS_USER_LIVE_MAX = 3`; checked only in `CodeMinionUserSessions._admit_start` (`service/codeminions_chat/user_sessions.py:296-311`), raising `TooManySessions` (`sessions/refusals.py:101`, reason `too_many_sessions`, HTTP 429 via `codeminions_chat/http_errors.py:41`). Count = `CodeMinionsSessionRepository.count_live` (`repository/codeminions_session_repository.py:514`) = the user's sessions whose state is not `stopped`/`failed` (so `suspended`, `suspending`, `resuming`, `stopping` count; no sandbox-running distinction). Exposed via `CodeMinionsSessionService.count_live` (`sessions/service.py:321`). Consumers: only `_admit_start`. Check-then-insert, no lock or transaction around count and insert. Not applied on continue, wake/resume, restore or lost-actor replace.
- No project-level or per-member-within-project concurrency mechanism found (searched concurren*, ceiling, max_*, slots in service/codeminions*, repository/codeminions*, config).
- `CodeMinionsSession.project` (`rest_api/models/codeminions.py:251`, nullable text) and `user_id` (:212) are the owning project and member keys. `project` is nullable (admin-API sessions may have none; `assistant_id` null).
- Project enablement: `service/codeminions/projects.py` (`is_project_enabled`), `CodeMinionsProject` table (:469); checked by `_require_enabled` (`user_sessions.py:347`) at start and continue.

**Purpose: every path that activates a sandbox (all need admission)**
- Start: `CodeMinionsSessionService.start` (`sessions/service.py:327`) -> `_insert_session` -> `_launch` (:349, `port.create`, egress policy, `_record_actor`, `session.start`). `STARTING` state.
- Wake: `resume` / `_resume` (:529/:538), `suspended -> resuming -> work` via `repo.transition` and `_snapshots.resume_actor`. Triggered by user message/answer (`sessions/messages.py:223,243`) and `answer_after_sleep` (`codeminions_chat/user_sessions.py:370`).
- Continue: `continue_session` / `_continue` / `_continue_from_stop` (:620-678), `stopped -> resuming` then `_replace_from` (:761) -> `Replacer.replace` (`sessions/replace.py:170`).
- Restore (`restore`, :596) from work/suspended/failed; recovery: `SnapshotEngine.actor_lost` (`sessions/snapshots.py:877`; `sessions/lost.py:79`, `settle.py`) replaces a lost actor via `Replacer`; reconcile loop `reconcile.py` `_lost`, settle and `_idle` (suspends quiet sessions).
- All state moves go through one guarded SQL `UPDATE` with optimistic `version`: `repo.transition` (`repository/codeminions_session_repository.py:1089`, guards at :102; allowed edges `sessions/states.py:ALLOWED`). `begin_snapshot` (:1279) for checkpoint/suspend/stop steps.

**Purpose: stop reasons and refusals**
- Stop reason is a free text column `stop_reason` (`models/codeminions.py:225`), not an enum. Constants in `sessions/service.py:141-145`: `STOP_REASON_ADMIN="admin"`, `STOP_REASON_REVOKED="revoked"`, `STOP_REASON_USER="user"` (listed in `__all__` :127). Consumers: `service.stop` (:795, accepts any string), `wiring.py:117`, `codeminions_chat/wiring.py:77`, `user_sessions.py:453`, `routers/codeminions_admin_sessions.py:196`, `reconcile.py` revoked/deleted-chats steps, `sessions/stop_tags.py` and repo (:684-860) treat "failed with `stop_reason`" as a failed continue. `FailureReason` (separate enum, `failure_reason` column) used for `failed`.
- Stop intent: `stop_requested_reason` (:270), `repo.request_stop` (:1500), `honour_stop_intent` (`service.py:838`) run a stop after a live step ends. `stop` from `work` takes a stop snapshot (`_stop_from_work`, :882), from `suspended` reuses the suspend snapshot (`_stop_suspended`, :902).
- Typed refusals: `sessions/refusals.py` (class-level `reason`; `Busy`, `Stopped`, `NotStopped`, `RetentionOver` 410, `TooManySessions` 429, `ProjectNotEnabled` 403, `QuestionClosed`, ...); `refusal()` picks one for message/stop/continue; HTTP mapping `codeminions_chat/http_errors.py:33-41`. No quota refusal exists.

**Purpose: show lifecycle notices in chat (existing chat projection)**
- Backend-only `session.status` events are appended in the transition's transaction by `make_status_recorder` (`sessions/events.py:203`) using `status_event_for` (`sessions/user_kinds.py:286-322`; payload `status`, `reason`, `snapshot_time`, `continue_until`). Only `new != old` state changes emit. Kinds in `service/codeminions/event_kinds.py:45-48` (`USER_MESSAGE`, `USER_ANSWER`, `SESSION_STATUS`, `LLM_REFUSED`); mapped in `user_kinds.py:126,149`.
- Chat projection: `codeminions_chat/chat_projection.py:947` `_session_status` renders a system text frame only when `platform_note` (:981) returns text: `stopped` (special text only for reason `revoked`, else generic "The session stopped." + `continue_until`), `failed` (`FAILURE_MESSAGES`), `recovered`. Other statuses are shown by conversation state. `is_closing_status` (:976) closes the turn. Also materialised by `codeminions_chat/codeminion_turn_materializer.py:447` (reads `SESSION_STATUS`), and `llm.refused` budget frames (`_llm_refused`, :1102, `_budget_error_frame`). Warnings with no state change have no existing event path (`status_event_for` returns None when state unchanged); `append_backend_event` (`events.py:228`) / `append_user_event_in` (:176) append other backend events.

**Purpose: answer a question while the session sleeps**
- `codeminions_chat/sleep_answer.py` `answer_after_sleep`: resumes the session (if suspended), waits up to `CODEMINIONS_CHAT_WAKE_ANSWER_DEADLINE_S` for the host to re-report the question (`_question_state`, `user_sessions.py:388`), then `messages.send_answer`; otherwise sends `fallback` as a message. In-process guard `_WAKING` set (this process only). Entry: `turn_sender.py:470,475,531-573` (`session.asleep_question_id`, `_deliver_form_after_sleep`); asleep questions computed by `_asleep_questions` (`user_sessions.py:540`). Only `SUSPENDED` sessions resume here; for `stopped` the message path (`messages.py:23`) continues the session. Answers are stored as `user.answer` events via `record_user_input_in` (`events.py:287`) with an outbox row (`channel/outbox.py`, `CodeMinionsOutboxMessage`). `QuestionClosed` 409.
- Approvals: `service/codeminions/approvals.py`, `approval_notice.py`; `CodeMinionsApproval*` repo; `_close_pending_approvals(…, "stopped")` on stop (`service.py:858`).

**Purpose: run once per cluster / across replicas**
- Reconciler `sessions/reconcile.py` (every `CODEMINIONS_RECONCILE_INTERVAL_S`, steps listed in module docstring); per-session owner lease `CodeMinionsOwnerLease` (`models/codeminions.py:431`, `repository/codeminions_lease_repository.py`, `CODEMINIONS_OWNER_*`); optimistic `version` guards on all session writes; PostgreSQL advisory lock `utils/leader_lock.py` `LeaderLockContext` used by `codeminions_chat/conversation_lock.py` (per conversation; `NoConversationLock` on SQLite); `with_for_update`/`skip_locked` not found in codeminions code. Monitoring metric precedent `codeminions_orphans_observed` (`reconcile.py:76`).

**Other touched code**
- Models `rest_api/models/codeminions.py`: `SessionState` (:136: starting, work, suspending, suspended, resuming, stopping, stopped, failed), `CodeMinionsSession.state_since`, `updated_at`, `continue_until`, bindings (`CodeMinionsBinding`, `ended_at` = actor released), snapshot rows with states `taking/pending/uncertain/ready/failed`. Binding `ended_at` and `delete_actor` (`replace.py:107`, `service.py:1010`) are where "cleanup confirms resource absent" is decided; `OutcomeUnknown` leaves binding open for reconciliation (`service.py:349-377`, `reconcile.py` stopped/failed steps).
- Sandbox: `sandbox/port.py`, `sandbox/values.py`: no size/coefficient concept found (searched size/coefficient in sandbox).
- Migrations: `src/external/alembic/versions/8b1d5e6f2a90_codeminions_schema.py` (base schema; docstring lines 37-: single transaction, 5 s `lock_timeout`), `a9c4e7b2d5f1_add_workspace_file_sync.py`. Current single head: `5b8e3a7c9d14` (`..._workflow_recovery_candidates_index.py`).

### Decisions Already in the Code
- Convention: all session mutation is a version-guarded `UPDATE ... WHERE` (`repo.transition`, `begin_snapshot`), loss = `False`, caller raises `SessionConflict` (409). State-change events are written in the same transaction (`_record`).
- Convention: refusals are typed classes with class-level `reason` in `refusals.py`, mapped to HTTP in `http_errors.py`.
- Convention: stop reasons are plain strings stored as given; `stop` accepts any.
- Convention: tunables are `Config` fields (`CODEMINIONS_*`, `configs/config.py:196-260`) with comments. No separate "policy constants" module for CodeMinions found (searched `service/codeminions/*.py` for module-level constants: only per-module ones such as `MAX_START_BYTES`, `MAX_SCOPE_BYTES`).
- Existing ceiling counts non-ended sessions (including suspended), not running sandboxes; this differs from "concurrency weight 1" of running activations. Reason: none found.
- Sessions with an unconfirmed delete keep the binding open on the live actor (`service.py:652-656` comment, reconcile `_stopped` step), the existing "uncertain allocation" representation.
- Time data: `state_since` and `updated_at` exist; no per-interval running-time record, no usage table, no month bucket. Running intervals can only be derived from state transitions (and `session.status` events), which exist only as events/`state_since` (last transition), not a transition log table.
- Chat Stop with `after_step` records intent first, then runs after the step (`service.py:795-830`): the existing mechanism for "finish in-flight, then stop".

### Task Statements Checked Against the Code
- "installation-wide per-user ceiling" keeps `CODEMINIONS_USER_LIVE_MAX` / `TooManySessions` in place; consumer: `_admit_start` only (holds as installation-wide; applies to start only today, contradicts AC1's "still applies" on wake/continue only if read as every path).
- "Existing chat projection" for warnings: holds for stopped/failed notices via `session.status`; no warning-without-state-change kind exists (see Implementations).
- "Reuse sleeping-question behavior" (D9): holds for suspended sessions (`sleep_answer.py`); for `stopped` sessions the answer path starts a sandbox via continue/wake, so a no-sandbox store is not present.
- "Stop reason `limit`": no enum exists; free-text column accepts it. `platform_note` renders only `revoked` specially.
- "Clear" (EPMCDME-19144, reset_* columns, `session.reset`): not present in this tree (grep `reset_`, `Clear` in service/codeminions*: none). Unverified; depends on that coordinator's branch.
- "Sessions running at rollout count immediately" (D6): holds as derivable from state (`count_live` style query over existing rows).
- Sandbox size coefficient: only coefficient 1 and no size concept in code; holds trivially.

### Consumers of Changed Contracts
- `stop_reason` values: `service.py` `stop`/`_stop_*`, `stop_tags.py:_retained`, repo :684-860 (retention keyed on `stop_reason is not None`), admin view `SessionView.build` (`service.py:219-234`), `platform_note`, tests `test_stop_kind_guard.py`.
- `count_live` / `CODEMINIONS_USER_LIVE_MAX`: `user_sessions.py:299-303`, tests under `tests/codemie/service/codeminions_chat`.
- `status_event_for` / `session.status` payload: `events.py:212`, `chat_projection.platform_note`, `codeminion_turn_materializer.py:447`, `user_kinds.py`, `test_emitted_payloads.py`, `test_recovery_status.py`.
- `repo.transition` / `_transition_guards` callers: `service.py` (start, resume, continue, stop), `snapshots.py`, `settle.py`, `replace.py`, `lost.py`, reconcile.
- `refusals.refusal` and `http_errors` mapping: `user_sessions`, `messages.py`, `routers/codeminions_*`.
- `CodeMinionsSession` columns: shared with EPMCDME-19144 (reset_* additions); `models/codeminions.py` and a migration both edit the same table.

### Architecture and Layers Affected
Router/chat bridge (`codeminions_chat/user_sessions.py`, `turn_sender.py`, `chat_projection.py`), session service (`sessions/service.py`, `messages.py`, `replace.py`, `snapshots.py`, `reconcile.py`), repository (`codeminions_session_repository.py`), SQLModel models + Alembic, config.

### Integration Points
Sandbox port (`create/resume/delete`), outbox/host channel (`session.message`, `session.answer`, control messages), live-wake hub (`service/live_wake`), event store and feed (`feed_service`, `feed_minion_source`), monitoring service.

### Patterns and Conventions
Optimistic version-guarded updates; typed refusals; events appended in the same transaction; `asyncio.to_thread` around sync repo calls; Apache license header on every file; `# noqa` rationale comments.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` present: `data/repository-patterns.md`, `data/database-patterns.md`, `testing/testing-service-patterns.md`, `development/`, `architecture/` (not read in depth). No CodeMinions-specific guide found by listing.

### Architectural Decisions
Spec references embedded in docstrings ("spec v2 §5.2", "4g AC7", "AR3-1", "EPMCDME-17754"); the specs themselves are not in the repo. Alembic base revision docstring records the migration lock-timeout rule.

### Derived Conventions
See Patterns above.

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie/service/codeminions/` (`sessions/` with `test_refusals.py`, `test_reconcile*.py`, `test_lost.py`, `test_messages_user*.py`, `test_events_append*_pg.py`, `test_recovery_status.py`, `test_emitted_payloads.py`; `test_wiring*.py`, `test_projects.py`, `test_stop_kind_guard.py`), `tests/codemie/service/codeminions_chat/`, `tests/codemie/clients/codeminions_contract/`.

### Testing Framework and Patterns
pytest (`pytest.ini`), `_pg.py` variants for PostgreSQL-only behavior, conftest fakes for sandbox port (`sessions/test_fakes.py`, `minion_clock.py` clock fake, `provider_env.py`).

### Coverage Gaps
No tests for quota/usage (nothing exists); `count_live` ceiling covered in chat tests only for start; multi-replica concurrency is only testable on `_pg` tests.

---

## 5. Configuration and Environment

### Environment Variables
`CODEMINIONS_USER_LIVE_MAX` (3), `CODEMINIONS_RETENTION_S`, `CODEMINIONS_IDLE_S`, `CODEMINIONS_RECONCILE_INTERVAL_S`, `CODEMINIONS_CHAT_WAKE_ANSWER_DEADLINE_S`, `CODEMINIONS_CHAT_STOP_DEADLINE_S`, `CODEMINIONS_START_DEADLINE_S`, `CODEMINIONS_RESUME_DEADLINE_S`, `CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S`, `CODEMINIONS_OWNER_*` (all `configs/config.py:161-260`).

### Configuration Files
`configs/config.py` (Pydantic settings), `service/codeminions/feature.py` (feature gate `codeminions`), `service/customer_config_declarations.py` references codeminions.

### Feature Flags and Deployment Concerns
Feature `codeminions` (`feature.py`) gates the reconciler. Multi-replica deployment (`docker-compose.multipod.yml`, `deploy-templates`). Alembic runs in one transaction with 5 s `lock_timeout`.

---

## 6. Risk Indicators

- Existing per-user ceiling is check-then-insert in `_admit_start` with no lock; it also covers only start. Keeps `count_live` semantics (non-ended states) in place (Section 2, Existing Implementations).
- Activation paths are many (start, resume, continue, restore, actor_lost replace, reconcile) and converge on `repo.transition`; no single admission point exists today.
- Speculative: cross-replica admission atomicity would need a DB-level mechanism (advisory lock or guarded counting in the same transaction); existing precedents are `LeaderLockContext` and version-guarded UPDATEs.
- Speculative: usage accrual needs interval data; only `state_since` (last transition) and `session.status` events exist, no transition log.
- `status_event_for` emits nothing without a state change; the warning (AC4) has no existing event shape. `platform_note` has special text only for `revoked`.
- `stop_reason` non-null is used by retention and failed-continue detection (`stop_tags._retained`, repo :684-860): a new value flows through those unchanged.
- Sleep-answer path assumes `suspended`; the answer for a `stopped` session has no durable no-sandbox store today (D9 fallback is the message path).
- Conflicts with EPMCDME-19144 on `user_sessions.py`, `turn_sender.py`, `sessions/service.py`, `models/codeminions.py` and Alembic head (two migrations may collide on `down_revision`; current head `5b8e3a7c9d14`).
- Pending/uncertain: binding stays open with `OutcomeUnknown`, so AC8 depends on binding `ended_at` and `delete_actor` confirmation semantics.
- Project is nullable on sessions (admin-created): no project scope for those.

---

## 7. Summary for Complexity Assessment

The change spans the chat bridge (`user_sessions.py`, `turn_sender.py`, `chat_projection.py`), session engine (`service.py`, `messages.py`, `replace.py`, `snapshots.py`, `reconcile.py`), repository, SQLModel models and an Alembic migration. Existing code has only a start-only, non-atomic per-user ceiling (`CODEMINIONS_USER_LIVE_MAX`, `TooManySessions`); no project/member concurrency, no usage accounting, no month bucketing, no quota refusal, no `limit` stop reason, and no policy-constants module. All state moves go through `repo.transition` (version-guarded) and emit `session.status` in the same transaction, which is the one convergence point across activation paths.

Technically novel parts: multi-replica admission, idempotent UTC month usage accrual derived from lifecycle transitions, warning events without a state change, and a durable answer for a stopped session without a sandbox (existing sleep-answer path assumes `suspended` and a resumed host). Test posture: good fakes and `_pg` test conventions exist; no quota tests.

Key risks: many activation paths, no existing transition log, overlapping file/table edits with EPMCDME-19144 (including migration head), and the pending/uncertain release semantics tied to binding `ended_at`.

---

## 8. External References

None named by the task (EPMCDME-19144 is referenced as a concurrent coordinator; its changes are not in this tree).
