# Store cost on write (EPMCDME-17196, Stage B) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** The refresher stores `priced_cost_usd` and `price_status` on rewritten `session_usage` day rows and on `session_model_groups` rows, priced at the current catalog and frozen afterwards.

**Architecture:** One new cost builder beside `cost_key_sql.cost_terms` (not editing it) feeds `mg_upsert` (flag `$11`, token-only CASE guard) and a second UPDATE pass for day rows in its own nested savepoint inside the sort-key savepoint. A carry-over temp table, folded into the `session_usage` rebuild INSERT, keeps old day costs of rows with identical tokens. Rates are resolved once for group names plus day-row models.

**Tech Stack:** Python, SQL text builders, PostgreSQL, pytest.

All source paths are under `src/codemie/repository/cli_analytics/postgres/`, tests under `tests/codemie/repository/cli_analytics/postgres/`.

## Global Constraints

- Never stage or commit inside any task. The main flow commits at the end, only files of this plan, subjects `EPMCDME-17196: <Description>`. Leave all edits unstaged.
- Never touch `.ai-run/sdlc-factory/doctor.json`, `.codemie/codemie-cli.config.json`, `src/codemie/repository/hosted_applications/filesystem.py`, or the untracked specs and earlier task folders. Do not read `docs/superpowers/tasks/2026-12-06-epmcdme-17196-b1-backend-cli-cost`.
- `cost_terms` and `cost_key_from_groups_sql` stay unchanged (digests `test_cost_key_sql.py:30-37`). `_replace_daily` (`rollups.py:~296`) stays unchanged: it serves `cost_daily` and other tables.
- Status: `priced` (zero tokens = priced, cost 0), `partial` (a used kind has no rate), `unpriced` (no used kind has a rate, cost NULL, never 0). Cost rounded to 9 decimals. Mapping from `unpriced_test()` / `priced_test()` (`cost_key_sql.py:159,170`).
- NULL status means "price live as today". Pricing never fails ingest.
- Facts about `session_usage` (migration `a1c1a0000006`): primary key is `(session_id, day, model, speed, inference_geo, scope_kind, scope_name, agent_id)`; every key column is NOT NULL and an unknown value is stored as the empty string. Only the token columns are nullable. So the join to old rows on the row key is one-to-one and uses plain equality; token comparison must be null-safe (`IS NOT DISTINCT FROM`).
- Do not plan any write-amplification, load, timing test, or whole-suite run.

## Test policy

- **Per task (narrow unit files only):** `poetry run pytest <the named files> -n0`. Fast text and fake-connection tests, no database.
- **Once, at the very end (last task only):** exactly two small live files on a throwaway schema (`schema_settings` pattern from `test_live_price_meta.py:71-108`, `Config(CLI_ANALYTICS_PG_SCHEMA=f"pm_{uuid}")`, dropped with CASCADE) in docker container `postgres` (localhost:5432). Never the real `codemie_analytics` schema (at `a1c1a0000023`). Never `make test` or any run that includes `test_live_*` wholesale. Known failing tests on main that are not ours: test_dirty calendar edges, test_settings, test_sort_keys_cli, test_reader_live_copilot_detail, test_live_foreground_agent_attribution.
- Write-amplification measurement: optional last step, only if the user asks. Not a Test-first task.

---

### Task 1: Shared cost builder

**Files:**
- Create: `cost_row_sql.py` (beside `cost_key_sql.py`)
- Test: `test_cost_row_sql.py` (new, unit)

**Interfaces:**
- Produces: `priced_row_exprs(rel: str, name_col: str) -> PricedExprs` with SQL fragments `cost` (`round((cost_terms())::numeric, 9)`, NULL when unpriced) and `status` (`'priced'|'partial'|'unpriced'`), built from `cost_terms()`, `unpriced_test()`, `priced_test()`. `day_row_as_group(alias)` is the shim: NULL token counts become 0 (`coalesce`), `coalesce(model,'')` becomes `model_name`.
- Consumes: `cost_key_sql.cost_terms/unpriced_test/priced_test`, `kind_masks.KIND_TOKENS`, `RATES_JOIN`.

Test-first: yes — `test_cost_row_sql.py` fails on the missing module; asserts the status CASE order (unpriced and not priced -> `unpriced`; unpriced and priced -> `partial`; else `priced`), cost NULL for unpriced, the 5m/1h clamp text of `KIND_TOKENS` present for the group relation and the day shim (split and no-split cases), the shim coalesces every token column and the model, the group form and shim form differ only in the relation alias (agreement), and the `cost_terms`/`cost_key_from_groups_sql` digests are unchanged.

- [ ] Write the failing test, run (ImportError). Implement, reusing `cost_terms()` output verbatim.
- [ ] Run: `poetry run pytest tests/codemie/repository/cli_analytics/postgres/test_cost_row_sql.py tests/codemie/repository/cli_analytics/postgres/test_cost_key_sql.py -n0`

### Task 2: Group rows write cost (`mg_upsert`, `$11` flag)

**Files:**
- Modify: `session_sort_keys.py:100-198` (`mg_upsert` 153-178), `_RATE_ARGS` 64, `update_session_sort_keys` 201-231, `derive_session_sort_keys` 248-264, `_derive_isolating` 341
- Test: `test_rollups.py:1888-1908` (invert the group test), new unit text file for sort-keys SQL

**Interfaces:**
- Produces: `update_session_sort_keys(..., *, price_now: bool = False)` bound as `$11` after the five rate arrays; `derive_session_sort_keys(..., price_now=False)`.
- `mg_upsert` joins `g` to `RATES_JOIN` and inserts `priced_cost_usd`, `price_status` from the Task 1 builder. In `DO UPDATE SET`: `CASE WHEN <six token columns IS DISTINCT FROM EXCLUDED> THEN (CASE WHEN $11 THEN EXCLUDED.x ELSE NULL END) ELSE table.x END`. The existing conflict `WHERE` is not extended. A new row gets the cost only when `$11` is true, else NULL.

Test-first: yes — text tests fail until the SQL changes: cost columns appear in `mg_upsert`, not in `mg_delete`; the conflict `WHERE` does not mention them (a rate change never rewrites a group); the SET CASE compares token columns null-safe; `$11` present and `$4` position unchanged; default `price_now=False` yields arg `False`; the inverted old test asserts presence and that `"INSERT INTO session_model_groups"` and `"IS DISTINCT FROM"` stay in `mg_upsert`.

- [ ] Invert/add tests, see failures; implement keeping `$1..$10`; run `poetry run pytest tests/codemie/repository/cli_analytics/postgres/test_rollups.py -k "sort_keys or model_group" -n0` plus the new text file.

### Task 3: Day-row carry-over in the `session_usage` rebuild (riskiest edit)

**Files:**
- Modify: `rollups.py:778-819` (`_SESSION_USAGE`, only its own statements), `rollups.py:2230` area (temp table), `rollups.py:2544-2570` (`_recompute` only if the temp table needs creating there)
- Test: `test_rollups.py` (`:151`, `:286`, `:759`, `:1291-1350`, `:1888-1908` first test, `:630-651`), `test_migrations.py:518-530`, `test_backfill.py:198`

**Design:**
- `_replace_daily` is NOT changed. Only the `session_usage` list is edited. A text test asserts the statements of `cost_daily` and every other table built by `_replace_daily` are byte-identical to before.
- Temp table `_cli_session_usage_old` (`ON COMMIT DELETE ROWS`): key columns, the six price token columns, `priced_cost_usd`, `price_status` of old rows of usage-bit keys.
- Order inside `_SESSION_USAGE`: (1) COPY old rows to the temp table, gated on `kinds & 16`, covering the key days AND the subagent totals rows of those sessions on any day; (2) the existing DELETE of stale subagent totals rows (on any day); (3) the `_replace_daily` DELETE of the key days; (4) the INSERT. The copy must precede BOTH deletes.
- The INSERT is `INSERT ... SELECT ... GROUP BY`. To fold in the LEFT JOIN with old rows, wrap the aggregate as a subquery first, then join the subquery to the temp table. This is the riskiest edit; the `_SESSION_USAGE` text pins are updated deliberately, never loosened.
- Join: plain equality on the eight key columns (all NOT NULL, one-to-one by the primary key); `IS NOT DISTINCT FROM` on the token constant. One constant `PRICE_TOKEN_COLUMNS` = exactly `input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, cache_creation_5m_tokens, cache_creation_1h_tokens` (the six that enter the price). Not `api_calls`, `thinking_tokens`, `web_*`, durations, `ttft_ms_sum`, `attrs` or `source_cost_usd`: a change only in those keeps the old cost. Identical rows get the old cost and status; any other row gets NULL.
- Restore runs in the main transaction, outside the savepoint, needs no rates. Statements stay parameterless; `RECOMPUTE` stays a `list[str]`.

Test-first: yes — text tests fail until implemented: copy statement index is before both DELETEs and gated on `kinds & 16` (order test); the INSERT column list contains the two cost columns; the INSERT's aggregate is a subquery joined to the temp table; key columns joined by plain equality (unknown stored as `''`, no NULL-key case), token columns by `IS NOT DISTINCT FROM`; `PRICE_TOKEN_COLUMNS` has exactly the six and excludes the listed others; no `$n` in any `RECOMPUTE` statement; other `_replace_daily` tables' statements unchanged; `test_migrations` written-columns test passes; the old "leaves the cost columns empty" test is inverted.

- [ ] Update pinned tests first, see failures; implement; run: `poetry run pytest tests/codemie/repository/cli_analytics/postgres/test_rollups.py tests/codemie/repository/cli_analytics/postgres/test_migrations.py tests/codemie/repository/cli_analytics/postgres/test_backfill.py -n0`

### Task 4: Rates union, day pricing pass in a nested savepoint, refresher wiring

**Files:**
- Modify: `session_sort_keys.py:248-264` (names union), `rollups.py:2572-2622` (`_write_sort_keys`, `_derive_sort_keys`), new `DAY_PRICING_SQL` in `cost_row_sql.py`
- Test: `test_rollups.py:157-166`, `test_rollups_empty_catalog.py`, new `test_day_pricing_pass.py` (fake connection, unit)

**Design:**
- `DAY_PRICING_SQL`: UPDATE of `session_usage` rows of `_cli_rollup_keys` with `kinds & 16`, only `price_status IS NULL`, using the shim and `RATES_JOIN` on the row's own model name, same `$rate_*` arrays and the same rates mapping as the group statement.
- It runs in its OWN nested savepoint (`async with conn.transaction()`) inside the existing sort-key savepoint, after the group write. A failure of the day pass is caught and logged there: it does not roll back the group costs and sort keys of the batch and does not unstamp them (readers would otherwise fall to the slow live path). The restore of old costs stays in the main transaction (Task 3).
- Rates: version read first, then one `rates(names)` call for the union of `MODEL_NAMES_SQL` names and the distinct `session_usage.model` (empty name for NULL) of the rewritten usage-bit keys. A name absent from the mapping counts as all-None rates, never an error.
- The refresher passes `price_now=True`; backfill, reprice and CLI callers (`maintenance.py:353-418`, `sort_keys_cli.py:158,175`) are untouched.

Test-first: yes — fake-connection and text tests: the refresher's group call carries `True` beside the `$4` pin (`executed_args[-5][3] == "v-now"`); other callers pass `False`; the name union contains a day-only plain name when the group has the route name (day row not `unpriced`); a missing name maps to all-None rates; the pricing UPDATE touches only `price_status IS NULL`; failure cases (a) empty catalog, (b) no rates configured, (c) pricing UPDATE forced to raise: the restore statement is untouched, the group write is not rolled back, no unstamp is issued in case (c), nothing raises; cases (a) and (b) follow the existing empty-catalog path.

- [ ] Write tests, see failures, implement, run: `poetry run pytest tests/codemie/repository/cli_analytics/postgres/test_rollups.py tests/codemie/repository/cli_analytics/postgres/test_rollups_empty_catalog.py tests/codemie/repository/cli_analytics/postgres/test_day_pricing_pass.py tests/codemie/repository/cli_analytics/postgres/test_maintenance.py tests/codemie/repository/cli_analytics/postgres/test_session_sort_keys_enable.py -n0`

### Task 5: Documentation

**Files:**
- Modify: `.ai-run/guides/integration/cli-analytics-storage.md` (Money section and the session tables)

Test-first: no — documentation only. Verify with grep, not a test.

- [ ] Update the guide: the four cost columns (`session_usage` and `session_model_groups` `priced_cost_usd`, `price_status`) are now filled by the refresher on day rows and group rows; the frozen rule (a catalog change, `reprice_cost_keys`, backfill and a recompute with unchanged price tokens do not change a stored cost); NULL status means "price live as today"; one small table of the four prices (`session_dims.cost_key`, day cost, group cost, live `priced_groups`) with freezing rule, rounding and name key for each; the known differences (clamp scope, rounding, row set, route names, retention, catalog skew). Remove the Stage A-C text saying nothing fills the columns yet.
- [ ] Verify: grep the guide for `priced_cost_usd` and `price_status` (present) and for "nothing fills" / "not filled yet" style text (absent).

### Task 6: Two live files, run once at the end

**Files:**
- Create: `test_live_cost_frozen.py`, `test_live_cost_raw_driven.py` (small, throwaway schema)
- Modify: `test_live_price_meta.py:233-271`: delete the two "keeps the cost columns null" tests (replaced by the new files); leave the rest.

Test-first: yes — the live tests fail before Tasks 2-4.

- [ ] `test_live_cost_frozen.py`, one seeded session priced at P0 through the refresher: (1) change rates to P1, run `reprice_cost_keys`, `backfill_session_sort_keys`, `backfill_model_groups` and a recompute with no token change: no stored cost or status changes, day or group (values, and `xmin` for groups); (2) carry-over: a row with unknown speed/geo/scope/agent stored as `''` keeps cost and status, a row whose price tokens changed is priced at P1, a row where only `api_calls` changed keeps its cost; (3) NULL backfill: a group created by backfill has NULL cost, an existing NULL group stays NULL, a non-flag write over a priced group with changed tokens sets NULL; (4) catalog skew: add an event on one day after P0 to P1, the other day stays P0 and the group is P1.
- [ ] `test_live_cost_raw_driven.py`: real events through ingest and `RollupRefresher.refresh()` with `set_rates`; assert stored day and group costs and statuses; include one Bedrock route request whose day row carries the plain name: difference equals (route price minus plain price) times tokens within 1e-9, day row not `unpriced`; then one empty-catalog refresh (`EMPTY_RATES_VERSION`) with a changed row: that row stays NULL, no raise, old costs of identical rows kept.
- [ ] Run once, at the very end: `poetry run pytest tests/codemie/repository/cli_analytics/postgres/test_live_cost_frozen.py tests/codemie/repository/cli_analytics/postgres/test_live_cost_raw_driven.py -n0` with `TEST_LOCAL_PG_URL` pointing at the `postgres` container.

### Optional last step: write amplification (run only if the user asks)

Spec Risks ask for rows per batch, dead tuples and WAL for the second UPDATE on `session_usage` before and after, on a copy of production data. Not a task, no Test-first line, not run unless the user asks. Also record in the Stage D risk one line: which consumer needs day-level cost and when the day columns can be dropped.

## Risk notes

- **Frozen `unpriced`:** a day row priced `unpriced` stays frozen (`price_status` not NULL, cost NULL) even if the model is added to the catalog later, until its own price tokens change, for example a new model released before the catalog update. Readers price live for it. No code change.
- Old pods in a rolling deploy rewrite day rows with NULL cost.
- Catalog skew between day rows and group rows (Task 6 scenario 4); Stage D must choose one source.
- The day pass is a second write of each rewritten day; write amplification is unmeasured (optional step).
- A proxy-backed catalog may call out during the open transaction; cold-catalog cost unmeasured.

## Self-review notes

- Negative constraints: editing `cost_terms` (Task 1 digest test); editing `_replace_daily` (Task 3 unchanged-tables test); a rate change rewriting a group (Task 2 WHERE test); pricing failing ingest or unpricing the batch for a day-pass failure (Task 4); writing 0 for unpriced (Task 1); fill-in or repair job, reader changes, `price_meta`, upsert rebuild (no task, by design); commits and unrelated files (Global Constraints).
- Coverage: spec criteria 1-5, 12 by unit/text tests (Tasks 1-4); 6, 8-11 by live file 1; 11 and the Bedrock and empty-catalog cases by live file 2; 7(b)(c) by Task 4 fakes; 13 by Test policy; 14 by Global Constraints; documentation by Task 5.
