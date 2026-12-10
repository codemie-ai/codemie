# Technical Research

**Task**: cli-analytics alembic session_usage session_dims
**Generated**: 2026-12-07
**Research path**: filesystem

---

## 1. Original Context

Repository: C:\Repositories\codemie (CodeMie API). Task: implement Stage A + C of the spec docs/superpowers/specs/2026-12-07-cli-cost-persistence-design.md — (A) one reversible Alembic migration in src/external/alembic_cli_analytics/versions adding three nullable, empty fields: a stored cost and a cost status on `session_usage`, and a meta-information (price meta) field on `session_dims`; (C) accept and store the CLI meta information sent with the session summary / first usage data: keep the latest per session as received, validate it (drop the whole field, keep the rest of the data, and log, if it is malformed, has more than 64 models, exceeds 16 KB, or has a negative or non-numeric price), update the events contract guide .ai-run/guides/integration/cli-analytics-events.md and storage guide. Do NOT price anything yet (that is Stage B). Constraints from the user: ignore all existing uncommitted changes in the repo; the feature branch EPMCDME-17196_cost-columns-and-meta already exists and is checked out; never stage or commit anything — leave all edits unstaged; put SDLC artifacts under docs/superpowers/tasks/ inside the codemie repo. Do not read the untracked folder docs/superpowers/tasks/2026-12-06-epmcdme-17196-b1-backend-cli-cost.

(Caller's research notes, verify-don't-trust: migrations follow a1c1a0000013 shape; head is a1c1a0000022 (19 -> 22); summary lands in `session_dims` via merge kinds of the storage guide; `_NOT_ATTRS`/`_SESSION_DIMS_COLUMNS` in rollups.py list columns. Asked for: exact registration places for a new session_dims column, session_usage vs daily rebuild, migration discovery.)

---

## 2. Codebase Findings

### Existing Implementations

Stack: Python / Poetry, asyncpg ingest, raw SQL in `rollups.py`, Alembic with own environment. Branch `EPMCDME-17196_cost-columns-and-meta` is checked out (git status shows unrelated edits and the untracked spec; ignored as instructed).

**Purpose 1: add three empty nullable columns, reversibly (Stage A)**
- Template: `src/external/alembic_cli_analytics/versions/a1c1a0000013_cli_analytics_session_model_groups.py:109` `add_column_if_missing(table, name, definition)` (DO block checking `pg_attribute`; avoids ACCESS EXCLUSIVE when the column exists); `:129` `SET LOCAL lock_timeout = '5s'` first; `:91` `DOWNGRADE` list of `DROP COLUMN IF EXISTS`; `upgrade()`/`downgrade()` execute statement lists. `a1c1a0000009` (session_title) is the plain `ALTER TABLE session_dims ADD COLUMN` variant; `a1c1a0000022` is the newest file (`revision`/`down_revision = "a1c1a0000019"` at `:49-50`, `LOCK_TIMEOUT = "5s"` `:54`). Versions dir has no 20 or 21: ids are not contiguous.
- Head pinned by tests (each must change when a new head exists): `tests/.../postgres/test_migrations.py:99` (`targets[-1]`), `:629`, `:754` (`heads == {"a1c1a0000022"}`); `test_migration_model_groups.py:46`; `test_live_migration_reset_zero_lines_activity.py:39`, `test_live_migration_subagent_listing.py:38`, `test_live_session_model_groups_migration.py:43` (`_HEAD`). `test_user_rollup.py:1523` loads `a1c1a0000022_*.py` by glob (unaffected). `test_migrations.py:850` `_load_revision(...)` is the pattern for loading a revision module in a test; `_declared_columns()` `:451` enumerates only INITIAL_SCHEMA, SCHEMA_EXTENSION, SESSION_TITLE, SESSION_ROUTING, SUBAGENT_LISTING (not 011-022), so a new revision is not picked up by it unless added.
- Discovery: `src/codemie/repository/cli_analytics/postgres/migrations.py:42` `ALEMBIC_DIR`; `:49` `_revisions_oldest_first` = `ScriptDirectory.walk_revisions()` reversed (follows `down_revision`, not file names; two heads would break the linear chain); `:64-68` no alembic.ini, loops every revision, `_upgrade_to` (`:73`) one revision per connection/transaction under a session-level advisory lock; `LOCK_TIMEOUT` constant imported by 013 lazily (`:119`). Storage guide line 14: add a migration "as a new file in `versions/` with `revision` and `down_revision` set".

**Purpose 2: store the CLI's price meta once per session, latest as received (Stage C)**
- Wire entry, hook route: `otlp.py:881 decode_hook_events` -> `:902 _hook_event_row`: `clean_json(raw)`; `agent.usage.request` -> `_usage_row` (`:601`, everything not typed goes to `usage_requests.attrs` via `_jsonb(rest)`); any other type -> `_hook_row` (`:574`) with `{k: v ... if k not in HOOK_KNOWN_KEYS}` (`vocabulary.py:165`) as `hook_events.attrs`. OTLP-log route reaches the same two builders through `_hook_log` (`otlp.py:637`). So today a meta field sent on the summary or first usage event is already stored verbatim in raw `attrs`, with no size, shape or price check. Only logging seen: `logger = logging.getLogger(__name__)` (`otlp.py:75`), used at `:898` (`logger.debug`, nested-too-deep skip). `MAX_KEY_BYTES = 256` (`otlp.py:94`) is the text cap; no 16 KB / 64-element cap exists.
- Recompute into `session_dims`: `rollups.py:1014 _LATEST_VALUES` takes, per key, the latest non-empty value (ts DESC, ingest_seq DESC) from `hook_events.attrs` UNION `usage_requests.attrs` (`:1018-1020`), filtered by `_LATEST_FIELD` (`:1002-1012`). A key from a `usage_requests` row is taken only when listed in `_COMMON_TEXT`/`schema_version`/`identity_source`; a key from `agent.session.summary`, `.env`, `.git.snapshot` (`_ATTRS_EVENTS` `:914`) is taken when it is not in `_NOT_ATTRS` (`:930`, which spreads `_SESSION_DIMS_COLUMNS` `:915`). Consequence of current code: an unregistered meta key sent on a summary lands in `session_dims.attrs` (`:1521`: `lv.v` minus `_VALUE_KEYS`); sent on a usage event it is not read.
- Column wiring: `_SESSION_DIMS_VALUES` (ends `:1531`, expression per column, e.g. `("plugins", "lv.v->'plugins'")` `:1508`, `mcp_servers` `:1509`) + `_COUNTER_VALUES` = `_SESSION_VALUES` (`:1574`) drive both the INSERT column list and the `ON CONFLICT` SET (`:1575-1631`). `_session_dims_set` (`:1535`) default branch is `col = coalesce(EXCLUDED.col, sd.col)` (NULL never overwrites); special branches for identity, story, `ingest_source`, `is_subagent`, `sources`, `attrs`. Summary-kind columns use `_counter_set` (`:1537`) with `_SUMMARY_WINS` (`:1095`: not older than stored `summary_ts`).
- Other writers of `session_dims`: `rollups.py:2172` (DIMENSIONS insert, explicit column list) and `session_binding.py:87` (`_BINDING_COLUMNS`); neither writes the new column.
- Readers of `session_dims.attrs` found: `reader.py:207-232` (`summary_reported`, `summary_state`) only. No SELECT * / `sd.*` over `session_dims` or `session_usage` in `src/codemie` (grep). Pydantic/ORM models for these tables: none found (raw SQL only).
- Validation/logging for hook-event decode: none exists beyond the debug line; the validation hook point would be in decode (`_hook_event_row`/`_hook_log`/`_usage_row`) or in SQL (`_json_typed`/`_json_ts` helpers, `rollups.py:1106-1132`, are the existing "bad value becomes NULL, never an error" idiom).

**Purpose 3: new `session_usage` columns survive the daily rebuild**
- `rollups.py:778 _SESSION_USAGE`: (1) DELETE of subagent-totals rows (`:781`); (2) `_replace_daily("session_usage", _USAGE, ...)` (`:296`): `DELETE FROM session_usage t USING _KEYS k WHERE k.kinds & family <> 0 AND t.day = k.day AND t.session_id = k.session_id`, then `INSERT INTO session_usage (explicit column list `:788-791`) SELECT ...`. A column absent from that list is NULL on every re-inserted row; a value stored in it by another writer is deleted with the day's rows. Today nothing else writes `session_usage` (grep: only this INSERT). Guide: `source_cost_usd` there is "the producer's cost ... stored and not used for money" (storage guide `:385`).
- `session_usage_hourly` is rebuilt from the same requests (`:826`) with its own list; it never reads `session_usage`.
- Purge: `session_purge.py` deletes whole `session_dims` rows and child rows by session; no column list.

### Decisions Already in the Code
- Convention: nullable column added with `add_column_if_missing` under `lock_timeout 5s`, idempotent, `DROP COLUMN IF EXISTS` downgrade (013; header docstring `:22-24`). Alternative in 009 (plain ALTER). Reason for the DO-block form recorded in 013 `:111-113`.
- Convention: a column is registered by adding it to `_SESSION_DIMS_VALUES`; `_NOT_ATTRS`/`_SESSION_DIMS_COLUMNS` keep it out of `attrs` (test `test_rollups.py:1734` pins this for `session_title`; `test_migrations.py:494` checks `_SESSION_DIMS_COLUMNS` and declared columns).
- Merge kinds (storage guide `:190-199`): summary / fallback / priority / latest value / latest session name / accumulating / rollup-derived. "Latest value" = latest non-empty by ts across events (can come from usage rows when keyed as common field); "summary" = latest summary by `summary_ts`. Which kind the meta follows is not recorded; the task text says "latest per session as received".
- Stored-to-read direction: raw `attrs` jsonb -> `session_dims` column by SQL recompute (bit 32 `_SESSION`, kinds `_SESSION_KEY_BITS` `:889`), not at ingest. Ingest-time rejection would need Python in `otlp.py`; SQL-time needs jsonb helpers.
- Errors never fail the request: guide "A missing or refused value never fails the request and never drops the event" (events guide `:508`). Refused values keep the original in `attrs` for counts (`otlp.py:380`, `:395`); the task asks to drop the whole field instead.
- Rows are keyed per day for `session_usage`, per session for `session_dims`; the meta is per session (spec Decision 2).

### Task Statements Checked Against the Code
- "current head is a1c1a0000022 (19 -> 22)": holds (`a1c1a0000022...py:49-50`; tests `test_migrations.py:629`).
- "migrations follow the shape of a1c1a0000013 (add_column_if_missing, 5 s lock timeout, idempotent, reversible)": holds (`:109`, `:129`, `:91`).
- "`agent.session.summary` lands in `session_dims` through merge kinds; NULL never overwrites; latest summary by timestamp wins": holds for summary-kind columns (`rollups.py:1095`, `:1571` default coalesce). Contradicted in part for the meta as it would flow today: a non-registered key from a summary goes through "latest value" (ts, ingest_seq) into `attrs`, not the summary-ts rule.
- "`_NOT_ATTRS`/`_SESSION_DIMS_COLUMNS` in rollups.py list the columns": holds (`:915`, `:930`); `_NOT_ATTRS` includes the columns tuple.
- "daily rebuild deletes and re-inserts session_usage rows": holds (`:296-301`, `:785`).
- "sent with the session summary / first usage data": summary -> `hook_events` (events guide `:112`); first usage -> `usage_requests` (`:110`). Only the summary path is read by `_LATEST_FIELD` for arbitrary keys; the usage path would need the key listed. The field name and wire shape (per-model price per token, USD) are not in this repository: unverified; the spec says names "fixed in the implementation plan". The CLI is a separate repo, nothing in reach confirms the shape.
- "More than 64 models / 16 KB / negative or non-numeric price": no existing limit of these kinds found; no verdict beyond that.
- Spec "no pricing yet": consistent with `source_cost_usd` untouched; no stored-cost code exists (searched `cost_usd`/`cost_status` names in `session_usage` statements).

### Consumers of Changed Contracts
- `session_dims.attrs` content: a key now routed to a column leaves `attrs`; consumers of `attrs` are `reader.py:207-232` (only named keys) and tests `test_rollups.py:1622`, `:1737`. None read arbitrary `attrs` keys.
- `_SESSION_DIMS_COLUMNS`/`_NOT_ATTRS`: used at `rollups.py:930`, `:1012` and `tests` `test_migrations.py:496`, `test_rollups.py:1622,1737`.
- Migration head: the seven test locations listed above; docs `cli-analytics-storage.md` lines 480, 518, 519 mention `a1c1a0000022`.
- `session_usage` column list: `rollups.py:788` INSERT only; readers use named columns (no `*`). Purge and DELETE paths do not enumerate columns.
- Events guide places that describe affected contracts: "Where an event is stored" table `:106-118`, Common fields `:120-135`, `agent.usage.request` table `:173-194` (row "any other key -> attrs"), `agent.session.summary` table `:329-356`, "Values the server changes or refuses" `:491-508`, "Identity and re-sends" `:479-489` (a re-send is dropped, so meta resent with the summary needs a new `event_id`, as every summary has). Storage guide places: Objects table `:106-113`, Session tables `:180-185`, merge kinds `:190-199`, a revision list around `:413-419`/`:514-519`.

### Architecture and Layers Affected
Alembic migration layer; ingest decode (`otlp.py`, hook and OTLP routes); SQL recompute (`rollups.py` SESSION family); documentation guides. No router/service/model layer is involved for storage; reader/handler layers untouched at this stage.

### Integration Points
`ingestor.py` -> `otlp.py` decode -> raw tables `hook_events`/`usage_requests` -> `rollups.py` recompute (dirty keys, `_SESSION` bit 32 for summary events, `_USAGE` bit 16 for usage events) -> `session_dims`/`session_usage`. External: the CLI (other repo) sends the field; Control Plane reads later (Stage B/D, out of scope).

### Patterns and Conventions
Revision module with `revision`, `down_revision`, `LOCK_TIMEOUT`, module-level statement lists (tests import them via `_load_revision`); SQL generated from tuples in `rollups.py` with `_literal`, `_text_array`; "never an error, NULL" helpers; Apache license header on every file.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/integration/cli-analytics-events.md` and `cli-analytics-storage.md` (places above). AGENTS.md routes via `.ai-run/guides/` P0 guides (database, testing); tests are written only when asked.

### Architectural Decisions
Spec `docs/superpowers/specs/2026-12-07-cli-cost-persistence-design.md`: fields table (cost + status on usage record; meta on session); decisions 2 (meta once per session). Migration 013 docstring records the lock and commit rationale. The `down_revision` note at 013 `:46` ("repoint to head if another migration lands first").

### Derived Conventions
Per-revision test file or section in `test_migrations.py` asserting revision/down_revision, statements, and head; live-Postgres migration tests `test_live_*_migration*.py` pin `_HEAD`.

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie/repository/cli_analytics/postgres/`: `test_migrations.py` (statement-level, runner at `:94-99`), `test_migration_model_groups.py`, live migration tests, `test_rollups.py` (SQL-text assertions on `rollups` constants), `test_otlp.py` (21 refs to decoders), `test_ingestor.py`, `test_otlp_explicit_projects.py`, `test_live_session_real_ingest.py`.

### Testing Framework and Patterns
pytest; revision modules loaded by file; SQL asserted as normalized text; live tests need Postgres via `support/live_engine.py`.

### Coverage Gaps
No test covers a meta field, a 64-model or 16 KB cap, or log output of a dropped field (none existed). No test covers `session_usage` columns beyond what the INSERT writes.

---

## 5. Configuration and Environment

### Environment Variables
None needed found for the area; storage settings in `settings.py` (not touched). No size limit setting for event attrs found.

### Configuration Files
`.ai-run/guides/integration/cli-analytics-storage.md` documents settings; migrations run in the background at startup (`:611`).

### Feature Flags and Deployment Concerns
No flag for this area. Migrations run per revision at startup with advisory lock; a failed one is retried by the next refresh job.

---

## 6. Risk Indicators

- Speculative: every constant/test that pins head `a1c1a0000022` (seven locations, Section 2) will fail until updated; `a1c1a0000023` would follow the non-contiguous chain 19 -> 22.
- Speculative: a meta key sent on a summary but not added to `_NOT_ATTRS` stays in `session_dims.attrs` as well as in a column (duplication visible to future attrs readers); `test_rollups.py:1737` is the pattern that pins exclusion.
- Speculative: usage-event path is not read by `_LATEST_FIELD` for unlisted keys, so "first usage data" meta reaches `session_dims` only if the key is registered for usage events; the summary and usage sources have different merge ranking in the same CTE (ts DESC, ingest_seq with NULL ordering for usage rows).
- Speculative: validation done in SQL versus at decode changes where logging happens; no logger/log-once idiom exists in `rollups.py` (recompute runs repeatedly per dirty key, so a SQL-side log is not available), while decode logs only at debug today.
- Raw `hook_events.attrs`/`usage_requests.attrs` keep the unvalidated field regardless of what the column stores (existing keep-original behaviour; ingest of 16 KB+ values is unbounded there).
- Speculative: a stored `session_usage` cost written outside the `_SESSION_USAGE` INSERT would be removed by the next daily DELETE (Stage B concern; Stage A adds NULL columns only, which the INSERT leaves NULL).
- Re-sent summary with same `event_id` is dropped (events guide `:486`): a meta change needs a new event identity; unverified on the CLI side.
- Wire field name, price-meta shape and units are not defined in the repository (unverified).
- Existing branch state has unrelated uncommitted edits (ignored per instruction).

---

## 7. Summary for Complexity Assessment

Layers touched: one Alembic revision file (three nullable columns, `add_column_if_missing`, reversible, 5 s lock timeout; pattern copied from 013), the SESSION SQL recompute in `rollups.py` (register one column in `_SESSION_DIMS_VALUES` and `_NOT_ATTRS`/`_SESSION_DIMS_COLUMNS`), decode/validation in `otlp.py` for the hook, usage and OTLP-log routes, and two guides. `session_usage` needs no change in `rollups.py` for Stage A: its explicit-column INSERT leaves new columns NULL, and the daily DELETE/INSERT is the reason a later stored cost has to be written in that same statement.

Novelty is moderate: the migration is a known template and the column registration has a precedent (`session_title`). The only genuinely new piece is validation with logging (64 models, 16 KB, price checks), for which no existing idiom lives in the SQL layer and decode logs only at debug. Merge semantics for the meta (latest value vs latest summary) are not recorded and the CLI wire shape is outside the repository.

Test posture: strong statement-level and live migration tests exist and pin the head in about seven places; nothing covers the meta. Key risks: head pins, `attrs` duplication, differing summary/usage ranking, unverified field shape.

---

## 8. External References

None named by the task as an outside source. The in-repo spec `docs/superpowers/specs/2026-12-07-cli-cost-persistence-design.md` was read: Stage A adds `Cost` and `Cost status` (usage record) and `Meta information` (session), all optional/empty; names "fixed in the implementation plan"; Step 2: CodeMie "accepts the meta and stores the latest one per session exactly as received. A malformed or oversized meta is dropped, the rest of the data is kept"; prices are USD per token. The forbidden folder `2026-12-06-epmcdme-17196-b1-backend-cli-cost` was not read.
