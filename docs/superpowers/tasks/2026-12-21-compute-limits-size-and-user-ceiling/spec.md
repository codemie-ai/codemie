# Spec: CodeMinions compute limits, follow-up (size at read time, per-user ceiling on every activation, refusal contract)

Delta on EPMCDME-19131 (MR !5179, same branch). Backend only, released together with UI and runtime. No shims, no fallbacks, no rollout-order handling. Migration `d4f1a8c6b329` was never released and is edited in place. Facts about current code come from `technical-analysis.md` and `arch-review/arch-review.local.json`.

## Goal

1. Usage is stored as raw seconds per size; multipliers are applied when reading, so a later size dictionary reprices stored usage of the month being read without a backfill.
2. The per-user ceiling is enforced by the admission gate on every activation that takes a slot, not only in the chat start.
3. Refusals and the limit stop state expose a strict contract the UI relies on.

## Behavior

**Size dictionary** (`quota/policy.py`). One entry, `standard`: compute coefficient 1, concurrency weight 1, plus `DEFAULT_SIZE = "standard"`. One function returns the factors of a size; nothing else reads the dictionary. `SIZE_COEFFICIENT` and `CONCURRENCY_WEIGHT` constants are replaced by it. For a size missing from the dictionary it raises; a size is removed only after its rows are migrated. No table, picker or other sizes.

**Storage.** `codeminions_compute_usage.size` and `codeminions_sessions.size`, both NOT NULL. Usage unique key becomes (project, user_id, month_start, size) in every place that repeats it (model, migration, `add_usage` conflict target). The migration adds `sessions.size` with a temporary default `standard` that sets all existing rows, then drops the default; no permanent default on either table. Every writer sets size explicitly: `insert_session` sets `DEFAULT_SIZE` on the row before `admit` runs; the transition candidate select adds the stored size, so wake, continue and restore weigh a session by its own size (`Admittee` carries `size`). `accrual._add_run` writes plain seconds under the session's size; `accrue` reads the session's size.

**One usage reader** in its own module `quota/usage.py`: seconds x compute coefficient per (project, user) for a month, optional project filter. `admission._usage_per_member`, `enforcement._refusal_in`, `enforcement.exhausted_session_ids` and `warning.warn_quota` use it and keep no usage query; admission, enforcement and warning do not import each other. Month handling is done once, inside it.

**Gate counts weight, not rows.** One weighted held-slots query in `admission.py`, with optional project and user filters, serves the project, member and user counts: slot-holding sessions (`holds_slot`) summed by concurrency weight, grouped by user and size. `_holds_its_slot` calls `policy.holds_slot`. `transition`'s state-only pre-filter stays, with a comment saying why. A candidate counts with its own size weight.

**Gate order** (every step before the project lock is per user):
1. Take the per-user advisory lock (own key namespace `USER_LOCK_NS`, one `_lock_user` sharing the timeout code). Lock order everywhere (admission and transition docstrings updated): user, project, session row.
2. Own-slot check: if the stored row already holds its slot (`holds_slot`: slot-holding state or open binding), return. A stopped session with an open binding is inside the gate and returns here. A new row (start) is not stored and falls through.
3. Per-user ceiling: refuse with `TooManySessions` (reason `user_session_ceiling`) when held weight across all projects plus the candidate's weight exceeds `CODEMINIONS_USER_LIVE_MAX`.
4. If the session has no project, return (project and member limits skipped).
5. Project lock, then the existing checks in the existing order (project concurrency, member concurrency, project quota, member quota).

The gate runs where it does today: start (insert), wake, continue, restore from suspended/failed. Recovery and restore-from-work never reach it (state already slot-holding in `transition`'s pre-filter).

**Chat start and non-chat starts.** The `count_live` check in `user_sessions._admit_start` is removed. `insert_session` has one caller, shared by chat and non-chat starts, so every start is now under the ceiling (intended; before, only the chat start was). The refusal now comes after the given-chat 404/422 checks and after the chat is created. The chat start discards the chat on refusal; the discard logs and swallows its own failure, so the refusal is never masked. No pre-check is added (one enforcement point).

**Refusal contract** (strict, no fallbacks; agreed with the UI). Reasons are exactly `project_concurrency_limit`, `member_concurrency_limit`, `project_monthly_quota`, `member_monthly_quota`, `user_session_ceiling` (replaces `too_many_sessions`). All five are HTTP 422 with `details.reason` (was 429); `http_errors.py` mapping updated. `AdmissionBusy` stays 503, reason `admission_busy`. The class `TooManySessions` is kept; only the reason text is fixed. No limit scope field.

**Limit stop state.** `conversation_state` `sources.codeminion.detail.stop_reason == "limit"` already flows through `view.stop_reason`; `continue_until` stays optional. New `detail.answer_saved` boolean, present only when `stop_reason` is `"limit"`: true when an unapplied pending answer is stored for the session, else false; absent for other stop reasons. Needs a `UserSessionView` field, `feed_minion_source._state_detail`, and a pending-answers presence query.

## Acceptance criteria

- AC1: Wake, continue and restore-from-suspended/failed are refused with `user_session_ceiling` when the user's held weight plus the candidate's would exceed the max, across projects.
- AC2: Start is refused the same way, by any start caller, leaves no chat, and returns 422 with `details.reason = user_session_ceiling`.
- AC3: A session with no project is refused by the per-user ceiling and is not subject to project or member limits.
- AC4: Recovery and restore-from-work are never refused by the ceiling; a stopped session with an open binding, continued while the user is at the max, is admitted at gate step 2.
- AC5: Accrual writes unmultiplied seconds into the row keyed by the session's size; two sizes give two rows for one user and month.
- AC6: Changing the dictionary's coefficient changes usage seen by admission, `turn_refusal`, `exhausted_session_ids` and `warn_quota` for already-stored rows, with no data change.
- AC7: Changing the dictionary's concurrency weight changes the slot count seen by the gate (project, member and user limits).
- AC8: A size missing from the dictionary raises from the factors function.
- AC9: With the single entry, existing refusal outcomes are unchanged except the ceiling's wider reach (AC1, AC2, AC3) and the contract (AC11).
- AC10: Migration `d4f1a8c6b329` creates the usage table with `size` in the unique key and adds `sessions.size` set to `standard` for all existing rows, default dropped; no second migration.
- AC11: The five refusal reasons have exactly the names above and return 422 with `details.reason`; `AdmissionBusy` is 503 `admission_busy`; `too_many_sessions` and 429 no longer appear.
- AC12: A failing chat discard on a ceiling refusal still returns the `user_session_ceiling` refusal.
- AC13: With `stop_reason == "limit"`, `detail.answer_saved` is true when an unapplied pending answer exists for the session, false when none.
- AC14: For any other stop reason, `answer_saved` is absent; `continue_until` stays optional; no limit scope field is returned.
- AC15: Tests updated for every touched path, including AC6, AC7 and AC8 cases (patching the factors function), the cross-project ceiling, the project-less ceiling, stopped-with-binding at max, the non-chat start refusal, and the answer_saved cases.

## Non-goals

- No size table, size picker, request parameter, or additional sizes.
- No backward-compat shims, fallbacks, rollout-order handling or usage backfill.
- No second migration; databases already at `d4f1a8c6b329` are not repaired.
- No change to thresholds, the project/member check order, or the `CODEMINIONS_USER_LIVE_MAX` default.
- No ceiling check on activations that add no slot (recovery, restore-from-work).
- No pre-check in the chat start.

## Decisions

- Per-user ceiling lives in the gate over the chat-start `count_live` check: one enforcement point for all activation paths.
- Ceiling counts `holds_slot` sessions over the old `count_live` set: suspended sessions stop counting, stopped-with-open-binding start counting. `count_live`, its service wrapper and its test are removed.
- Ceiling is checked after the own-slot check and before the project-less return, over checking it first: a session that already owns its slot is never refused, and project-less sessions are still covered.
- A PostgreSQL advisory lock per user, in its own namespace, taken before the project lock (order user, project, session row), over relying on the project lock: the ceiling spans projects.
- Recovery and restore-from-work stay outside the gate over gating them: they already hold a slot. Stopped-with-open-binding is inside the gate and returns at the own-slot check.
- Refusal reason renamed to `user_session_ceiling`, class `TooManySessions` kept, over a new class or the old reason: the fixed contract agreed with the UI.
- All five refusals map to HTTP 422 over the previous 429: the fixed contract agreed with the UI.
- All starts, chat or not, are under the ceiling, with the chat discard logging and swallowing its own failure, over a chat-only pre-check.
- New sessions take `DEFAULT_SIZE` from policy, set in `insert_session` before admit, over a request parameter: no picker now.
- Size columns NOT NULL with the migration default dropped after backfill, over a permanent default: a writer that forgets size fails loudly.
- Factors function raises on an unknown size over a fallback: no fallbacks.
- One usage reader in `quota/usage.py` with an optional project filter, over separate per-project and global readers.
- One weighted held-slots query for project, member and user counts over separate counts.
- Refusal test is "held weight + candidate weight > max" over ">= max" on row counts: identical at weight 1.
- `answer_saved` only on the limit stop reason over always present: the agreed contract.

## Risks

- Databases already stamped at `d4f1a8c6b329` keep the old schema and fail at runtime in accrual and session insert; they need a downgrade and re-upgrade (deployment note for the report).
- The ceiling set change alters who is refused vs today (suspended no longer counts, stopped-with-binding does).
- Two sequential lock timeouts (user, then project) under contention against the request budget: not verified.
- The ceiling query by `user_id` across projects: run EXPLAIN against a realistic row count at plan time and add an index on `codeminions_sessions(user_id)` if needed.
- Not verified: whether chat creation has side effects beyond a row that the discard does not undo; who else calls sessions start and as which user.
- The setting and refusal message say sessions but count weight; revisit when sizes arrive.
