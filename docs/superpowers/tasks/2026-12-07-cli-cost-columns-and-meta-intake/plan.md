# CLI cost columns and price-meta intake (Stage A + C) Implementation Plan

**Goal:** Add five empty nullable columns on three tables (revision `a1c1a0000023`) and accept, validate and store the CLI `price_meta` per session. No pricing, no readers, no Control Plane or CLI change.

**What this plan does NOT cover.** It prepares the schema and the meta intake only. The AI Attribution (CLI Analytics) tab, and Control Plane, still price at read time and show no stored cost after this plan. Two later pieces make them use it: Stage B (write the cost into the new columns) and the page readers (`priced_groups` in `grouped_cost_sql.py` and the sessions pricing read the stored cost where it is present, the live price otherwise). Each needs its own plan.

**Do not stage or commit anything.** No commit per task: leave every edit unstaged. This overrides any "commit per task" default. Ignore the existing uncommitted files (doctor.json, `.codemie/codemie-cli.config.json`, `hosted_applications/filesystem.py`, the spec) and never touch them.

**Test policy.** Every test is planned up front below, and together they cover every changed line and every drop rule. In Tasks 1-5 run only the non-live unit tests the Test-first steps name (the narrowest file or `-k`). Live tests (`test_live_*`, gated by `TEST_LOCAL_PG_URL`) are written in Task 6 and run **once, at the very end**, after Tasks 1-5 are green: only the new live files and the three live files whose `_HEAD` pin changed, never the whole live suite. The database is the existing docker container `postgres` (`pgvector/pgvector:pg17`, `localhost:5432`); set `TEST_LOCAL_PG_URL` to the URL that `docker-compose.yml` defines for it, and never create a database. If the container is not running, report the live tests as skipped. They must never create, migrate or delete anything in the real `codemie_analytics` schema: see Task 6.

Paths below are relative to `src/codemie/repository/cli_analytics/postgres/` (`PG`), `src/external/alembic_cli_analytics/versions/` (`VER`) and `tests/codemie/repository/cli_analytics/postgres/` (`TST`).

## Assumptions and open risk

- Field and column names are fixed here (spec leaves them to the plan): wire field `price_meta`; columns `session_usage.priced_cost_usd numeric(20,9)` and `session_usage.price_status text` (the rows Control Plane reads, per day), `session_model_groups.priced_cost_usd numeric(20,9)` and `session_model_groups.price_status text` (the per-session, per-model groups that every CLI Analytics page prices from, `priced_groups` in stored mode; the endpoints keep reading it, no table switch), `session_dims.price_meta jsonb`. Status values later: `priced | partial | unpriced`; nothing writes any of these in this plan. `cost_daily`, `session_usage_hourly` and the `user_day_*` rollups get no column: no endpoint takes money from `cost_daily`, none reads `session_usage_hourly`, and the rollups are rebuilt by the live statements.
- Wire shape (documented in the guides; prices are USD per token, a missing or null price is allowed):
  `{"version": 1, "source": "litellm", "source_date": "YYYY-MM-DD", "models": {"<raw model name>": {"input", "output", "cache_read", "cache_write", "cache_write_1h"}}}`
- Added rule, not in the request: `models` present but not an object, or a model entry that is not an object, drops the field (prices cannot be checked). An absent `models` is valid.
- No limit on the number of models; the only size bound is 16 KB of compact JSON (a count of bytes, so multi-byte model names cost more). That holds roughly 110-135 models (about 120-150 bytes per model entry plus about 70 bytes for `version`/`source`/`source_date`).
- Every value inside a model entry is checked as a price, whatever its key (an unknown token type is also a price). Unknown keys beside `models` (for example `version`, `source`) are kept and not validated. A `price_meta` that is JSON `null` is dropped without a warning (it carries nothing).
- Confirmed by the user: one WARNING per dropped meta (the log volume is accepted); the rule that `models` and its entries must be objects stays; the `event_id` re-send risk is accepted as an open risk.
- Ranking: usage rows and summary rows go through the same `_LATEST_VALUES` CTE (`rollups.py:1014`): latest `ts` wins, then `ingest_seq DESC NULLS LAST`, so at equal `ts` a hook (summary) row beats a usage row. This is not the `summary_ts` rule; stated in the guide. NULL never overwrites (the default `coalesce(EXCLUDED.col, sd.col)` branch, `_session_dims_set` `rollups.py:1535`).
- Open risk (no change made): a re-sent summary with the same `event_id` is dropped (events guide `:486`). Whether the CLI issues a new `event_id` when it re-sends a changed meta is unverified. Dedupe logic is untouched.
- Negative-constraint pass: no pricing and no reads (no task touches `_SESSION_USAGE` or any reader: Tasks 1-5 only); no dedupe change (none); no CLI/Control Plane change (none); `session_usage` rebuild stays unchanged (Task 1 does not edit `rollups.py:788` INSERT list), and neither does the `session_model_groups` upsert (`mg_upsert`, `session_sort_keys.py:153`): the new columns stay NULL there, and Stage B must add them to both its SET list and its `IS DISTINCT FROM` guard; no user/project data in the log (Task 2); no commits (header); no live test run in Tasks 1-5 (Task 6 runs them once, at the end).

## Task 1: Migration a1c1a0000023

Files: create `VER/a1c1a0000023_cli_analytics_cost_columns.py`; modify the head pins.

- Copy the shape of `VER/a1c1a0000013_...py` (`:91` DOWNGRADE list, `:109` `add_column_if_missing`, `:129` `SET LOCAL lock_timeout`; header docstring and Apache license). `revision = "a1c1a0000023"`, `down_revision = "a1c1a0000022"`. Upgrade adds the five columns (no default, no index) with `add_column_if_missing`, one table at a time; `UPGRADE`/`DOWNGRADE` module-level lists as in 013; downgrade `DROP COLUMN IF EXISTS` for all five. `session_model_groups` is one of the largest per-session tables: a nullable column without a default is a metadata-only change, and the 5-second lock timeout covers a wait behind a long reader.
- Update head pins `a1c1a0000022` -> `a1c1a0000023`: `TST/test_migrations.py:99`, `:629`, `:754`; `test_migration_model_groups.py:46`; `test_live_migration_reset_zero_lines_activity.py:39`; `test_live_migration_subagent_listing.py:38`; `test_live_session_model_groups_migration.py:43`. Also the three `a1c1a0000022` mentions in `.ai-run/guides/integration/cli-analytics-storage.md` (`:480`, `:518`, `:519`) in Task 5.

Test-first: yes — in `TST/test_migrations.py` load the revision with `_load_revision` (pattern `:850`) and assert: `revision`/`down_revision`; the upgrade statements, in order: the lock-timeout statement first, then one `add_column_if_missing` per column with the exact table and type (`session_usage.priced_cost_usd numeric(20,9)`, `session_usage.price_status text`, `session_model_groups.priced_cost_usd numeric(20,9)`, `session_model_groups.price_status text`, `session_dims.price_meta jsonb`), no `DEFAULT`, no `NOT NULL`, no index, nothing that touches other columns or tables (`cost_daily`, `session_usage_hourly` and the `user_day_*` tables are untouched); the upgrade statements are idempotent by construction (each add is guarded); the downgrade statements are `DROP COLUMN IF EXISTS` for exactly these five columns and nothing else; the migration chain has one head `a1c1a0000023` and the discovered list ends with it (`targets[-1]`); `test_user_rollup.py`'s load of the 022 file is untouched. Fails until the file exists.

## Task 2: Price-meta validator

Files: create `PG/price_meta.py`; test `TST/test_price_meta.py`.

New symbols (full code needed):

```python
PRICE_META_KEY = "price_meta"
MAX_BYTES = 16 * 1024

def invalid_price_meta_reason(value: Any) -> str | None:
    """None when storable; else a short reason code: not_object, too_large, bad_price, bad_models."""
```

Checks in this order: `dict`; `models` (if present) a dict and each entry a dict (no limit on the number of models); `len(json_text(value).encode()) <= 16384` (reuse the `json_text` helper imported in `otlp.py`); every price in each entry is null/absent or a real number (not bool) that is finite and >= 0.
Also `strip_invalid_price_meta(fields: dict, event_type: str) -> int`: pops the key when invalid and logs one `logger.warning("cli_analytics: dropped price_meta (reason=%s, models=%d, bytes=%d)")` using counts only, never names, prices or user/project data.

Test-first: yes — parametrized, in `TST/test_price_meta.py`:
- Valid (reason `None`): `{}`; no `models`; `models: {}`; the full example; extra keys beside `models`; a model entry with missing token types; `null` prices; integer and zero prices; about 120 models under 16 KB; a meta of exactly 16384 bytes; a multi-byte model name counted in bytes.
- Invalid, one case per reason: a list, a string, a number and a bool as the whole meta (`not_object`); 16385 bytes, and a multi-byte name that pushes it over (`too_large`); `models` as a list, and an entry as a string, a list and `null` (`bad_models`); a negative price, a string price, `True`/`False`, `NaN`, `Infinity`, `-Infinity`, a nested object and a list as a price, and an unknown key holding a bad price (`bad_price`).
- `strip_invalid_price_meta`: a valid meta stays and nothing is logged; an invalid one is removed with the other keys untouched, the return value counts it, and exactly one WARNING is logged whose text holds the reason and counts and no model name, price or session id; `null` is removed without a warning; a second call on the result changes nothing.

## Task 3: Apply it in decode (hook and OTLP-log routes)

Files: modify `PG/otlp.py`; test in `TST/test_otlp.py`.

- `_usage_row` (`:601`): call the validator on `rest` right after the envelope strip (before `_jsonb(rest)` at `:625`), so a dropped meta is absent from `usage_requests.attrs` and a valid one stays as received.
- `_hook_row` (`:569`): when `event_type == "agent.session.summary"`, validate `extras` before `_jsonb(extras)`. Other event types are untouched. Both routes (`_hook_event_row` `:902`, `_hook_log` `:637`) share these two builders, so no route-specific code.
- The rest of the event and session data is kept in every drop case; the request never fails.

Test-first: yes — in `TST/test_otlp.py`, for each of the four combinations (summary and usage event, each through `decode_hook_events` for `/event-hooks` and through the OTLP-log decoder with a `kvlist` attribute):
- a valid meta is stored byte-equal in `attrs`;
- an invalid meta (oversized, a negative price, not an object) is absent from `attrs` while every other key, the typed columns (tokens, model, session id, timestamp) and the event count are intact;
- a `price_meta` given as a JSON string is dropped as `not_object`, and an OTLP double `NaN` price is dropped as `bad_price`;
- the row hash and identity are the same with or without the meta being dropped (they come from the raw event);
- in a mixed batch a bad meta does not change its neighbours' rows, and one WARNING is logged per dropped meta;
- a non-summary hook event and a non-usage event keep an unrelated `price_meta` key untouched and log nothing.

## Task 4: Register `session_dims.price_meta`

Files: modify `PG/rollups.py`; tests in `TST/test_rollups.py` and `TST/test_migrations.py`.

- Add `"price_meta"` to `_SESSION_DIMS_COLUMNS` (`:915-929`; this also puts it in `_NOT_ATTRS`) and to `_VALUE_KEYS` (`:909`) so it never lands in `session_dims.attrs`.
- `_LATEST_FIELD` (`:1002-1012`): add a branch `(e.key = 'price_meta' AND jsonb_typeof(e.value) = 'object' AND r.event_type = ANY(summary, usage))`, so usage rows (`NULL` ingest_seq) and summary rows rank in the one CTE.
- `_SESSION_DIMS_VALUES` (`:1508` area): add `("price_meta", "lv.v->'price_meta'")`. The default branch of `_session_dims_set` already gives NULL-never-overwrites; add no special branch.
- Do not touch `_SESSION_USAGE` (`:778-791`): the explicit INSERT list leaves the two new `session_usage` columns NULL. Do not touch `mg_upsert` or `SORT_KEYS_SQL` in `PG/session_sort_keys.py` either: its explicit column list and `ON CONFLICT` SET leave the two new `session_model_groups` columns NULL.

Test-first: yes — SQL-text tests in the style of `test_rollups.py:1734`: `price_meta` is in `_NOT_ATTRS` and `_VALUE_KEYS`, in the INSERT column list and `ON CONFLICT` set as `coalesce(EXCLUDED.price_meta, sd.price_meta)`, `_LATEST_FIELD` names both event kinds, and the `_SESSION_USAGE` INSERT text contains neither new session_usage column. In `test_migrations.py` (pattern `:494`) assert `price_meta` is a declared `session_dims` column (extend `_declared_columns()` `:451` with the new revision's statements) and in `rollups._SESSION_DIMS_COLUMNS`. Also assert: the `_SESSION_DIMS` INSERT and the `ON CONFLICT` set each name `price_meta` once and in the same position; `_session_dims_set("price_meta")` is the default `coalesce` branch, with no special case; the `attrs` expression subtracts it (it is in `_VALUE_KEYS`); the new `_LATEST_FIELD` branch requires `jsonb_typeof = 'object'` and lists exactly the summary and usage event types; the two `session_usage` columns appear in no INSERT, SELECT or `ON CONFLICT` text of `rollups.py`, and the two `session_model_groups` columns appear in no part of `SORT_KEYS_SQL` (the `mg_upsert` INSERT, its SET list, its `IS DISTINCT FROM` guard, `mg_delete`) in `session_sort_keys.py`, with a test in `TST` next to the existing `SORT_KEYS_SQL` text tests.

## Task 5: Guides

Files: `.ai-run/guides/integration/cli-analytics-events.md`, `.ai-run/guides/integration/cli-analytics-storage.md`.

Test-first: no — documentation only.

- Events guide: add `price_meta` to the `agent.session.summary` table (`:329-356`) and the `agent.usage.request` table (`:173-194`, sent on the first requests of a session; leave the "any other key" row consistent); document the shape above, units, the drop rules (not an object, over 16 KB, a bad price, a `models` or model entry that is not an object; no limit on the number of models), that the whole field is dropped and logged at warning with counts only while the event is kept (`:491-508`), the ranking note, and the `event_id` re-send risk (`:479-489`).
- Storage guide: Objects/Session tables (`:106-113`, `:180-185`) list `session_usage.priced_cost_usd`, `session_usage.price_status` (empty; nothing fills them yet, Stage B will write them in the daily `session_usage` rebuild statement because that rebuild deletes and re-inserts rows), `session_model_groups.priced_cost_usd`, `session_model_groups.price_status` (empty; Stage B will write them in the `mg_upsert` statement, naming them in both the SET list and the `IS DISTINCT FROM` guard) and `session_dims.price_meta` (filled by the session recompute from the latest valid meta, kept out of `attrs`); add the revision to the list (`:413-419`, `:514-519`) and replace the `a1c1a0000022` head mentions. Verify with `grep`, not a test: no `a1c1a0000022` is left as a head, and `price_meta` appears in both guides.

## Task 6: Live tests (written last, run once at the end)

Files: create `TST/test_live_price_meta.py` and `TST/test_live_migration_cost_columns.py`; the three live files whose `_HEAD` pin changed in Task 1 are only re-run.

Both new files run on a **throwaway schema** (a fixture creates a unique `CLI_ANALYTICS_PG_SCHEMA`, runs the real migration chain into it, and drops it with `DROP SCHEMA ... CASCADE` at the end), as `test_live_migration_subagent_listing.py` does. They must not copy `test_live_desktop_entrypoint_prompt.py`'s use of the real `codemie_analytics` schema: starting the runtime there would apply `a1c1a0000023` to the developer's own database, which the migration chain of `main` would then not recognise. Use unqualified table names under the schema (the helpers in `live_helpers.py` do), and do not use any helper that hardcodes `codemie_analytics`. Skipped when the database is unreachable. Real ingest through `PostgresTelemetryIngestor`, refresh through `RollupRefresher` under `live_rollup_lock`.

Test-first: no — these prove the SQL against a real database after Tasks 1-5 are implemented and green; write them, then run them once.

- `test_live_price_meta.py`:
  1. A summary with a valid meta, after refresh: `session_dims.price_meta` equals it, and `session_dims.attrs` has no `price_meta`.
  2. A meta only on the first usage events (no summary) reaches `session_dims`.
  3. A later summary with a different meta replaces it; a later summary without a meta keeps the earlier one; a later summary whose meta was dropped as invalid keeps the earlier valid one.
  4. At equal `ts` the summary's meta wins over the usage event's.
  5. A session with no meta has `price_meta` NULL.
  6. An oversized meta in a request: the request succeeds, the rest of the data is stored, and `price_meta` stays NULL.
  7. `session_usage` rows of the session are rebuilt by a second refresh and keep `priced_cost_usd` and `price_status` NULL, with no error.
  8. The refresher built with rates and a rates version (as `test_live_cost_rollup.py` builds it), so the stored groups are written: `session_model_groups` rows of the session exist and keep `priced_cost_usd` and `price_status` NULL, and a second refresh with changed tokens updates the token columns without error.
- `test_live_migration_cost_columns.py`: from `a1c1a0000022` upgrade to head adds the five columns with the right tables, types and nullability; a second upgrade changes nothing; downgrade drops them and leaves the other columns of all three tables as they were.

Run once at the end against the docker `postgres` container: the two new files and `test_live_migration_reset_zero_lines_activity.py`, `test_live_migration_subagent_listing.py`, `test_live_session_model_groups_migration.py`. Report the result, or that they were skipped.
