# CodeMinions Compute Limits (EPMCDME-19131) Implementation Plan

> **For agentic workers:** use superpowers:subagent-driven-development or superpowers:executing-plans. Steps use `- [ ]`.

**Goal:** Per-project and per-member concurrency and UTC-month compute limits for CodeMinions, with 80% warning, `limit` stop and a durable answer while stopped.

**Architecture:** New code under `src/codemie/service/codeminions/quota/` plus `repository/codeminions_quota_repository.py`. Shared files get small hooks only (EPMCDME-19144 rebase): the `repo.transition` / `insert_session` / `_after_transition` seam, `refusals.py`, `http_errors.py`, `event_kinds.py`, `chat_projection.py`, `reconcile.py`, `messages.py`, `turn_sender.py`. Spec: `spec.md`; research: `technical-analysis.md`.

**Conventions:** Commit per task using the repository's existing convention, in the order below (one plan, ordered commits, no slices). Apache header on new files. Implementers write the tests named per task but do not run the whole suite (CI does); `_pg` tests need PostgreSQL. All tests live under `tests/codemie/service/codeminions/quota/`.

## Acceptance criteria

- AC1: concurrent start/wake/continue/recovery admit only what fits project and member concurrency; refusal names the limit, leaves session state unchanged; `too_many_sessions` unchanged and separate.
- AC2/AC3: compute = running seconds x 1, accrued once to project and once to member, UTC-month split, no double count on duplicate update or restart, scopes isolated.
- AC4: one 80% warning per recipient, scope and month, in chat, visible on reopen.
- AC5: exhausted scope refuses new activations (`project_quota` / `member_quota`); other members stay eligible.
- AC6: at cap no new turns; in-flight turn ends, then checkpoint, release, `stop_reason='limit'`; idle or waiting stops at once; owner sees why.
- AC7: limit-stopped session continues after a new UTC month through ordinary continue.
- AC8: slot frees only when the binding has ended; pending/uncertain allocations never admit above a threshold.
- AC9: answer to a pending question stored without a sandbox, applied exactly once on continue; approvals never stored; Clear drops it.

## Plan-time checks resolved

- **Start is not a transition.** `CodeMinionsSessionService._insert_session` calls `repo.insert_session` (`codeminions_session_repository.py:896`), which inserts directly. The gate is also called inside that insert's transaction.
- **`Replacer.replace` / `_launch` need no gate.** Both run after an already-gated edge: `stopped|failed|suspended -> resuming` (`service.py:750`, `:568`) goes through `transition`; later `resuming -> work` (`replace.py:338`) and `-> failed` do not enter a slot. Lost-actor `work -> resuming` (`lost.py:136,181`) already holds a slot and is skipped by the gate.
- **`_stop_from_work` (`service.py:882`) does not send `session.stop` first.** It begins a checkpoint snapshot with `interrupt=True` (cancels the turn), and `session.stop` follows only after `checkpoint_done` (`snapshots.py:29-30`). The limit stop reuses it with `interrupt=False` (a one-line option). Runtime confirmed `session.checkpoint` treats a turn waiting only on a question as quiet (immediate checkpoint) and drains an in-flight turn, so `interrupt=False` is right for every limit stop.

## Task 1: Policy constants, schema, models

**Test-first:** yes — `test_policy.py`: `limits_for(project)` returns the four thresholds, `period_start(ts)` returns the UTC month start for a mid-month and a `23:59:59` last-day timestamp; `holds_slot` truth table (each state x binding_open).

**Files:**
- Create: `src/codemie/service/codeminions/quota/__init__.py`, `quota/policy.py`
- Create: `src/codemie/rest_api/models/codeminions_quota.py`
- Create: `src/external/alembic/versions/<rev>_codeminions_compute_limits.py`
- Modify: `src/codemie/rest_api/models/codeminions.py:212-270` (add `usage_cursor`)
- Test: `tests/codemie/service/codeminions/quota/test_policy.py`

- [ ] `policy.py`: constants (project concurrency 10, member 3, project compute 1000 h, member 200 h, `WARNING_RATIO=0.8`, `SIZE_COEFFICIENT=1`, `CONCURRENCY_WEIGHT=1`), each commented `TO-BE-CONFIRMED`; `limits_for(project) -> Limits` is the only reader; `period_start(ts)`; `holds_slot(state, binding_open)` true in starting/work/suspending/resuming/stopping or when `binding_open`.
- [ ] Models: `CodeMinionsComputeUsage` (project, user_id, month_start, seconds; unique on the three), `CodeMinionsQuotaNotice` (user_id, scope_kind, scope_key, month; unique), `CodeMinionsPendingAnswer` (session_id, question_id, question_text, answer, created_at, applied_at; unique session_id+question_id). Add nullable `usage_cursor` timestamptz to `CodeMinionsSession`.
- [ ] Migration: `down_revision = "5b8e3a7c9d14"`, additive, follows the base migration's 5 s `lock_timeout` rule, backfills `usage_cursor = now()` where state is starting/work/suspending/resuming/stopping or a binding has `ended_at IS NULL` (D6). Old code ignores the column; downgrade drops all four additions.

## Task 2: Accrual

**Test-first:** yes — `test_accrue.py`: 90 min run across a month end splits 60/30 per month; a second `accrue` with the same `now` adds 0; project A usage never touches project B; session with `holds_slot` false accrues nothing; cursor clears when the binding ends, including when it ends outside `transition` (reconcile pass picks it up by `usage_cursor IS NOT NULL`).

**Files:**
- Create: `quota/accrual.py`, `src/codemie/repository/codeminions_quota_repository.py`
- Modify: `src/codemie/repository/codeminions_session_repository.py:116-122` (`_after_transition` calls `accrue(db, session_id, now)`, sets or clears the cursor from `holds_slot`; also at the end of `insert_session`)
- Modify: `src/codemie/service/codeminions/sessions/reconcile.py:240-244` (new `quota` step selects sessions with `usage_cursor IS NOT NULL`, not by `holds_slot`, and calls `accrue` on each; a binding can end outside `transition`, so `accrue` clears the cursor when `holds_slot` is now false)
- Test: `tests/codemie/service/codeminions/quota/test_accrue.py`

- [ ] `accrue(db, session_id, now)` is the only cursor writer: add `now - cursor` seconds, split at `period_start` boundaries, via upsert to the project row and the (project, user) row; advance with `UPDATE ... WHERE usage_cursor = :old` so a duplicate or post-restart pass finds it moved. When `holds_slot` is now false, it adds the final seconds and sets the cursor to null in the same guarded update. Sessions with no project accrue nothing.

## Task 3: Admission at the transition seam

**Test-first:** yes — `test_admission_pg.py`: two connections race for the last project slot, exactly one wins; 20 concurrent activations never exceed the cap; refusal leaves state and version unchanged; member cap leaves another member admitted; open binding on a stopped session keeps its slot; lock timeout gives `AdmissionBusy`; two projects with different names take different lock keys and the same name always the same key. `test_refusals.py` gains the four reasons.

**Files:**
- Create: `quota/admission.py`
- Modify: `codeminions_session_repository.py:1089-1144` (`transition` and `insert_session:896-960` take an optional `admit` callable run on the same `db` before commit; `transition` skips it unless `to == RESUMING` from a state where `holds_slot` is false)
- Modify: `src/codemie/service/codeminions/sessions/refusals.py` (`ProjectConcurrency`, `MemberConcurrency`, `ProjectQuota`, `MemberQuota`, `AdmissionBusy`)
- Modify: `src/codemie/service/codeminions_chat/http_errors.py:33-41` (429 for the four, 503 for busy)
- Modify: `codeminions/runtime.py` or the wiring that builds the repository (inject `admission.gate`)
- Test: `tests/codemie/service/codeminions/quota/test_admission_pg.py`, `tests/codemie/service/codeminions/sessions/test_refusals.py`

- [ ] `gate(db, session, now)`: on PostgreSQL `SET LOCAL lock_timeout`, `pg_advisory_xact_lock(key1, key2)` with key2 a stable 32-bit hash (SQL `hashtext(:project)`, or `zlib.crc32` cast to signed int4), never Python `hash()` (salted per process, so replicas would disagree). No-op on SQLite; `LeaderLockContext` not reused; lock order is project then session row. Count slots per project and per member with `holds_slot`; read this month's usage; raise the matching refusal (concurrency first, then quota). No project: skip. `CODEMINIONS_USER_LIVE_MAX` / `TooManySessions` stays untouched in `_admit_start`, start only (pending requester answer).

## Task 4: Warning at 80%

**Test-first:** yes — `test_warning.py`: crossing 80% below cap appends one `quota.warning` per recipient's active session; repeat pass adds none (notice unique); next month warns again; member scope warns only that member; text names the scope on reopen.

**Files:**
- Create: `quota/warning.py`
- Modify: `service/codeminions/event_kinds.py:45-48`, `codeminions_chat/chat_projection.py:947-1000` (`platform_note` renders `quota.warning`; also `codeminion_turn_materializer.py:447` if it filters kinds)
- Modify: `reconcile.py` (call after accrual in the `quota` step)
- Test: `tests/codemie/service/codeminions/quota/test_warning.py`

- [ ] Insert the notice row and `append_backend_event` (`events.py:228`) in one transaction; skip the event if the insert hits the unique key.

## Task 5: Limit enforcement and stop

**Test-first:** yes — `test_limit_stop.py`: idle and waiting sessions stop at once with `stop_reason='limit'`; mid-turn session refuses new turns and stops after the turn ends with no `session.interrupt`; busy checkpoint retries; failing checkpoint keeps slot and turn refusal and retries next pass; `_retained` treats `limit` like other reasons; continue after month rollover succeeds.

**Files:**
- Create: `quota/enforcement.py`
- Modify: `sessions/service.py:882-897` (`_stop_from_work` passes `interrupt = stop_reason != "limit"`; `session.stop` is never sent first, it follows `checkpoint_done`. Runtime confirmed `session.checkpoint` treats a turn waiting only on a question as quiet, so it checkpoints at once, and drains an in-flight turn, so `interrupt=False` is right for every limit stop), `service.py:141-145` (`STOP_REASON_LIMIT = "limit"`), `__all__`
- Modify: `sessions/messages.py` (one call to `enforcement.turn_refusal(session)` before accepting a turn), `reconcile.py` (stop step), `chat_projection.platform_note` (quota text for `limit`)
- Test: `tests/codemie/service/codeminions/quota/test_limit_stop.py`

- [ ] Reconcile step after accrual: for sessions in an exhausted scope (project cap covers all project sessions), `request_stop(id, "limit")`; sessions whose turn ended or that wait on a question go straight to `honour_stop_intent`; others wait for the next pass. Each attempt is bounded by `CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S`; failure is logged only.

## Task 6: Durable answer while stopped

**Test-first:** yes — `test_pending_answer.py`: an answer to a `limit`-stopped session with an open question is stored and `continue_` is not called (no sandbox); repeat submission is a no-op; unknown id, closed id and approval-kind each rejected; continue applies once through `record_user_input_in` plus outbox; crash before commit leaves `applied_at` null and the answer retried; Clear deletes the row.

**Files:**
- Create: `quota/pending_answers.py`
- Modify: `codeminions_chat/turn_sender.py:~456` (the `STOPPED` branch, which today calls `continue_`: when `stop_reason == 'limit'` and the session has an open or asleep question, call `pending_answers.store` instead of `continue_`; `answer_after_sleep` is never reached for a stopped session)
- Modify: `sessions/service.py:620-678` (after restore in `_continue_from_stop`, call `pending_answers.apply(db, session_id)`)
- Test: `tests/codemie/service/codeminions/quota/test_pending_answer.py`

- [ ] `store` takes `question_id` and `answer` only, reads question text and kind from the session's events after ordinary access checks. `apply` sets `applied_at` with `UPDATE ... WHERE applied_at IS NULL` and writes `session.input` (question text plus answer; rebuilt from conversation context if missing) in the same transaction. Provide `drop(session_id)` for EPMCDME-19144's Clear to call.

## Negative-constraint pass

negative-constraints: honored. No admin UI/overrides/dashboards/queuing (none planned). Per-user ceiling not extended (Task 3 leaves `_admit_start` alone). No sizes other than coefficient 1 (Task 1). No env-configurable thresholds (Task 1 constants only). No runtime repo change. No approval replay (Task 6 rejects approval-kind). Stop never releases without a checkpoint (Task 5). `LeaderLockContext` not reused (Task 3).
