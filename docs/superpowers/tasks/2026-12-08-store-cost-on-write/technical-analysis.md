# Technical Research

**Task**: cli-analytics rollups session_sort_keys cost pricing (EPMCDME-17196, Stage B: store cost on write)
**Generated**: 2026-12-08
**Research path**: filesystem

---

## 1. Original Context

Repository: C:\Repositories\codemie (CodeMie API, Python). Story EPMCDME-17196. Work on the CURRENT branch EPMCDME-17196_cost-columns-and-meta. Background spec: docs/superpowers/specs/2026-12-07-cli-cost-persistence-design.md. Stages A and C are DONE (commit 0ff30118d2 adds migration a1c1a0000023 with five empty nullable columns: session_usage.priced_cost_usd numeric(20,9) and session_usage.price_status text, session_model_groups.priced_cost_usd numeric(20,9) and session_model_groups.price_status text, session_dims.price_meta jsonb). Do not read the untracked folder docs/superpowers/tasks/2026-12-06-epmcdme-17196-b1-backend-cli-cost.

THE GOAL: store the price in the database at the time the data is written, at the CURRENT prices of the CodeMie catalog. Nothing is priced inside the CLI's HTTP request. A CLI request only saves raw events and marks (day, session) keys dirty. The background RollupRefresher then recomputes those keys, and in the same transaction it must write the cost next to the tokens, priced with the catalog that is current at that moment (CatalogPricer / llm_service catalog: LiteLLM proxy model_info, or the YAML config; resolved by lookup_cost_config / model_rates_for; the catalog has NO price history and no dates). The stored cost is frozen afterwards: a catalog change alone, reprice_cost_keys, backfill and a recompute with unchanged tokens must not change it. One new usage event for a day reprices that WHOLE day's rows at today's catalog; a new event that changes the tokens of a model in a session reprices the whole group row (all days of that model in the session). Price per individual request, price_meta pricing (Step 3), reading the stored cost in any endpoint or page (Stage D), Control Plane, CLI and UI are NOT in scope.

WHAT TO BUILD (Stage B): fill session_usage.priced_cost_usd and price_status for the day rows rewritten by the daily _SESSION_USAGE rebuild, and session_model_groups.priced_cost_usd and price_status in the mg_upsert statement of session_sort_keys.py, in the same transaction, with the same rates and the same SQL expression as the existing cost_key (cost_key_sql.cost_terms, rounded to 9 decimals, rates resolved before the write with the rates_version as _derive_sort_keys does). Status: priced (zero tokens = priced 0), partial (a used token kind has no rate: cost understated), unpriced (no usable rate: cost NULL, never 0), same rules as CatalogPricer.price_flagged. Pricing must never fail the ingest: on failure or an empty catalog (EMPTY_RATES_VERSION) the columns stay NULL. Tests prove day rows and group rows agree on realistic cases (cache writes with and without a 5m/1h split, subagent totals-only rows, a plain model, a Bedrock route name, an unpriced model, NULL token columns) and document the known differences.

(Note: an earlier analysis was deleted at the user's request; researched from scratch. The caller also asked for file:line evidence on eight specifics: (1) write path, (2) every writer, (3) group vs row pricing, (4) rates_version dependents, (5) pinning tests, (6) retention/rebuild, (7) how rates reach the daily rebuild, (8) model names. Do not decide the design.)

All paths below are under `src/codemie/repository/cli_analytics/postgres/` unless prefixed.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: mark keys dirty at ingest, no pricing in the request.**
- `dirty.py:142` `_mark_usage`: a usage request marks `LOG_FACTS | USAGE_FACTS` (+`SESSION` when it has a session id) for its day, plus a neighbour day near midnight (`_mark_near_midnight`). `RollupFamily` bits at `dirty.py:33-38` (LOG=1, DIMENSIONS=2, SPAN=4, METRIC=8, USAGE=16, SESSION=32). `agent.subagent.usage` hooks mark USAGE (`dirty.py:206`).
- `ingestor.py:589-590` re-sent records are dropped by the ledger (`_LEDGER_SQL`, `_keep_fresh`) before any marking; `ingestor.py:599-605` `dirty_keys(stored)` then `_write_dirty` upserts `rollup_dirty` (`_DIRTY_SQL` `ingestor.py:241`, `ingestor.py:382`). Ingestor writes neither `session_usage` nor `session_model_groups` (grep: no hit in ingestor.py).

**Purpose B: claim and recompute keys (the transaction the cost must live in).**
- `rollups.py:2495` `claim` reads `_READ_KEYS` (`rollups.py:2216`, oldest due keys, no locks); `rollups.py:2499` `recompute` splits/defers on `_REJECTED_DATA` (`rollups.py:117`) and timeouts.
- `rollups.py:2544-2570` `_recompute`, one `conn.transaction()`: `SET LOCAL statement_timeout`/lock_timeout; `CREATE TEMP TABLE IF NOT EXISTS _cli_rollup_keys (day, session_id, kinds, version) ON COMMIT DELETE ROWS` (`rollups.py:2230`, `_KEYS` at 183) and `_cli_requests` (`rollups.py:327`); `_LOAD_KEYS` (2234, unnest of 4 arrays); `ANALYZE`; `for statement in RECOMPUTE: conn.execute(statement, timeout=...)` (2560-2561, **no bound parameters**); `update_session_derived`; `derive_session_activity`; `_write_sort_keys` (2567); `_touch_user_rollup_days` (2568); lock/release/restamp keys (2569-2570).
- `RECOMPUTE` (`rollups.py:1953`) = `_BUILD_REQUESTS` (618, fills `_cli_requests` incl. `model`, `model_name`, `cache_5m`, `cache_1h`, `cache_creation_tokens`), `_COST_DAILY` (861), `_SESSION_USAGE` (778), `_SESSION_USAGE_HOURLY` (825), then other families.
- `_SESSION_USAGE` (`rollups.py:778-819`) is a `list[str]` of 3 static f-strings, no `$n`: `[0]` DELETE of stale subagent totals rows (on any day); `[1:]` from `_replace_daily` (`rollups.py:296-301`): `DELETE FROM session_usage t USING _cli_rollup_keys k WHERE k.kinds & 16 <> 0 AND t.day = k.day AND t.session_id = k.session_id`, then `INSERT INTO session_usage (session_id, day, model, speed, inference_geo, scope_kind, scope_name, agent_id, input_tokens, cache_creation_5m_tokens, cache_creation_1h_tokens, cache_read_tokens, output_tokens, api_calls, source_cost_usd, cache_creation_tokens, thinking_tokens, web_search_requests, web_fetch_requests, api_duration_ms, ttft_ms_sum, attrs)` (explicit list at 788-791) `SELECT ... FROM (_cli_requests UNION ALL _TOTALS_ROWS) x GROUP BY session_id, day, coalesce(model,''), speed, inference_geo, scope_kind, scope_name, agent_id`. The two cost columns are not in the list, so a rebuilt row has NULL cost.
- `rollups.py:2572-2604` `_write_sort_keys`: sessions = keys with `kinds & _SORT_KEY_BITS` (`rollups.py:892` = LOG|USAGE|SPANS|SESSION). When `self._rates` and `self._rates_version` are set (`set_rates` 2488; wired by `runtime.py:112,125`, `cli_analytics_jobs.py:173-174`), it runs `_derive_sort_keys` inside a **savepoint** (`async with conn.transaction()`, 2587) catching `Exception` (2589). If it returns False or raises: `unstamp_session_sort_keys` (2599, `session_sort_keys.py:267`, only stamped rows) and a warning with the error.
- `rollups.py:2606-2622` `_derive_sort_keys`: `version = self._rates_version()` read **before** rates (2615); `version == EMPTY_RATES_VERSION` returns False (2616); reads classifier names for sessions whose names `update_session_derived` did not read (2618-2620); calls `derive_session_sort_keys(conn, sessions, all_names, self._rates, version, timeout)` (2621).
- `session_sort_keys.py:248-264` `derive_session_sort_keys`: `rates(await session_model_names(...))` (263; `MODEL_NAMES_SQL` 235 = distinct `g.model_name` of `model_token_groups(normalized=False)`) then `update_session_sort_keys` (201-231). That executes `SORT_KEYS_SQL` with `$1` ids, `$2/$3` (session,name) pairs, `$4` rates_version, `$5` rate_models, `$6..$10` the five `rate_*` arrays (`_RATE_ARGS` 64; `_numbered` 67-70 replaces `$rate_*` placeholders longest-first; `rates_params` `cost_key_sql.py:136` makes float8 arrays, one entry per unique `ModelRates.model`, None for a missing rate).
- `SORT_KEYS_SQL` (`session_sort_keys.py:100-198`): CTEs `sel`, `g AS MATERIALIZED` (`cost_groups_cte`, `cost_key_sql.py:193`), `nm`, `ck` (= `cost_key_from_groups_sql`, `g` LEFT JOIN `RATES_JOIN` GROUP BY session, `round(sum(cost_terms)::numeric, 9)`), `mu` (models, `kind_mask_sql` masks), `calls`, `raw`, `facts` (rates_version `$4`, `model_groups_rev` 1 / NEVER / NULL when oversized), then data-modifying CTEs `mg_upsert` (153-178) and `mg_delete` (179-184), final `UPDATE session_dims`. `mg_upsert` inserts one row per `g` row joined to `facts` (rev = 1) and `session_dims`; columns inserted: session_id, model_name, normalized_model_name, six token sums, has_cost_daily; `ON CONFLICT (session_id, model_name) DO UPDATE SET ... WHERE <any of 8 columns IS DISTINCT FROM EXCLUDED>` (170-177). `g` is not joined to rates inside `mg_upsert` today; only `ck` joins `RATES_JOIN`.
- `session_dims` change-detect: final UPDATE rewrites only when a value differs (191-198).

**Purpose C: price one (session, model) group — the existing price expression.**
- `cost_key_sql.py:149` `cost_terms()`: per kind `CASE WHEN tokens > 0 THEN tokens::float8 * coalesce(r.col, 0) ELSE 0 END`, summed; kinds from `kind_masks.py:26-35` `KIND_TOKENS`: input, output, cache_read, cache_write = `5m + unsplit` after clamp, cache_write_1h; clamp `_CACHE_1H = least(coalesce(1h,0), g.cache_creation_tokens)`, `_CACHE_5M = least(coalesce(5m,0), creation - 1h)`.
- `cost_key_sql.py:159` `unpriced_test()` = OR of `(tokens > 0 AND r.col IS NULL)`; `:170` `priced_test()` = OR of `(tokens > 0 AND r.col IS NOT NULL)`; `kind_masks.py:40` `kind_mask_sql`; `cost_key_sql.py:207` `kind_flags_from_groups_sql` = `bool_or(tokens > 0)` per model.
- `grouped_cost_sql.py:157-160` `priced_groups_cte` (the reader) already computes per group `round((cost_terms())::numeric, 9) AS cost`, `unpriced_test() AS unpriced`, `priced_test() AS has_rate` over `g ... RATES_JOIN` — the same trio the new columns need, per (session, model_name) group. Readers of it: `grouped_cost_sql.py` (9 hits), `reader.py` (20 hits).
- Python twin `service/analytics/handlers/coding_agent_pricing.py`: `kind_tokens` 190, `_kind_rates` 199, `_has_usable_rate` 146 (zero input and output and no positive cache-read = no price), `model_rates_for` 210 (returns all-None `ModelRates` for no entry or unusable rate), `CatalogPricer` 218, `price_flagged` 249 returns `(total, missing)`: `missing` = any kind with tokens > 0 and (no catalog entry or rate None); kinds with tokens <= 0 skipped; `prices_some_usage` 270 = some used kind has a non-None rate (zero rate counts).

**Purpose D: resolve rates and version.**
- `service/analytics/cli_analytics_jobs.py:138` `model_rates_by_name(names)` = `{name: model_rates_for(name)}`; `:144` `catalog_rates_version()`; `:173` `RatesVersionProvider(catalog_rate_fingerprint).current` (`rates_version.py:52`, hashes again only when the fingerprint changes); `coding_agent_pricing.py:156` `catalog_rate_fingerprint` (every catalog entry with names and tariff, route map prices, `PRICING_LOGIC_VERSION`; empty catalog gives an empty set). `rates_version.py:49` `EMPTY_RATES_VERSION = rates_version({})`.
- `ports.py:183` `ModelRates(model, input, output, cache_read, cache_write, cache_write_1h)` all optional floats; `ports.py:199` `RatesFor = Callable[[Iterable[str]], Mapping[str, ModelRates]]`.
- `lookup_cost_config` (`coding_agent_pricing.py:75`): route map first for names containing `/` (`_route_cost` 111), then catalog tiers raw / unwrapped / normalised, then aliases. Catalog source `llm_service.get_all_llm_model_info()` (`llm_service.py:98`), `catalog_source()` 117, `get_route_cost(s)` 121/127.

**Purpose E: every writer of the two tables.**
- `session_usage` day rows: only `_SESSION_USAGE` in `RECOMPUTE` (rollups.py:778). Also deleted by `maintenance.py:90,604-619` `_orphan_purge` (`day < cutoff` for sessions with no `session_dims` row) and `session_purge.py` (child tables from `maintenance._SESSION_CHILDREN`, line 67).
- `session_model_groups`: only `SORT_KEYS_SQL` (`mg_upsert`, `mg_delete`), reached through `update_session_sort_keys` -> `derive_session_sort_keys`, whose callers are (a) `RollupRefresher._derive_sort_keys` (rollups.py:2621), (b) `_derive_isolating` (`session_sort_keys.py:341`) used by `_derive_pending` (353) for `backfill_session_sort_keys` (386, `_PENDING_NULL` 285), `reprice_cost_keys` (403, `_PENDING_STALE` 286) and `backfill_model_groups` (453, `PENDING_GROUPS` 424). Callers of those: `maintenance.py:353-391` `_backfill_session_sort_keys` (backfill, then reprice, then auto-enable), `maintenance.py:393-418` `_backfill_model_groups` (one batch per run: `max_batches=1`, line 410), `sort_keys_cli.py:158` `_price_sessions` (`backfill`, `reprice`), `sort_keys_cli.py:175` `_backfill_groups`. `rollups.py:backfill.py` (module `backfill.py`) only queues dirty keys (`mark_dirty`, `_MARK_RANGE` 2349) for the refresher; it writes neither table itself.
- No writer other than these two statements exists for the new columns; all of (a)-(b) share the one `SORT_KEYS_SQL`, so a change to `mg_upsert` reaches refresher, backfill, reprice and CLI alike. The day-row columns are reached only by the refresher's `_SESSION_USAGE`.

**Group backfill of a session with no group rows (specific 2).** `PENDING_GROUPS` (`session_sort_keys.py:424-428`) = `(rates_version IS NULL AND classifier_names IS DISTINCT FROM oversized)` OR `(rates_version IS NOT NULL AND model_groups_rev IS DISTINCT FROM 1 AND ... <> NEVER)`. Such a session goes through `SORT_KEYS_SQL`; `mg_upsert` has no conflict for it, so it **inserts all its group rows** (if it has a `session_dims` row and `facts.model_groups_rev = 1`). A cost expression that takes `EXCLUDED` for a new row would price it with the catalog of the backfill run, whatever the age of its data. Rows that exist with unchanged tokens fall through the `WHERE` of the conflict clause (170-177: tokens, normalised name, `has_cost_daily` only), so they are not touched and keep NULL cost. Sessions become pending: new sessions (ingest writes them unstamped); sessions unstamped by `_write_sort_keys` (rollups.py:2599, on failure or empty catalog); by `maintenance.py:70-77,496-502` before a `cost_daily`/hourly/skills partition drop; by `enable_session_sort_keys`/`auto_enable` stamp nulling (`session_sort_keys.py:488,508-529`); by `_mark_skipped` (309); and all sessions at a `MODEL_GROUPS_REV` bump.

### Decisions Already in the Code

- **Rates resolved outside SQL, bound as arrays**, then the same terms: `rates_params` + `RATES_JOIN` (`cost_key_sql.py:183-188`). Convention for adding rate-dependent SQL: join `r` on `r.model_name = g.model_name` (raw name). No recorded alternative.
- **Version read before rates** (rollups.py:2615; docstring `session_sort_keys.py:256-259`): a catalog change in between leaves an older stamp, never a new stamp on old prices. Cost columns carry no stamp; `price_status` is the only per-row marker.
- **Sort-key write is optional and isolated**: savepoint + `except Exception` + unstamp (rollups.py:2581-2604); the comment says a failure there must not abort the rollup nor cost a key its retries. The day-row rebuild is not isolated: it is in `RECOMPUTE`, in the main transaction; a data error there goes through `_REJECTED_DATA` splitting and drops the key (`_drop`, 2636).
- **Whole-day delete and re-insert** per USAGE-bit key (`_replace_daily`, 296-301); the day rebuild never updates in place. Old row values are gone at the DELETE.
- **Change-detect writes** for `session_model_groups` (conflict `WHERE ... IS DISTINCT FROM`) and `session_dims` (final UPDATE `WHERE`): unchanged recompute writes nothing; tests assert xmin stability (`test_live_session_model_groups_backfill.py:138-144`).
- **Token model**: one grouping `model_token_groups` (`cost_key_sql.py:107`) = `cost_daily` rows + `session_usage` rows with `attrs->>'token_source' = 'subagent_usage'`, `coalesce(u.model, '')` as `model_name`, `coalesce(tokens, 0)` for the four base counts, 5m/1h left NULL (`_token_rows`, 83-104). Raw name not normalised for the rates join (`normalized=False` at the cost key).
- **Empty catalog is refused everywhere** priced work starts: `rollups.py:2616`, `maintenance.py:362,401`, `sort_keys_cli.py:153`.
- **Rows deleted by retention carry their stamp** (`_SORT_KEY_SOURCES`, `maintenance.py:70`): the sessions of a dropped `cost_daily` partition are unstamped so they re-derive. `session_usage` is not in that set.
- **Stored data is tokens-only by design today** (migration 013 doc: "Tokens only: a rate change invalidates nothing"); the new columns are the first rate-dependent stored values besides `session_dims.cost_key`.

### Task Statements Checked Against the Code

- "A CLI request only saves raw events and marks keys dirty": **holds** (`ingestor.py:599-605`; no pricing import in ingestor.py/dirty.py).
- "RollupRefresher recomputes ... in the same transaction ... priced with the catalog current at that moment": **holds for sort keys** (rates resolved inside `_recompute`'s transaction, rollups.py:2615-2621); for the day rows the rates are not available when `_SESSION_USAGE` runs (see below).
- "rates resolved before the write with the rates_version as `_derive_sort_keys` does": **holds** for groups (`derive_session_sort_keys:263` resolves names, then SQL). The name set it resolves is `MODEL_NAMES_SQL` = names of the token groups (cost_daily `model_name` + totals `u.model`); **it does not include `session_usage.model` of request-derived day rows** (see Section 2 "Model names").
- "a catalog change alone, `reprice_cost_keys` ... must not change it": **holds for groups if the new columns stay out of the conflict `WHERE`**: `reprice_cost_keys` re-runs `SORT_KEYS_SQL` for stale-stamp sessions (`_PENDING_STALE`), and `mg_upsert` rewrites a row only when a token/name column differs (170-177). **Holds for day rows**: the sort-key statements never touch `session_usage`.
- "backfill ... must not change it": **groups**: `backfill_session_sort_keys`/`backfill_model_groups` create rows for sessions without any (priced at that run's catalog) and leave existing rows alone (see above); **contradicted for day rows if "backfill" means `backfill.py`**: `mark_dirty` queues keys with the USAGE bit, and `_replace_daily` deletes and re-inserts the day (rollups.py:296-301) — the old cost is gone at the DELETE, so the new row can only be priced again (spec risk "Re-running a date range changes its cost", spec lines 101-102).
- "a recompute with unchanged tokens must not change it": **contradicted for day rows by the statement shape**: every USAGE-bit key rewrites its whole day (also neighbour-day marks, `rollups.py:2372-2387`, `_GROUP_REACH`; retried and restamped keys, `_RESTAMP_KEYS` 2258). Nothing in the day statement compares to the previous rows. **Holds for groups** (change-detect).
- "One new usage event for a day reprices that whole day's rows": **holds as a consequence of the whole-day rebuild** (the rebuild covers every row of the (day, session)).
- "a new event that changes the tokens of a model reprices the whole group row (all days of that model)": **holds** — the conflict `WHERE` fires on token difference and the row is the (session, model_name) sum over all days.
- "Pricing must never fail the ingest; on failure or empty catalog columns stay NULL": **holds as a pattern for groups** (savepoint, 2587; empty catalog 2616); the day-row INSERT is in the unguarded main transaction, so NULL-on-failure there is a property to build. An empty catalog also deletes previously stored day costs (they are rebuilt NULL).
- "same rules as `CatalogPricer.price_flagged`": **partly**: `price_flagged` returns only `(total, missing)` — no `partial` vs `unpriced` split. The split exists as `prices_some_usage` (`coding_agent_pricing.py:270`) and `priced_test()`/`unpriced_test()` (SQL). Mapping, from the code: no used kind -> neither test true -> priced, cost 0; `unpriced_test` false -> priced; `unpriced_test` and `priced_test` -> partial; `unpriced_test` and not `priced_test` -> unpriced (no used kind has a rate). SQL treats a missing rate as 0 in the sum (`coalesce(r.col,0)`), as `price_flagged` skips it.
- "catalog has NO price history": **holds** (`lookup_cost_config` docstring 75-90: "a price is exact or absent"; fingerprint holds only the current catalog).
- "RECOMPUTE pinned by identity": **holds** (tests below).

### Consumers of Changed Contracts

Contracts the task changes: (1) the `_SESSION_USAGE` statements and `RECOMPUTE` list; (2) `SORT_KEYS_SQL` text, its argument numbering and `mg_upsert`; (3) `session_usage` / `session_model_groups` rows (two new columns); (4) possibly the signature of `update_session_sort_keys`/`derive_session_sort_keys`.

- `RECOMPUTE` consumers: `rollups.py:2560`; tests `test_rollups.py:151,384,630-651,711-717,759,775-799,1594`, `test_backfill.py:198` (`sql in rollups.RECOMPUTE`), `test_migrations.py:518-530`, `test_live_session_sort_keys.py:154` (patches `RECOMPUTE` to `[]`).
- `SORT_KEYS_SQL` / `update_session_sort_keys` / `derive_session_sort_keys` consumers: listed under Purpose E; tests `test_rollups.py:157-166,1900-1908`, `test_live_session_model_groups.py` (calls `update_session_sort_keys(conn, [...], {}, {}, _VERSION)` at its line ~112, i.e. empty rates), `test_live_session_sort_keys.py`.
- `session_model_groups` readers: `grouped_cost_sql.py:111-117` `_STORED_ARM` selects named columns only (new columns unseen); `stored_mode.py:64` `GROUPS_STALE_SQL`; maintenance purge `maintenance.py:90,613`; `session_purge.py:67-73` counts rows per child table.
- `session_usage` readers: `cost_key_sql.py:102`, `grouped_cost_sql.py:92,99` (`_token_groups_joined_to_sel` asserts the exact text of `model_token_groups`, raises `RuntimeError` if changed, lines 93-94), `reader.py:829,3024,3549,3862`, `session_page_sql.py:275`, `session_activity.py:57`. All select named columns; none read the new columns (Stage D out of scope).
- `cost_terms`, `cost_key_from_groups_sql`, `session_cost_key_sql`: pinned by SHA-256 digests (`test_cost_key_sql.py:30-37`); also used by `reader.py`, `grouped_cost_sql.py`, `project_totals_sql.py`/page SQL.
- Rate callable contract `RatesFor`/`ModelRates`: `runtime.py:92-125`, `maintenance.py:305-311`, `sort_keys_cli.py:66,158,175`.

### Architecture and Layers Affected

Repository layer `cli_analytics/postgres` (rollups, session_sort_keys, cost_key_sql, maintenance, sort_keys_cli); ports (`ports.py` `ModelRates`/`RatesFor`); service layer supplies rates (`cli_analytics_jobs.py`, `coding_agent_pricing.py`); schema already migrated (`a1c1a0000023`, which says "Nothing writes the cost columns in this revision").

### Integration Points

Catalog: `llm_service` (LiteLLM proxy or YAML) via `model_rates_by_name`; the repository never imports the service layer (rates injected: `cli_analytics_jobs.py:173-174`, `sort_keys_cli.DEFAULT_RATES` 76). Advisory locks: refresher lock, "maintenance" lock for backfill/CLI.

### Patterns and Conventions

Static SQL text built from builders in `cost_key_sql`/`kind_masks`; `$rate_*` placeholders renumbered by `_numbered`; temp tables `ON COMMIT DELETE ROWS` for per-recompute inputs (`_KEYS` 2230, `_REQUESTS` 327); savepoint around optional writes; named-column SQL text tests.

### Specific 3 — group price vs a `session_usage` row (where they can differ)

Facts for both: both are built from `_cli_requests` in the same transaction (cost_daily on LOG bit, session_usage on USAGE bit; `_TRIGGER_BITS` rollups.py:2742-2747).
1. **Clamp scope**: `KIND_TOKENS` clamps the 5m/1h split against `cache_creation_tokens` of the *summed group*; a day row would clamp against its own sums. `least()` is not additive, so Σ row costs differs from the group cost only where a clamp binds or splits are partial (some rows carry a split, some not: 5m/1h sums stay NULL "when no row carries a split", `cost_key_sql.py:89`).
2. **Rounding**: group `round(sum, 9)` vs Σ of rounded day costs (up to 5e-10 per row).
3. **Row set**: a group = all days of `cost_daily` rows (key also has speed, query_source, agent_type, ...) + totals rows; a day row key is (session, day, model, speed, inference_geo, scope_kind, scope_name, agent_id). Non-totals `session_usage` rows are *not* in a group (only `token_source = 'subagent_usage'` rows are), so Σ(all day rows) vs group compares different sets unless cost_daily and session_usage hold the same tokens. Days where only one table has rows (before `session_usage` existed, migration 006; or after `cost_daily` partitions are dropped by retention while `session_usage` stays) differ.
4. **Totals rows**: `_TOTALS_ROWS` (rollups.py:746-772) writes `cache_creation_tokens = coalesce(5m,0)+coalesce(1h,0)` or NULL when both are NULL (752-755), `source_cost_usd` NULL; in the group they are inside the same sum, so for a totals row clamp never binds.
5. **NULL token columns**: `session_usage` token columns are nullable bigint (migration 006: lines 120-124); `_token_rows` coalesces the four base counts to 0 for totals rows; `cost_daily` base counts come from `sum(coalesce(...,0))` (rollups.py:872-873). A row price expression must do the same coalesce.
6. **Name**: see next point.
7. **Float**: SQL multiplies in float8 and rounds numeric(9); Python sums floats; compare with tolerance.

### Specific 8 — model names

- `session_usage.model` = `coalesce(a.model,'')` for matched/transcript rows (the plugin-normalised model) and `coalesce(_normalised_model(b.model),'')` for OTel service/otel-only rows (`rollups.py:636,645,659`); totals rows use `usage[].model` bounded (746).
- `cost_daily.model_name` = `routed_model_name(coalesce(b.model,''))` for matched, `routed_model_name(coalesce(a.model_raw,''))` for transcript-only, raw OTel name for service/otel-only (rollups.py:636-659; comment 634-635, 856-860): the **route** when the request ran on one (e.g. `bedrock/eu.anthropic.claude-opus-4-6-v1`), else the raw name.
- Group `model_name` = `cost_daily.model_name` (or totals `u.model`). `SORT_KEYS_SQL` `mg_upsert` also stores `normalized_model_name(model_name)` (`cost_key_sql.py:32`, SQL twin of `normalize_model` at `coding_agent_pricing.py:41`), used only for display grouping; rates join is on the raw `g.model_name`.
- `model_rates_for(name)` resolves any string: for a route (name contains `/`) the route map price is used first (`_route_cost`), otherwise the plain/alias tiers. A route name and its plain name can therefore carry different `ModelRates` for the same tokens. `MODEL_NAMES_SQL` returns raw group names only; the `session_usage.model` values of request rows are not part of it (they would be if they equal a group name).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/integration/cli-analytics-storage.md` (16 hits for stored cost/model_groups/rates_version): operations of stored keys, switches, maintenance. `.ai-run/guides/integration/cli-analytics-events.md`: event contract. Not read in full; no Stage B text found by grep.
- `docs/superpowers/specs/2026-12-07-cli-cost-persistence-design.md` (read): Step 1 stores the cost per usage record and per-session model total; statuses "fully priced / partly priced / not priced"; "A record with no price is marked not priced, never saved as zero"; Decision 1 recommends recalculating a whole day when new data arrives; risk "Re-running a date range changes its cost" and "days past raw retention keep their stored cost"; Decision 4 (maintenance reprice command) not yet in any step; "the three systems must use the same formula" (1h cache missing rate: CodeMie prices at zero, Control Plane falls back to 5m).

### Architectural Decisions
- Migration `a1c1a0000013` docstring: groups are tokens only, "a rate change invalidates nothing". Migration `a1c1a0000023` docstring: columns empty until a later stage.
- `session_sort_keys.py` module docstring (15-36): stamp and values commit together; overlap of refresher and batch backfill is safe in both orders (row locks, `SKIP LOCKED`).

### Derived Conventions
Optional writes in a savepoint; `Exception` swallowed with warning; empty catalog = refuse; named-column SQL; digests/text tests pin SQL builders.

---

## 4. Testing Landscape

### Existing Coverage (tests under `tests/codemie/repository/cli_analytics/postgres/`)
- `test_rollups.py`: `:151` asserts `conn.executed[-6-len(RECOMPUTE):-6] == RECOMPUTE` (identity/order); `:157-166` `conn.executed[-5] == SORT_KEYS_SQL` and `executed_args[-5][3] == "v-now"` (the rates_version is positional arg index 3, i.e. `$4`); `:384` every `RECOMPUTE` statement has a timeout >= 300; `:286,1291-1350` text of `_SESSION_USAGE[0]/[1:]`; `:630-651` each `RECOMPUTE` statement's gate bits equal its `_TRIGGER_BITS` entry (`rollups.py:2742`); **`:1888-1908` assert the cost columns are ABSENT**: `test_the_session_usage_rebuild_leaves_the_cost_columns_empty` (no `priced_cost_usd`/`price_status` in any `RECOMPUTE` statement) and `test_the_sort_keys_statement_leaves_the_model_group_cost_columns_empty` (not in `SORT_KEYS_SQL`, `mg_upsert`, `mg_delete`; also asserts `"INSERT INTO session_model_groups"` and `"IS DISTINCT FROM"` in `mg_upsert`).
- `test_live_price_meta.py:233-271`: `test_the_session_usage_rebuild_keeps_the_cost_columns_null` and `test_the_stored_model_groups_are_written_with_the_cost_columns_null` (live, assert NULL after refresh, including the second refresh with `rates=True`).
- `test_migrations.py:518-530` every column written by a `RECOMPUTE` `INSERT` is declared by the revisions (`_written_columns`); `:932-936` the cost columns are declared.
- `test_cost_key_sql.py:30-37` SHA-256 digests of `session_cost_key_sql()` and `cost_key_from_groups_sql()`; asserts `unpriced_test` mentions `r.<col> IS NULL`.
- `test_rollups_empty_catalog.py`: empty catalog -> no derive, only `unstamp` statement (`endswith("AND rates_version IS NOT NULL")`); loaded catalog -> derive once, no unstamp.
- `test_backfill.py:185-210` fake connection treats `sql in rollups.RECOMPUTE` as the timeout trigger.
- `test_maintenance.py:508-634`, `test_sort_keys_cli.py`, `test_session_sort_keys_enable.py`: step wiring, args `(rates, version, batch)`, `max_batches=1`.
- Live: `test_live_session_model_groups.py` (stored groups = live groups, `_Seed`, `_stamp` with empty rates), `test_live_session_model_groups_backfill.py` (xmin unchanged on a second derive), `test_live_session_sort_keys.py:145-154` (`_recompute` helper patches `rollups.RECOMPUTE` to `[]`, day rows seeded by hand, `resolver(rates)`/`rates_version(rates)`; compares stored vs today's statements `_todays_cost` 183-190), `test_live_rollup_priced_evidence.py`, `test_grouped_cost_priced_evidence.py`, `test_live_money_stored_source.py`.

### Testing Framework and Patterns
pytest + pytest-asyncio. Live tests skip without `TEST_LOCAL_PG_URL`. **Throwaway schema pattern**: fixture `schema_settings` (`test_live_price_meta.py:71-108`; same in `test_live_migration_cost_columns.py:53`): `Config(PG_URL=..., CLI_ANALYTICS_PG_SCHEMA=f"pm_{uuid}")`, `migrations.run_migrations(settings)`, default partitions created for each partitioned table, `DROP SCHEMA ... CASCADE` at the end. The `_Run` helper (111-139) ingests real events and calls `RollupRefresher.refresh()`, `refresher.set_rates(lambda: _RATES_VERSION, _rates_for)` when `rates=True`. Other live files use `_engine()` on the shared schema with per-test cleanup (`test_live_session_model_groups.py:98-122`).

### Coverage Gaps
No test exercises `model_rates_for` against stored day rows; no test prices a `session_usage` row; no test of a Bedrock route name through the stored groups (route tests exist for readers: `test_live_route_pricing.py`); no test of 5m/1h clamp differences between row and group.

---

## 5. Configuration and Environment

### Environment Variables
`TEST_LOCAL_PG_URL` (live tests); `CLI_ANALYTICS_PG_URL`, `CLI_ANALYTICS_PG_SCHEMA`, `CLI_ANALYTICS_PG_STATEMENT_TIMEOUT_MS` (30 s default, `sort_keys_cli.py:34`); `CLI_ANALYTICS_USER_ROLLUP_ENABLED/_WARM_S` (`cli_analytics_jobs.py:177`).

### Configuration Files
Catalog: LiteLLM proxy `model_info` or YAML config (`llm_service.catalog_source()`); `litellm_config.yaml` at repo root.

### Feature Flags and Deployment Concerns
`session_sort_keys_control.enabled` / `model_groups_enabled` govern readers only (stamp always writes). Refresher timeouts: `_REFRESH_STATEMENT_TIMEOUT`, `_REFRESH_CLIENT_TIMEOUT_S`; `_TIMEOUT_STRIKES` defers/drops a slow key. A rolling deploy runs old pods that rewrite day rows without cost columns (`LEGACY_APPLICATION_NAME` check at `session_sort_keys.py:498-500`, `_AUTO_ENABLE_SWEEP` 505).

---

## 6. Risk Indicators

- Day rows are deleted and re-inserted on every USAGE-bit key (`rollups.py:296-301`); a stored day cost cannot survive a recompute with unchanged tokens unless old values are read before the DELETE. See "Task Statements" (contradicted). Triggers with unchanged tokens exist: `backfill.mark_dirty`, neighbour-day marks, retried keys, restamped keys.
- Keeps an existing mechanism in place: reading the whole-day rebuild as the day-reprice rule keeps `_replace_daily` (rollups.py:296) and every `RECOMPUTE` consumer in Section 2 "Consumers" unchanged in shape.
- `_SESSION_USAGE` is parameterless and in the main transaction (rollups.py:2561); rates exist only after the loop, resolved from `MODEL_NAMES_SQL` which omits request-row `session_usage.model` names. A pricing error on that path is outside the savepoint.
- Options for getting rates to the day rebuild (facts only):
  - (a) extra bound arrays on the `_SESSION_USAGE` statement: `RECOMPUTE` is `list[str]` executed without args (2561); names are known only after `_BUILD_REQUESTS` (statement 0) fills `_cli_requests`; splitting the loop breaks `test_rollups.py:151,759` order/identity asserts and `test_backfill.py:198`; the statement is unguarded.
  - (b) a second UPDATE after the rebuild inside the existing sort-key savepoint, keyed to `_cli_rollup_keys` rows with `kinds & 16` (temp table still present, `ON COMMIT DELETE ROWS`, 2230) and a new names query on `session_usage`: failure rolls back with the stamp and falls to the existing unstamp path; rewrites each row twice in the transaction; `session_usage` is not in `maintenance._REWRITTEN` (line 81, fillfactor 90 only for rollup tables) and has PK + `session_usage_day` index.
  - (c) a temp rates table `ON COMMIT DELETE ROWS` filled before the statement: same name-availability constraint as (a), static SQL can read it without parameters; same unguarded position unless wrapped.
  - Under (b) old costs are already gone (DELETE) — the freeze problem above is independent of the option.
- `mg_upsert` conflict `WHERE` (170-177) governs when a group is repriced: rows pre-dating this stage with NULL cost and unchanged tokens never get a cost through it; `has_cost_daily` or `normalized_model_name` changes also fire the update (and would reprice). New group rows from backfill are priced at the backfill catalog (Section 2, Purpose E).
- `SORT_KEYS_SQL` argument numbering: `$1..$10` (`_RATE_ARGS`), `test_rollups.py:166` pins `$4` position; new bound values must append after `$10` or renumber.
- `cost_terms` / `cost_key_from_groups_sql` digests are pinned (`test_cost_key_sql.py:30-37`): any edit to them breaks the tests; adding builders next to them does not.
- Group vs day rows can disagree (Specific 3): clamp scope, rounding, row set (non-totals rows are not in groups; cost_daily/session_usage days not symmetrical), route vs plain names. Tests must name these as known differences.
- Empty catalog or failure: rebuilt day rows go NULL (previous values deleted); group rows keep the old value (the conflict `WHERE` does not fire when sort keys are skipped). Asymmetry between the two tables.
- Retention: `cost_daily` partitions drop at raw retention while `session_usage` rows persist until session retention (`maintenance.py:604-619`, `session_purge.py`); a re-derive after the drop shrinks tokens and reprices the group (token change), day rows keep old cost. `_drop_expired_keys` (rollups.py:2644) drops keys older than raw retention without recompute, so those days keep stored values.
- `price_status` vocabulary: no existing constant; `price_flagged` yields only `(total, missing)`.
- Version race: version read then rates resolved (2615 vs 263); no stamp is stored with the costs, so a catalog change mid-run is invisible in the cost columns.
- Live-test and pin updates unavoidable: `test_rollups.py:1888-1908` and `test_live_price_meta.py:233-271` assert the opposite of the new behaviour.
- Old pods during a rolling deploy rewrite day rows with NULL cost.
- Speculative: write amplification on `session_model_groups` if cost is included in the conflict `WHERE`; on `session_usage` if a second UPDATE pass is used (it has no fillfactor setting in `_REWRITTEN`).

### Open questions (for brainstorming)
1. How to keep a day's stored cost across a recompute with unchanged tokens when the statement deletes it (Task Statements). What counts as "unchanged" for a day (per-row tokens, day total)?
2. Does "backfill" in the freeze list include `backfill.py` re-runs (spec line 101 says they reprice)?
3. Should existing group rows with NULL cost and unchanged tokens be filled by a later pass, and at what catalog?
4. Which `price_status` strings and how a zero-token row, a row with no model (`''`), a negative sum are encoded.
5. Which rates name resolves a day row: `session_usage.model` or the group name; and whether names outside `MODEL_NAMES_SQL` must be resolved.
6. Whether a pricing failure for day rows must leave previously stored values or NULL.

---

## 7. Summary for Complexity Assessment

Layers: repository SQL (rollups `_SESSION_USAGE`, `SORT_KEYS_SQL`/`mg_upsert`, `cost_key_sql` builders), the refresher transaction wiring in `rollups.py` `_recompute`/`_write_sort_keys`, and the rates supply (already injected, `RatesFor` + version provider). The group side has a ready template (`priced_groups_cte`: `round(cost_terms,9)`, `unpriced_test`, `priced_test`) and one choke point (`mg_upsert`) that every writer shares (refresher, backfills, reprice, CLI). The day-row side touches a static, parameterless, unguarded statement in a pinned `RECOMPUTE` list, with no existing way to hand it rates.

Novelty: stored values that depend on the catalog (first besides `cost_key`) and a freeze rule that conflicts with the delete-and-reinsert day rebuild; three ways to deliver rates to it, each with different test and guard consequences. Group vs row price agreement has named structural differences (clamp scope, rounding, row set, route vs plain names, retention asymmetry).

Tests: strong live and text coverage around the touched statements (pinned by identity, order and text; two tests assert the cost columns absent and must be rewritten), a ready throwaway-schema live pattern (`schema_settings`) and a hand-seeded live pattern (`test_live_session_sort_keys.py`). No test prices `session_usage` rows. Key risks: freeze vs rebuild, rates availability for the day statement, backfill pricing new group rows at the backfill-day catalog, NULL-vs-keep behaviour on failure differing between the two tables.

---

## 8. External References

None named by the task beyond the repository spec `docs/superpowers/specs/2026-12-07-cli-cost-persistence-design.md` (resolved and read; relevant facts quoted in Section 3). The untracked folder `docs/superpowers/tasks/2026-12-06-epmcdme-17196-b1-backend-cli-cost` was not read, as instructed.
