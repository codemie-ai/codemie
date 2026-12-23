# Technical Research

**Task**: codeminions quota size usage per-user ceiling
**Generated**: 2026-12-21
**Research path**: filesystem

---

## 1. Original Context

Verbatim from `requirements.local.md` in the run dir:

> Follow-up on EPMCDME-19131 CodeMinions Compute Limits (draft MR !5179, same branch, already implemented in this repo under src/codemie/service/codeminions/quota/, migration src/external/alembic/versions/d4f1a8c6b329_codeminions_compute_limits.py). Two user decisions. Backend, released together with UI and runtime: NO backward-compat shims, no rollout-order handling. Migration d4f1a8c6b329 was never released: edit it in place, no second migration. Tests skipped in quality gates (run on CI) but tests for these paths must be updated.
>
> 1. Per-user installation ceiling (CODEMINIONS_USER_LIVE_MAX, TooManySessions / too_many_sessions): it also applies on continue and wake (every activation path: start, wake, continue, restore, recovery), counting the sessions that hold a sandbox (slot-holding), with its own refusal reason as today. For a session with no project the per-user ceiling still applies on those paths; project and member limits stay skipped for it.
>
> 2. Multipliers computed at read time, so a later dictionary of sizes reprices history without a backfill:
> - Store raw running seconds. codeminions_compute_usage gets a `size` column and its unique key becomes (project, user_id, month_start, size). accrual._add_run writes the plain seconds (no SIZE_COEFFICIENT multiplication).
> - codeminions_sessions gets a `size` column; the migration sets the single existing size (e.g. "standard") for all rows, and accrual writes under the session's size.
> - A size dictionary in policy.py, for now one entry: compute coefficient 1, concurrency weight 1. All reads go through ONE function that returns the factors of a size; a later table replaces only its body. Do not build the table, the picker or other sizes now.
> - Read usage through ONE function that returns seconds x compute coefficient per user for a project and month. admission._usage_per_member, enforcement._refusal_in and exhausted_session_ids, and warning.warn_quota all use it (no separate queries).
> - The gate sums the concurrency weight of the slot-holding sessions (grouped by user and size) instead of counting rows. CONCURRENCY_WEIGHT and SIZE_COEFFICIENT stop being unused constants.
> Keep tests for these paths updated and add cases showing that changing the dictionary changes the existing usage and the slot count. Keep the other behaviour as it is.
> Report at the end: what changed in the migration; anything affecting deployment order.

---

## 2. Codebase Findings

### Existing Implementations

All paths under `src/codemie/` unless noted. Python / SQLModel / Alembic / FastAPI; pytest.

**Purpose A: concurrency admission (slots)**
- `service/codeminions/quota/policy.py`: `SLOT_HOLDING_STATES` = starting, work, suspending, resuming, stopping (line 37); `holds_slot(state, binding_open)` = `binding_open or state in SLOT_HOLDING_STATES`; `limits_for(project)` (same limits for all). `SIZE_COEFFICIENT = 1` (l.33) and `CONCURRENCY_WEIGHT = 1` (l.34) exist and are read nowhere (grep over src and tests: only the definitions).
- `quota/admission.py:gate(db, session, now)`: returns at once when `session.project is None` (before the lock); takes the project advisory lock (PostgreSQL only); returns if `_holds_its_slot` (stored state or open binding); then `_slots_per_member` (row `count(*)` grouped by user, `holds_slot` in SQL: state in SLOT_HOLDING_STATES or open binding); refusals in order ProjectConcurrency, MemberConcurrency, then `_usage_per_member` -> ProjectQuota, MemberQuota. Module docstring l.24 says the per-user ceiling "is a separate check and stays where it is".
- Wiring: `service/codeminions/wiring.py:163-164` builds `CodeMinionsSessionRepository(engine, recorder, admit=admission_gate)`. `repository/codeminions_session_repository.py` `Admit = Callable[[Session, Any, datetime], None]` (l.473).

**Purpose B: per-user ceiling (TooManySessions)**
- `service/codeminions_chat/user_sessions.py:305 _admit_start`: after readable (404) and project-enabled (403) checks, `live = self._sessions.count_live(user.id)`; `live >= config.CODEMINIONS_USER_LIVE_MAX` (config.py:243, default 3) raises `TooManySessions` (`sessions/refusals.py:113`, reason `too_many_sessions`; mapped to 429 in `codeminions_chat/http_errors.py:50`). Runs in the chat start only, before the chat is created, so a refusal leaves no chat.
- `count_live` (`repository/codeminions_session_repository.py:527`; service wrapper `sessions/service.py:329`): counts the user's sessions whose state is not stopped/failed, across all projects, regardless of bindings. This includes `suspended` sessions (which hold no slot per `holds_slot` unless a binding is open) and excludes a `stopped` session with an open binding (which does hold a slot). It is a different set from `holds_slot`.
- Admin/other start path: `sessions/service.py:335 start` -> `_insert` (l.407) -> `repo.insert_session`, which calls the gate on the new row (repo l.~975) but never `count_live`, so only the chat start enforces the ceiling today.

**Purpose C: activation paths and what reaches the gate** (`repo.transition`, repository l.1121-1180)
The gate runs in `transition` only when `to == RESUMING` and `old not in (None, *SLOT_HOLDING_STATES)`, then (in `gate`) only if the session does not already hold its slot by open binding. Candidate row passed = `(id, project, user_id)`.
- start: `insert_session` runs `admit(db, row, utcnow())` before `db.add(row)` (gated, row not yet stored).
- wake (`service.py:546 _resume`, suspended -> resuming, `**_WAKE`): gated (suspended is not in SLOT_HOLDING_STATES).
- continue (`service.py:666 _continue_from_stop` -> `_replace_from` l.797, stopped -> resuming): gated (skipped by `_holds_its_slot` if the stopped row still has an open binding).
- restore (`service.py:604` -> `_replace_from`, from work/suspended/failed): gated for suspended and failed; skipped for work (state is slot-holding).
- recovery / lost-actor (`sessions/lost.py:129 _to_resuming`, from `session.state` usually work): skipped for work (slot-holding); a `failed`/`suspended` source would be gated. Already `resuming` is skipped.
- `sessions/replace.py` transitions only resuming -> work/failed (not gated); `settle.py:130`, `channel/hello.py:465` go to other states.
- So wake, continue and restore-from-failed/suspended already reach the gate with the candidate's project and user; recovery and restore from `work` never do (they already hold a slot). The candidate passed to the gate has no state of its own beyond what the gate re-reads.

**Purpose D: compute accrual (writer)**
- `quota/accrual.py:accrue` (one writer of `usage_cursor`), `_add_run` (l.~48) writes `seconds * SIZE_COEFFICIENT` via `repository/codeminions_quota_repository.py:add_usage(db, project, user_id, month_start, seconds)` (upsert, `_SCOPE = ("project","user_id","month_start")` used as conflict `index_elements`; works for postgresql and sqlite dialects). `accrue` selects `(project, user_id, state, usage_cursor)` from the session; no size. Call sites: `repo._after_transition` (l.124), `insert_session` (l.991), `accrue_usage` (l.900, reconcile quota step), `usage_cursor_session_ids` (l.893).

**Purpose E: compute usage readers (four separate queries today)**
1. `admission._usage_per_member(db, project, now)` -> `dict[user, seconds]` for (project, month); used by `gate` only.
2. `enforcement._refusal_in(db, project, user_id, now)`: own query `select(user_id, seconds) where project, month_start`; called by `turn_refusal` (blocking, own session) and referenced from the limit-stop flow.
3. `enforcement.exhausted_session_ids(db, now)`: own query over all projects for the month, totals per project and per (project, user); used by `stop_exhausted`.
4. `warning.warn_quota(now)`: two queries (`func.sum(seconds)` grouped by project; `(project,user_id,seconds)` rows); called from `sessions/reconcile.py:509`.
Each reads `float(seconds)` from `CodeMinionsComputeUsage` directly. `_month` helpers duplicate `period_start` handling in admission and enforcement.

**Models / migration**
- `rest_api/models/codeminions_quota.py:CodeMinionsComputeUsage` (l.35): unique `(project, user_id, month_start)` named `uq_codeminions_compute_usage_scope`; no size. `rest_api/models/codeminions.py:276` has `usage_cursor` on `CodeMinionsSession`; no `size` field anywhere (grep of the model: none).
- `src/external/alembic/versions/d4f1a8c6b329_codeminions_compute_limits.py` (revision d4f1a8c6b329, down 5b8e3a7c9d14): `SET LOCAL lock_timeout='5s'`; adds `codeminions_sessions.usage_cursor`; creates usage table (with `USAGE_UNIQUE`), notices, pending answers; backfill SQL sets `usage_cursor = now()` for slot-holding rows. Docstring says "Additive only. Old code ignores the new column and tables." `downgrade` drops them. `alembic/env.py:141` imports the quota models.

**Other touched code**: `service/codeminions/sessions/reconcile.py` (calls `warn_quota` and accrual step), `sessions/refusals.py`.

### Decisions Already in the Code
- Gate is a callable injected into the repository (`admit=`), default off on a bare repository (`test_gate_default_is_off_on_a_bare_repository`); `Admittee` Protocol carries only `id`, `project`, `user_id`.
- Concurrency checked before quota, project before member; project lock then session row.
- Ceiling is a chat-level check with its own message text including the live count; `count_live` is a plain state predicate and deliberately not `holds_slot` (no doc states why; none found).
- Usage rows are stored already multiplied (`SIZE_COEFFICIENT`); the usage table keeps per-user rows, project total = sum.
- Advisory lock is per project only; there is no per-user lock. Slot counts for the ceiling would span projects (stored by user, read across projects).
- Stored in one direction (usage by project/user/month), read in the same direction by all four readers; the new per-size rows would need summing per user with the coefficient applied at read time.

### Task Statements Checked Against the Code
- "ceiling applies on continue and wake ... start, wake, continue, restore, recovery": holds for what reaches `transition` into `resuming` from non-slot-holding states (wake, continue, restore from suspended/failed) and for the start insert; contradicted for recovery and restore-from-work, which skip the gate because the session already holds a slot (state in SLOT_HOLDING_STATES), and for a stopped row with an open binding (skipped by `_holds_its_slot`). Whether those need a check is a spec decision.
- "For a session with no project the per-user ceiling still applies": contradicted by current `gate` (returns on `project is None` first); and `transition`'s candidate carries project None for such rows, so the gate is reached for them.
- "counting the sessions that hold a sandbox (slot-holding)": today's ceiling uses `count_live` (state not stopped/failed), which differs from `holds_slot` (see Purpose B). Keeps `count_live` in place with its single caller and its test unless replaced.
- "CONCURRENCY_WEIGHT and SIZE_COEFFICIENT ... unused": holds.
- "unique key becomes (project, user_id, month_start, size)": the key's column list is repeated in the model `__table_args__`, the migration `UniqueConstraint`, and `_SCOPE` in `add_usage` (conflict target).
- "codeminions_sessions gets a size column; migration sets the single existing size": no `size` exists today on sessions or usage (holds as a gap). Source of the size for a new session (start request) is not present: `StartRequest` and `insert_session` have no size parameter (grep none).

### Consumers of Changed Contracts
- `CodeMinionsComputeUsage` / `add_usage`: `accrual._add_run` (writer); readers `admission._usage_per_member`, `enforcement._refusal_in`, `exhausted_session_ids`, `warning.warn_quota`; tests `test_accrue.py` (reads rows, l.65), `test_warning.py` (uses `add_usage`, l.87), `test_limit_stop.py` (`add_usage` l.164, sums `row.seconds` l.425), `test_admission.py` (`_use` constructs the model without size, l.102), `test_admission_pg.py` (table list only). Rows built without `size` need a column default or an explicit value.
- Gate row counts: `_slots_per_member` (admission) only; tests `test_admission.py` (many) and `test_admission_pg.py` (race tests).
- `count_live`: `user_sessions._admit_start`, `sessions/service.py:329` wrapper; `test_start.py:164 test_count_live_ignores_stopped_and_failed`; fake in `test_user_sessions_start.py:143` (delegates to repo) with the cap test (`_at_cap`, l.233, case `cap`).
- `CODEMINIONS_USER_LIVE_MAX`: config.py:243, `user_sessions.py:309-312`, test l.233. `TooManySessions`: `refusals.py`, `http_errors.py`, `user_sessions.py`, `tests/.../sessions/test_refusals.py`, `test_user_sessions_start.py`.
- `transition`'s `admit` parameter, `Admit` type: the repository only; tests `test_admission.py` l.231-310 (transition and insert hooks, `_refusing`).
- `warn_quota`: `reconcile.py:509` (patched in `test_limit_stop.py` l.454, 465).

### Architecture and Layers Affected
Persistence (alembic migration, SQLModel models, quota repository), policy (`policy.py`), quota services (admission, accrual, enforcement, warning), session repository (`insert_session`, `transition`, `count_live`), chat service (`user_sessions._admit_start`), tests.

### Integration Points
Gate <- `CodeMinionsSessionRepository` (wiring.py). Accrual <- repository transitions and the reconcile quota step. `TooManySessions` -> HTTP 429 via `http_errors.py`. Quota readers <- reconcile (`warn_quota`, `stop_exhausted`), `turn_refusal` (callers outside quota not traced beyond the repository/reconcile).

### Patterns and Conventions
Frozen dataclasses for policy values; `limits_for` as the single reader of thresholds (the same shape the new factors function would copy); SQL helpers in repositories take a `db: Session`; the `on_conflict_do_update` upsert has dialect branches postgres/sqlite; refusals are typed exceptions subclassing `CodeMinionsSessionError`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists (via AGENTS.md): data/database-patterns, repository-patterns, testing guides apply; not read in detail here. Prior run: `../2026-12-16-codeminions-compute-limits/{technical-analysis,spec,plan}.md` (background only; not re-read in this pass).

### Architectural Decisions
Recorded in module docstrings: admission (lock order, ceiling separate), accrual (cursor, seconds x `SIZE_COEFFICIENT`), migration (additive, old code ignores new column).

### Derived Conventions
Docstrings state behaviour per module; migration constants at top; tests build sqlite in-memory tables from `Model.__table__` lists.

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie/service/codeminions/quota/`: `test_admission.py` (sqlite, `_seed/_fill/_use/_candidate` helpers, gate and transition hook cases), `test_admission_pg.py` (races, advisory lock), `test_accrue.py`, `test_limit_stop.py` (exhausted ids, turn refusal, stop, reconcile), `test_warning.py`, `test_policy.py`, `test_pending_answer.py`. Chat ceiling: `tests/codemie/service/codeminions_chat/test_user_sessions_start.py` (`cap` case), `sessions/test_start.py` (`count_live`), `sessions/test_refusals.py`.

### Testing Framework and Patterns
pytest, in-memory sqlite engines with explicit `__table__` lists (each file lists `CodeMinionsComputeUsage.__table__`), pg variants for lock behaviour; `unittest.mock.patch` for reconcile hooks.

### Coverage Gaps
No test for `SIZE_COEFFICIENT` / `CONCURRENCY_WEIGHT` (unused). No test that a ceiling applies on wake/continue/restore/recovery. No test of the gate for a project-less session. No migration test found for d4f1a8c6b329 (not searched beyond tests under quota/).

---

## 5. Configuration and Environment

### Environment Variables
`CODEMINIONS_USER_LIVE_MAX` (config.py:243, default 3, class attribute of the config). Threshold values in policy are constants, not settings.

### Configuration Files
None for quota; `alembic/env.py` imports quota models for metadata.

### Feature Flags and Deployment Concerns
No flags. The migration was never released (per task); deployments that already ran d4f1a8c6b329 (dev/stand databases) have it stamped and would not re-run an in-place edit.

---

## 6. Risk Indicators

- Speculative: the ceiling counting slot-holders per user across projects with no per-user lock allows two concurrent activations in different projects to both pass (advisory lock is per project). Gate reads at `admission.py:_lock_project`.
- Speculative: moving the ceiling into the gate changes its set from `count_live` (state predicate, includes `suspended`) to `holds_slot` (includes stopped-with-open-binding, excludes suspended); the existing `cap` test and `test_count_live_ignores_stopped_and_failed` encode the old set. The chat start currently refuses before creating a chat; a refusal inside `insert_session` happens after it (chat deleted via `_discard_chat`).
- The gate skips recovery and restore-from-work (state already slot-holding) and stopped rows with an open binding; "every activation path" is not uniform today (see section 2).
- `gate` returns before everything for project None; the ceiling for those sessions cannot sit after that line.
- A `size` column added to the usage unique key touches four places that repeat the key (model, migration, `add_usage._SCOPE`, `ON CONFLICT`), and every test that builds a usage row without size.
- Existing unit tests build tables from `__table__`; new columns need defaults or the ORM objects in tests fail on NOT NULL.
- Four readers each query usage separately; `warn_quota` and `exhausted_session_ids` read across all projects in a month, `_refusal_in` and `_usage_per_member` per project, so a single function must serve both shapes.
- Edited-in-place migration: databases already at d4f1a8c6b329 keep the old schema.
- No migration test found.

---

## 7. Summary for Complexity Assessment

The change touches persistence (one unreleased migration, two models, one upsert helper), the quota package (policy, accrual, admission, enforcement, warning), the session repository (`insert_session`, `transition`, `count_live`) and the chat start service, plus about nine test files. Surface is about 10 source files and 8-10 test files. It is a refactor-and-extend of existing mechanisms; no new infrastructure. The size dictionary and the single usage reader copy the existing `limits_for` shape.

Technical novelty is low in code but the semantics need decisions: the ceiling today is `count_live` (state predicate, one caller, chat start only), while the requested one counts slot-holders on every activation path; the gate already sees start, wake, continue and restore-from-suspended/failed, but not recovery or restore-from-work, and it returns early for project-less sessions. Cross-project per-user counting is not covered by the per-project advisory lock.

Test posture: good unit coverage of gate, accrual, enforcement, warning on sqlite, pg race tests; nothing exercises the unused constants and nothing covers a ceiling on non-start paths. Key risks are the ceiling-set change, key repetition across four places, and the in-place migration edit against already-migrated databases.

---

## 8. External References

None named by the task. (The prior run's analysis, spec and plan under `../2026-12-16-codeminions-compute-limits/` were named as background only and were not re-read for this pass.)
