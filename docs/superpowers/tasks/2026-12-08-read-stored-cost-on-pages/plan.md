# Read Stored Cost on CLI-Analytics Pages (Stage D) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** The AI Attribution pages read `session_model_groups.priced_cost_usd` / `price_status` (Stage B) instead of pricing at read time, falling back to live pricing per row.

**Architecture:** One per-row rule, defined once (below), is applied in the single CTE builder `priced_groups_cte(stored=True)` (10 SQL money statements) and in the Python-priced reads (Sessions list, Sessions detail, project funding buckets). Response JSON, `session_dims.cost_key` and sort/project order are unchanged.

**Tech Stack:** Python, PostgreSQL SQL builders, pytest (live tests on a private schema only).

## Global Constraints

- No commits inside tasks. Commit is done by the calling flow using the repo convention. Leave edits unstaged.
- Do not touch `.ai-run/sdlc-factory/doctor.json`, `.codemie/codemie-cli.config.json`, `src/codemie/repository/hosted_applications/filesystem.py`, untracked specs or `docs/superpowers/tasks/2026-12-06-epmcdme-17196-b1-backend-cli-cost`.
- Pages read the stored cost from `session_model_groups` only. Never sum `session_usage` day rows. Control Plane and CLI are out of scope.
- The all-live `priced_groups_cte()` text must stay byte-identical (sha256 pin `test_live_grouped_cost.py:202`); all changes sit under `if stored`.
- Tests: few, narrow. `test_live_*` only on a private/throwaway schema (never `codemie_analytics`), never `make test`, never a wholesale live run; one targeted live run at the end in the docker postgres (localhost:5432).
- Known failing, not ours: test_dirty calendar edges, test_settings, test_sort_keys_cli, test_reader_live_copilot_detail, test_live_foreground_agent_attribution.

## The per-row rule (single definition)

Paths relative to `src/codemie/repository/cli_analytics/postgres/` unless stated.

- **stored row** = `price_status IN ('priced','partial') AND priced_cost_usd IS NOT NULL` (the NOT NULL guard is part of the test, so a damaged row falls to live and `cost` is never NULL). Then `cost = priced_cost_usd`. Otherwise (NULL status, `unpriced`, or a stored status with a NULL cost) `cost = ` the live term `round(cost_terms(),9)` against the request catalog, exactly as today. So `cost` is never NULL and never a silent 0 reaching `sum(cost)`, `_SESSION_COST` / `c.cost > 0`.
- **Flags follow the same split, they are not OR-ed with the live ones** (review fix): `unpriced = CASE WHEN stored THEN price_status = 'partial' ELSE live_unpriced END`. A frozen `priced` row must not turn `cost_incomplete` just because the catalog later dropped the model or a rate; the amount and its flag come from the same source. A stored partial stays flagged, so `cost_incomplete` / `unpriced_models` do not understate.
- `has_rate = CASE WHEN stored THEN (the group has used tokens) ELSE live_has_rate END`; a zero-token priced row stays neither unpriced nor has_rate (`cost_key_sql.py:170-180`). Reuse the used-token expression from `cost_key_sql`; do not re-invent it.
- **Expected effect at rollout (review note):** `price_status` is NULL on every group written before Stage B, and Stage B never refills an unchanged group, so historic sessions keep pricing live. The pages change only for sessions the refresher rewrites after the Stage B deploy; pages and Control Plane agree to the cent only for that data until a separate reprice-range step is decided.
- `cache_read_cost` has no stored column: it stays `round(cache_read_term(),9)` against the live catalog next to the stored cost. Recorded assumption; minor risk that two figures of one row use different catalogs.
- Empty catalog: the writer stores `unpriced`/NULL, so every used kind prices live (cost 0, `cost_incomplete`), identical to today.

## Risks to record (carry into the guide)

- Catalog skew: stored group cost is frozen while `cost_key` order is live; group cost and sum of day costs can differ (accepted).
- Fallback paths (kill switch off, S over `GROUPS_S_CAP`=1000, read error) read the all-live CTE, so totals can differ by path after a catalog change.
- User rollup: `user_rollup_day_state.rates_version` rebuilds re-read frozen stored costs; days built before Stage D hold live-priced money, so vintages can mix.
- `unpriced` rows that became priceable price live with no stored refresh; `partial` rows stay understated by design.
- Rollout: historic groups have NULL status and keep pricing live (see the rule section); the stored cost reaches the pages only for data rewritten after Stage B.
- `cache_read_cost` is live next to a frozen `cost`; after a catalog change the cache-read part can exceed the stored total of its row (tested in Task 4).

---

### Task 1: Stored cost in the `priced_groups` stored arm

**Files:**
- Modify: `grouped_cost_sql.py:111-164` (`_STORED_ARM`, `priced_groups_cte`)
- Test: `tests/codemie/repository/cli_analytics/postgres/test_grouped_cost_stored_read.py` (new, no Postgres)

**Interfaces:**
- Consumes: `cost_terms()`, `unpriced_test()`, `priced_test()`, `cache_read_term()` from `cost_key_sql`.
- Produces: unchanged `priced_groups` column set; `cost`/`unpriced`/`has_rate` follow the rule above when `stored=True`.

- [ ] Add `m.priced_cost_usd, m.price_status` to `_STORED_ARM`; add `NULL::numeric AS priced_cost_usd, NULL::text AS price_status` to the live-token arm of the union (`:134-136`) so both arms have the same columns.
- [ ] In `priced_groups_cte`, build `cost_expr`, `unpriced_expr`, `has_rate_expr` as the live strings by default and override them only inside `if stored:` with the rule's `CASE` forms (reading `g.priced_cost_usd`, `g.price_status`). The `else` branch must emit the same text as today.
- [ ] Test-first (text level): assert the stored CTE contains `priced_cost_usd` and a `CASE` on `price_status IN ('priced','partial')` with the live `round(` term in the ELSE; assert `priced_groups_cte()` has no `price_status`; assert `_priced_q`'s replace (`reader.py:1225-1235`) still finds the live text (the `assert live in sql` holds). Run `test_live_grouped_cost.py` sha256 pin test and `test_grouped_cost_priced_evidence.py`, `test_reader.py -k priced_groups`; update only stored-form expectations (`test_live_grouped_cost.py:472-488` column set).

Test-first: yes — stored CTE text must select the stored cost with live ELSE and the all-live text/sha256 must stay unchanged.

### Task 2: Aggregate safety and parity of the SQL pages

**Files:**
- Test: `tests/codemie/repository/cli_analytics/postgres/test_live_money_stored_cost.py` (new, private schema like `test_live_money_stored_source.py`)
- Modify (only if a test shows a leak): `grouped_cost_sql.py:181-243`, `reader.py:410` (`_SESSION_COST`)

**Interfaces:**
- Consumes: Task 1 CTE through `reader._money_rows`/`get_cost_money`, `_dashboard_money`.

- [ ] One live test with five sessions in a private schema: priced stored, partial stored, unpriced (NULL cost), NULL status, and a stored priced whose catalog rate later changes. Assert via `get_cost_money`: `cost_usd` equals sum of stored (priced, partial) plus live for the other two; `cost_incomplete` true for partial/unpriced; `unpriced_models` lists them; `cost_priced` true when some rate evidence; the stored row keeps its frozen amount after the rate change; a stored `priced` row whose model is then removed from the catalog keeps its amount and does NOT make `cost_incomplete` true; `cache_read_cost_usd` uses the live catalog.
- [ ] Same fixture through `get_overview_money`: a session with stored 0.0 priced is dead (`c.cost > 0` false) and a NULL-stored priced-live session is not dead.
- [ ] Empty-catalog case (empty `rates_params`): writer-style rows `unpriced`/NULL give cost 0 and `cost_incomplete` exactly as the all-live read; assert equality with `priced_groups_cte()` result.
- [ ] **Write this file now, do NOT run it in this task** (live budget): it runs once, in Task 5, together with the other live checks. Keep it to one fixture and at most three tests (the three bullets above); fold the weaker cases into the same fixture instead of adding tests. Inside Tasks 1-4 prove the logic with unit/text tests only.

Test-first: yes — mixed stored/NULL/partial/unpriced aggregate must not understate `sum(cost)`, the dead-session test or the flags.

### Task 3: Stored cost in the three Python-priced reads

**Files:**
- Modify: `reader.py:1593` (`get_session_model_costs`), `reader.py:1623` (`get_session_funding_costs`), `reader.py:3395` (`get_session_detail_model_costs`)
- Test: `tests/codemie/repository/cli_analytics/postgres/test_reader.py` (text assertions, narrow)

**Interfaces:**
- Produces: each row gains optional `stored_cost_usd` (Decimal or None) and `price_status` (str or None); all other columns unchanged.

- [ ] **These three reads have no stored mode today** (review finding): `get_session_model_costs` and `get_session_detail_model_costs` go through plain `_q`, `get_session_funding_costs` too; none opens a repeatable-read transaction or reads `$stale`. Build one small helper beside `_priced_q` that opens the same repeatable-read transaction, reads `_model_groups_mode` once and runs the statement with `$stale` bound; do not copy the logic three times. The detail read is one session: it asks the mode for that single id.
- [ ] LEFT JOIN `session_model_groups m ON m.session_id = g.session_id AND m.model_name = g.model_name` (primary key `(session_id, model_name)`, so one row at most, no duplication) and select `m.priced_cost_usd AS stored_cost_usd, m.price_status`, as `NULL` for sessions in `$stale`. On kill switch / S over cap / read error select `NULL` for both, i.e. all-live. Tokens still come from the live token read.
- [ ] Performance: the window reads are large (hundreds of thousands of sessions). Join the groups table to `sel` the way `_token_groups_joined_to_sel` does, not through `IN (subselect)` (that form was 18 s). Pin that form with a SQL text test. An `EXPLAIN` on the private schema is optional and runs only at the end (Task 5) if the user asks; it is not a per-task step.
- [ ] Test-first: SQL text test that each of the three statements selects both columns, and that the fallback mode yields NULL columns.

Test-first: yes — the three reads must expose stored cost and status, NULL in fallback mode.

### Task 4: Pricers consume the stored cost

**Files:**
- Modify: `src/codemie/service/analytics/handlers/session_money.py:97-122` (`price_session_models`, `cost_available`), `funding_buckets.py:35,166` (`price_bucket_rows`, `pricing_of_rows`); `CatalogPricer` in `coding_agent_pricing.py` only if a helper is the least invasive place
- Test: `tests/codemie/service/analytics/handlers/test_cli_analytics_session_pricing.py`, `test_cli_analytics_funding_buckets.py` (add cases)

**Interfaces:**
- Consumes: Task 3 row keys `stored_cost_usd`, `price_status`.

- [ ] Per row: if `price_status in ('priced','partial')` and `stored_cost_usd is not None`, the row's amount is `stored_cost_usd`; otherwise price live as today (`price_flagged`). Apply the rule's flag semantics: a `partial` row is always reported missing/unpriced; live `missing` is still computed for the flags and for `record_unpriced_from_flags`. Both `by_session`, `by_model`, `cache_read_by_session` (stays live) and project buckets use the same per-row function so Sessions list, detail and funding buckets agree.
- [ ] **`cost_available` and the unpriced bookkeeping must use the same split** (review finding): `cost_available` asks `pricer.is_priced(model)` against the live catalog, so a frozen `priced` row whose model the catalog later dropped would read "no cost" next to a stored amount. Treat a stored `priced`/`partial` row with usage as priced; keep live `is_priced` for the rest. A stored row skips `price_flagged`, so feed `unpriced_by_session`, `pricer.unpriced` (and `record_unpriced_from_flags`) from the stored status (`partial` only), not from the live `missing`; a live `missing` is computed only for non-stored rows.
- [ ] `cache_read_cost` stays live (`pricer.price(... cache_read ...)`). Add a test that it is never raised above the row's stored cost in the output, or record the decision if the UI clamps it (check how `bloat`/`wasted` use it first).
- [ ] Rows without the new keys (mocked rows in existing tests) behave as today; existing 17 + 10 tests must stay green unchanged.
- [ ] Test-first: new cases for stored priced, stored partial (flagged), stored unpriced/NULL (live), and mixed in one session sum; empty catalog keeps `cost_available` false.

Test-first: yes — stored rows use the stored amount, NULL/unpriced rows price live, partial stays flagged.

### Task 5: Guide update and final targeted verification

**Files:**
- Modify: `.ai-run/guides/integration/cli-analytics-storage.md`

- [ ] Add a "Stored cost on read" section: the per-row rule, flags, `cache_read_cost` live assumption, no day-row read, empty-catalog behavior, fallback paths, and the four recorded risks above.
- [ ] Run once, targeted: Tasks 1-4 unit files, then ONE live run (the only one of the whole plan): the new `test_live_money_stored_cost.py` and `test_live_money_stored_source.py` against the docker postgres (localhost:5432, private schema via `TEST_LOCAL_PG_URL`). `test_live_grouped_cost.py` is run only for its sha256 pin test (`-k` on the pin, no database needed if it is a text test); do not run the rest of that file. Run ruff per `.ai-run/guides/quality-gates.md`. Report known unrelated failures separately.

Test-first: no — documentation plus one verification run.
