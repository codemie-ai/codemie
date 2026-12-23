# CodeMinions Compute Limits Follow-up Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Store raw seconds per size and apply multipliers at read time; enforce the per-user ceiling in the admission gate on every activation; fix the refusal and limit-stop contract.

**Architecture:** Delta on the existing branch (spec.md is the source of truth). Tasks are ordered by dependency: size foundation, one usage reader, gate and ceiling, contract, answer_saved, tests. Commit per task using the repository's existing convention. Run only cheap non-PG unit tests (sqlite, e.g. `poetry run pytest tests/codemie/service/codeminions/quota -k "not pg" -q`); PG tests are written but run on CI. No shims, no fallbacks, no second migration.

**Tech Stack:** Python, SQLModel, Alembic, FastAPI, pytest (sqlite in-memory).

## Acceptance criteria

- Wake, continue, restore-from-suspended/failed and start are refused with reason `user_session_ceiling` when the user's held weight across projects plus the candidate's exceeds `CODEMINIONS_USER_LIVE_MAX`; project-less sessions are covered and skip project/member limits.
- Recovery, restore-from-work and a stopped-with-open-binding continue at the max are never refused.
- Accrual stores plain seconds keyed by (project, user, month, size); all usage reads and the slot count go through the size dictionary, so patching it changes both.
- Unknown size raises from the factors function.
- Migration `d4f1a8c6b329` (edited in place) has `size` in the usage key and `sessions.size` backfilled `standard`, default dropped.
- Reasons are exactly `project_concurrency_limit`, `member_concurrency_limit`, `project_monthly_quota`, `member_monthly_quota`, `user_session_ceiling`, all HTTP 422 with `details.reason`; `AdmissionBusy` 503; no `too_many_sessions` or 429 left.
- A failing chat discard on refusal does not mask the refusal.
- `detail.answer_saved` present only when `stop_reason == "limit"`: true with an unapplied pending answer, else false.

---

### Task 1: Size dictionary, size columns, migration, accrual

**Files:**
- Modify: `src/codemie/service/codeminions/quota/policy.py:33-34`
- Modify: `src/codemie/rest_api/models/codeminions_quota.py:35-45`
- Modify: `src/codemie/rest_api/models/codeminions.py:276` (add `size: str` to `CodeMinionsSession`, no default)
- Modify: `src/external/alembic/versions/d4f1a8c6b329_codeminions_compute_limits.py:17-103`
- Modify: `src/codemie/repository/codeminions_quota_repository.py:25-38`
- Modify: `src/codemie/repository/codeminions_session_repository.py:958-967` (`insert_session` sets `size=DEFAULT_SIZE` on the row)
- Modify: `src/codemie/service/codeminions/quota/accrual.py:22,32,53-85`
- Test: `tests/codemie/service/codeminions/quota/test_policy.py`, `test_accrue.py`

Test-first: yes — `size_factors("nope")` raises; accrual of two sizes yields two usage rows of plain seconds.

- [ ] Replace the two constants with `DEFAULT_SIZE = "standard"`, a frozen `SizeFactors(compute_coefficient, concurrency_weight)` dataclass, a one-entry `_SIZES` dict and `size_factors(size) -> SizeFactors` (raises `ValueError` for a missing size; docstring: remove a size only after its rows are migrated). Nothing else reads `_SIZES`.
- [ ] Models: `CodeMinionsComputeUsage.size: str` (no default) and unique key `("project","user_id","month_start","size")`; `CodeMinionsSession.size: str` (no default).
- [ ] Migration, in place: usage table gets `size` (Text, NOT NULL) and the key with size; add `sessions.size` with `server_default="standard"`, NOT NULL, then `op.alter_column(..., server_default=None)`; update the docstring ("additive only" no longer true: new NOT NULL column filled in the same step), downgrade drops `size` first.
- [ ] `add_usage(db, project, user_id, month_start, size, seconds)`: `_SCOPE` gains `"size"`; values include size.
- [ ] `insert_session` sets `size=DEFAULT_SIZE` on the new row before `admit` runs (the row is not stored yet, so the gate and accrual read it from the row).
- [ ] `accrual._add_run` takes `size` and writes plain seconds; `accrue` selects `_S.size`; fix the module docstring. Update tests that build usage or sessions rows to pass `size="standard"`.
- [ ] Run the sqlite tests of `test_policy.py` and `test_accrue.py`; commit.

### Task 2: One usage reader

**Files:**
- Create: `src/codemie/service/codeminions/quota/usage.py`
- Modify: `quota/admission.py:130-134`, `quota/enforcement.py:53-94`, `quota/warning.py:88-112`
- Test: `tests/codemie/service/codeminions/quota/test_usage.py` (new), `test_limit_stop.py`, `test_warning.py`, `test_admission.py`

Test-first: yes — with `size_factors` patched to coefficient 2, usage read for stored rows doubles for `turn_refusal`, `exhausted_session_ids`, `warn_quota` and the gate's member quota refusal.

- [ ] New `usage_per_member(db, now, project=None) -> dict[tuple[str, str], float]`: sum over `size` of `seconds * size_factors(size).compute_coefficient` per (project, user) for the UTC month of `now` (month handling done here once; copy the `period_start` tz handling from `enforcement._month`). Multiply in Python per (project, user, size) row so the dictionary stays the single source.
- [ ] `admission._usage_per_member` removed; `enforcement._refusal_in`, `exhausted_session_ids` (drop `_month` and its query) and `warn_quota` (derive project totals by summing the per-member map) call it. Admission, enforcement and warning must not import each other.
- [ ] Run sqlite tests of the touched files; commit.

### Task 3: Gate with weighted slots and the per-user ceiling

**Files:**
- Modify: `quota/admission.py:15-134` (docstring, `Admittee` gains `size`, `USER_LOCK_NS`, `_lock_user`, weighted held-slots query, new gate order)
- Modify: `src/codemie/repository/codeminions_session_repository.py:527-535` (delete `count_live`), `:1155-1157` (candidate selects `_S.size`; comment why the state-only pre-filter stays), transition docstring lock order
- Modify: `src/codemie/service/codeminions/sessions/service.py:329-331` (delete `count_live` wrapper)
- Modify: `src/codemie/service/codeminions_chat/user_sessions.py:305-320` (remove the `count_live` check and now-unused imports), `:284` (docstring: checks order)
- Test: `tests/codemie/service/codeminions/quota/test_admission.py`, `sessions/test_start.py:164` (drop count_live test), `codeminions_chat/test_user_sessions_start.py:143,233` (drop cap case; add refusal-discards-chat case)

Test-first: yes — a user at `CODEMINIONS_USER_LIVE_MAX` across two projects is refused on wake, continue and start; patching `concurrency_weight` to 2 changes the project/member/user counts.

- [ ] Gate order per spec: (1) `_lock_user` (own `USER_LOCK_NS`, shares the timeout code with `_lock_project`); (2) own-slot check via `policy.holds_slot` on the stored row, return; (3) ceiling: held weight across projects + candidate weight > `config.CODEMINIONS_USER_LIVE_MAX` raises `TooManySessions(...)` (message states the max); (4) project None returns; (5) `_lock_project` then the existing checks, now fed by the same weighted query (`held_weight(db, project=None, user_id=None)` grouped by user and size, weight from `size_factors`). Update lock-order docstrings (user, project, session row).
- [ ] Tests: ceiling cross-project, project-less refused and not subject to project limits, stopped-with-open-binding at max admitted, recovery/restore-from-work not gated (state in pre-filter), non-chat start refused, chat start leaves no chat.
- [ ] Spec risk: if the project has a realistic row count, check the by-`user_id` query plan and add an index on `codeminions_sessions(user_id)` in the migration only if it is not already indexed (grep the model for `index=True`).
- [ ] Run sqlite tests of the quota and chat start files; commit.

### Task 4: Refusal contract

**Files:**
- Modify: `src/codemie/service/codeminions/sessions/refusals.py:113-140` (reasons and docstrings)
- Modify: `src/codemie/service/codeminions_chat/http_errors.py:50-54,70` (422 for all five; drop the 429 default message)
- Modify: `src/codemie/service/codeminions_chat/user_sessions.py:296-302,322-326` (the discard logs and swallows its own failure)
- Test: `sessions/test_refusals.py`, `codeminions_chat/test_user_sessions_start.py`, `test_turn_sender.py`, `test_budget_text_parity.py` (update reasons/status)

Test-first: yes — `http_error(TooManySessions(...))` has code 422 and `details.reason == "user_session_ceiling"`; a raising `_discard_chat` still surfaces `TooManySessions` (AC12).

- [ ] Reasons: `project_concurrency_limit`, `member_concurrency_limit`, `project_monthly_quota`, `member_monthly_quota`, `user_session_ceiling`. Grep `src` and `tests` for the old strings and `429` in codeminions code; update every hit (other references such as turn-sender or docs).
- [ ] Wrap the discard call in `try/except Exception` with `logger.warning` (type name only) so the original refusal propagates.
- [ ] Run the touched sqlite tests; commit.

### Task 5: `answer_saved` in the limit stop state

**Files:**
- Modify: `src/codemie/service/codeminions/quota/pending_answers.py` (add `saved_session_ids(db, session_ids) -> set[str]`: sessions with an unapplied row)
- Modify: `src/codemie/service/codeminions_chat/user_sessions.py:148-190,539-562,690-720` (`UserSessionView.answer_saved: bool | None = None`, set only when `stop_reason == LIMIT_REASON`; one grouped query inside `session_views`)
- Modify: `src/codemie/service/codeminions_chat/feed_minion_source.py:139-140` (`detail["answer_saved"]` only when `view.answer_saved is not None`)
- Test: `tests/codemie/service/codeminions_chat/test_feed_minion_source.py`, `quota/test_pending_answer.py`

Test-first: yes — view with limit stop and a stored unapplied answer gives `answer_saved: true`; none gives false; other stop reasons omit the key.

- [ ] `session_views` has `approvals` and `events` repos only: read the presence through the events repo's unit of work (or the same db the other grouped reads use), one query for all limit-stopped ids.
- [ ] Run the touched sqlite tests; commit.

### Task 6: Test fixtures and PG coverage

**Files:**
- Test: `tests/codemie/service/codeminions/quota/test_admission_pg.py`, `test_limit_stop.py`, `test_warning.py`, `tests/codemie/service/codeminions_chat/test_feed_minion_source_pg.py`

Test-first: no — tests only, written to cover paths that the sqlite tests cannot.

- [ ] Add a PG race test: two activations of one user in different projects cannot both pass the ceiling (user lock). Make sure every in-memory table list and row factory in these files passes `size`, and PG table lists include the new columns. PG tests are not run locally.

---

## Self-review notes

- negative-constraints: honored. No shims or fallbacks (Task 1: factors raise, no permanent size default); no second migration (Task 1 edits in place); no size table or picker (Task 1 one entry); no pre-check in the chat start (Task 3 removes it); thresholds and check order unchanged (Task 3 keeps order); recovery and restore-from-work not gated (Task 3 test); no limit scope field (Task 5).
- Arch-review plan_notes: user lock namespace and docstrings (Task 3); one weighted query and `holds_slot` reuse (Task 3); size set in `insert_session` and the transition candidate (Tasks 1 and 3); raise on unknown size (Task 1); `quota/usage.py` (Task 2); no permanent default (Task 1); user_id index check (Task 3).
- Deployment report: databases already at `d4f1a8c6b329` must be downgraded and upgraded again.
