# CodeMinions compute limits (EPMCDME-19131), backend

One spec for the whole backend scope; implemented as in-order commits. Evidence: `technical-analysis.md` (cited as TA).

## Goal

Limit CodeMinions per project and per member (member = `user_id` within `project`) by concurrent sandboxes and by monthly compute. Refuse activations over a limit, stop running sessions at the monthly cap with stop reason `limit`, warn at 80%, and keep answers to pending questions while stopped.

## Behaviour

**Policy constants (D5).** One new module `service/codeminions/quota/policy.py` holds: project concurrency 10, member concurrency 3, project monthly compute 1000 h, member monthly compute 200 h, warning ratio 0.8, size coefficient 1, concurrency weight 1. Each value is marked `TO-BE-CONFIRMED` (placeholders, one-line edit each). Not env-configurable.

**Slot (AC1, AC8).** One predicate, `holds_slot(state, binding_open)`, is true in starting, work, suspending, resuming and stopping, and whenever the binding is open (`ended_at` null). Admission counting, cursor start and cursor clear all use it. A stopped or failed session with an unconfirmed delete (TA: `OutcomeUnknown` keeps the binding open) keeps its slot and keeps accruing until cleanup confirms the resource is absent; its cursor clears when the binding ends. Pending or uncertain allocations count; they are never a reason to admit above a threshold. Suspended sessions with an ended binding hold none.

**Admission gate (AC1, AC5).** Decided once at the repository transition seam, not in callers. `repo.transition` (`codeminions_session_repository.py:1089`) opens and commits its own session, so for edges into starting or resuming it takes `pg_advisory_xact_lock(key1, key2)` on that same db (key1 fixed namespace, key2 hash of project; blocking, under `SET LOCAL lock_timeout`), counts slots for the project and the member and reads this month's usage on that same db, and raises a refusal before commit. `LeaderLockContext` is not reused (non-blocking, session-level, own connection). Lock order: project lock, then the session row. The lock is a no-op on SQLite. The gate is an optional callable injected into `transition` from `quota/admission.py`, so every activation path (start, wake, continue, restore, lost-actor replace) is covered, including future ones. A refusal rolls back and leaves session state unchanged; it names the limit: `project_concurrency`, `member_concurrency`, `project_quota` or `member_quota` (HTTP 429, mapped in `http_errors.py`). A lock timeout is a retryable 503 (`AdmissionBusy`), not a quota refusal. A session that already holds its slot (recovery replace of a live session) is not re-admitted. A member cap leaves other members eligible. Sessions with no `project` skip project and member checks.

**Per-user ceiling (D7).** `CODEMINIONS_USER_LIVE_MAX` / `TooManySessions` (`user_sessions.py:296-311`) stays as is: start only, own reason `too_many_sessions`. It counts existing sessions (`count_live`, `repository:514`), not sandboxes. Known gap, open question to the requester: continue and wake are not checked by it, and sessions with no project are unlimited there.

**Accrual (AC2, AC3).** New table `codeminions_compute_usage` (project, user_id, month_start UTC, seconds; unique on the three keys). New column `codeminions_sessions.usage_cursor` (timestamptz, null when `holds_slot` is false). A single function `accrue(db, session_id, now)` is the only cursor writer. It runs in `_after_transition` (`:1142`) on the transition's own db, so the final accrual at release commits with the state change, and from reconcile each pass. It adds seconds from the cursor to now, split at UTC month boundaries, to the project and member rows, and advances the cursor with a guarded `UPDATE ... WHERE usage_cursor = :old`. A duplicate lifecycle update or a reconcile after restart finds the cursor already advanced and adds nothing. Each project's rows are separate. Sessions running at rollout get cursor = migration time, count for concurrency at once, accrue from then, and may exceed thresholds until capacity frees (D6).

**Warning (AC4).** New backend event kind `quota.warning` (in `event_kinds.py`), appended with `append_backend_event` to each affected owner's active sessions when usage crosses 80% and is below the cap. Project scope: owners with active sessions in the project. Member scope: that member. New table `codeminions_quota_notices` (recipient user_id, scope kind, scope key, month; unique) is inserted in the same transaction, so a recipient gets one notice per scope and month. `chat_projection.platform_note` renders it as a system text naming the scope. It stays in chat history on reopen (D7).

**Limit stop (AC6, AC7).** Each reconcile pass, after accrual, finds sessions in an exhausted scope (project cap: all project sessions). Message and turn admission refuse new agent turns for them with a `*_quota` refusal. A session mid-turn gets a stop intent through the existing `request_stop` / `honour_stop_intent` path (reason `limit`). An idle or waiting-for-input session stops at once (D8). The stop is an option of the existing stop snapshot step (plan time: check that `_stop_from_work` does not send `session.stop` first). It sends `session.checkpoint`, retries on busy (`QUIESCE_TIMEOUT`) with backoff, waits `checkpoint.done`, releases the sandbox, records `stop_reason='limit'`. Each attempt is bounded by `CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S`. While attempts keep failing, the failure is logged, the session stays refusing new turns and keeps its slot, and the next reconcile pass retries; the sandbox is not released without a checkpoint. `limit` flows through `stop_tags._retained` unchanged like any other reason. `platform_note` shows a quota text for `limit`. Continue after a new UTC month uses the ordinary continue path; the gate above is the only quota check (AC7).

**Answer while stopped (AC9, D8, D9).** New table `codeminions_pending_answers` (session_id, question_id, question_text, answer, created_at, applied_at; unique on session_id + question_id), a holding area only. The endpoint accepts only `question_id` and `answer`. Question text and kind come from the session's server-side events; unknown or closed ids and approval-kind questions are rejected at store time (one test per rejection). Ordinary access checks apply first, and no sandbox starts. A repeated submission is an upsert no-op. On continue, after restore, one transaction sets `applied_at` with a guarded `UPDATE ... WHERE applied_at IS NULL` and writes the answer through `record_user_input_in` plus its outbox row, as `session.input` carrying the question text and the answer (the old question id is unknown after restore). A crash rolls the whole claim back, so the answer is retried, never lost or applied twice. If the stored question text is missing, it is rebuilt from conversation context (D9). Protected-action approvals are never stored or replayed: they need a fresh approval under ordinary authorization. Clear on a limit-stopped session stays possible (EPMCDME-19144 `session.reset`) and deletes that session's pending answers.

**Migration.** One additive Alembic revision, `down_revision = 5b8e3a7c9d14`, creating the three tables and `usage_cursor` and backfilling cursor = now for sessions with `holds_slot`. Old code ignores the column. Follow the base migration's lock-timeout rule.

**Localization.** New code lives under `service/codeminions/quota/` and a repository module. Hooks in shared files stay small: the `transition` / `_after_transition` seam, `refusals.py`, `http_errors.py`, `event_kinds.py`, `chat_projection.py`, `reconcile.py` and one call from the answer path. Rebase on EPMCDME-19144 is expected.

## Acceptance criteria

- AC1 (Slot, Admission gate, Per-user ceiling): concurrent activation via any start/wake/continue/recovery path: only requests fitting both project and member concurrency thresholds get capacity; refused member sees which limit reached; refusal preserves existing session state; installation-wide per-user safeguard still applies with its own refusal reason.
- AC2 (Accrual, Policy constants): only size coefficient 1; concurrency weight 1; monthly compute = running duration * coefficient; accrues once to owning project and once to owner within that project; inactive time zero; scopes isolated across projects.
- AC3 (Accrual): UTC calendar months; run across month boundary splits time per month; duplicate lifecycle update or reconcile after restart doesn't duplicate time.
- AC4 (Warning): crossing 80% warning before exhaustion -> affected owners with active sessions get a warning identifying scope via existing chat; visible on reopen; no duplicate for same recipient, scope, month.
- AC5 (Admission gate): usage reaches project cap or member cap -> new activations in exhausted scope refused with quota reason; member cap leaves other members eligible.
- AC6 (Limit stop): at cap, affected sessions accept no new agent turns; in-flight turn finishes then checkpoint+release sandbox with stop reason `limit`; idle or waiting-for-input session checkpoints and stops immediately; owners see why; project cap applies to all project sessions.
- AC7 (Limit stop): limit-stopped session can continue from checkpoint after new month if ordinary access, retention and quota checks pass.
- AC8 (Slot): on activation failure or release, when cleanup confirms resource absent, slot frees; pending/uncertain allocations can't admit above thresholds.
- AC9 (Answer while stopped): quota-stopped session with unanswered question: owner's answer stored durably against the question without starting a sandbox; on later resume continues with saved answer; repeated submission/restore doesn't apply twice; protected-action approval stays subject to ordinary authorization.

Tests (run on CI): `_pg` race on two connections against the real `transition` (AC1, AC5); 20 concurrent activations; month-boundary split; duplicate accrual; warning dedup; stop sequence with busy retry and a failing checkpoint; answer replay once, crash before commit, each store-time rejection; Clear dropping the answer.

## Non-goals

- Admin UI, overrides, dashboards.
- Queuing or auto-restart of refused sessions.
- Sandbox sizes other than coefficient 1.
- Changing `CODEMINIONS_USER_LIVE_MAX` semantics or extending it beyond start. `count_live` excludes stopped sessions, so continuing a stopped session skips the per-user ceiling; no-project sessions are unlimited on continue and wake. Known gap, for the requester to decide.
- Runtime repo changes; env-configurable thresholds.
- Replaying protected-action approvals.

## Decisions

- Slot = one `holds_slot` predicate (state or open binding) over `count_live` semantics, shared by counting and accrual: it matches AC8 and D6.
- Gate and accrual at the `transition` / `_after_transition` seam with a blocking `pg_advisory_xact_lock` on the transition's own db, over hooks in each activating caller or reusing `LeaderLockContext`: it is race-safe across replicas and covers future paths.
- Lock timeout answered as a retryable 503 over a quota refusal.
- Usage cursor on the session plus a usage table, written only by `accrue`, over deriving time from events.
- New `quota.warning` event kind over reusing `session.status`.
- A notices table for warning dedup over scanning events.
- Limit stop through stop intent, then checkpoint and release, over `service.stop`; on repeated checkpoint failure keep the slot, keep refusing turns and retry on reconcile, over releasing without a checkpoint.
- A pending-answers holding table, delivered through `record_user_input_in` plus outbox in the claim transaction, over `user.answer` events alone and over at-most-once claim-then-send.
- Question text and kind taken from server-side events, approval-kind rejected at store time, over trusting the client.
- Placeholder thresholds in a constants module, marked TO-BE-CONFIRMED (stand-in answer).
- Sessions with no project exempt from project and member limits (stand-in answer).
- Per-user ceiling stays start-only and unchanged (stand-in answer).
- Four refusal reason names over one generic reason: AC1 needs the member to see which limit was reached.

## Open items

- Confirm the four threshold values before rollout (D5).
- Requester: should the per-user ceiling also apply on continue and wake, and are no-project continues unlimited by choice? Who owns the follow-up?
- Overshoot past the cap is about running sessions times the reconcile interval; product owner to accept.
- Alembic `down_revision` collision with EPMCDME-19144: whichever merges second re-points.
