# Stage B: store the cost when the data is written (EPMCDME-17196)

## Goal

Save the price next to the tokens, at the moment the background refresher writes them. The price uses the CodeMie catalog that is current at that moment. After that the stored price stays frozen.

Stages A and C are done. Migration `a1c1a0000023` added five empty columns: `session_usage.priced_cost_usd` and `price_status`, `session_model_groups.priced_cost_usd` and `price_status`, and `session_dims.price_meta`. This stage fills the first four. Background: `docs/superpowers/specs/2026-12-07-cli-cost-persistence-design.md`.

## Scope update (2026-12-09)

This spec was written for Stage B only. MR !5102 now carries more than Stage B, on purpose, so that one change gives one consistent price:

- **Stage D is in this MR.** CLI Analytics pages and the `user_day_*` rollups read the stored group cost where a row has one (`price_status IN ('priced','partial') AND priced_cost_usd IS NOT NULL`) and price live where it has none. Where this spec says "nothing reads the stored cost" (behavior 10, Non-goals) it describes Stage B alone; it no longer holds for this MR.
- **The price meta step (Step 3 of the design) is in this MR** (merged from !5108): a session's `price_meta` prices the models it lists, behind a switch that is off by default, with a re-price sweep. Migration `a1c1a0000023` therefore also holds the price meta version columns, the switch columns and the pending-queue index. See `.ai-run/guides/integration/cli-analytics-storage.md`.
- **Control Plane and the CLI keep their own MRs** (Control Plane !402 and !408, codemie-code PR #980). Their changes are not part of this spec.

## How it works today (from the technical analysis)

- A CLI request saves raw events and marks (day, session) keys dirty. It prices nothing (`ingestor.py:599-605`).
- `RollupRefresher._recompute` (`rollups.py:2544-2570`) rebuilds day rows with `_SESSION_USAGE`. It deletes the whole (day, session) and inserts it again (`rollups.py:296-301`). Then, in a savepoint, it writes the group rows through `SORT_KEYS_SQL` / `mg_upsert` (`session_sort_keys.py:153-178`).
- Rates are resolved before the write, with the rates version (`rollups.py:2606-2622`). An empty catalog (`EMPTY_RATES_VERSION`) skips pricing.
- `mg_upsert` is shared by the refresher, the backfills, `reprice_cost_keys` and the CLI.

## Behavior

1. **One cost builder.** One new builder sits beside `cost_key_sql.cost_terms` and does not edit it (its digest is pinned). From one relation it yields the cost (rounded to 9 decimals), the status and the used-kind flag. A small shim presents a day row as a group row: NULL token counts become 0 and the row's model becomes the name. Both `mg_upsert` and the day UPDATE use this builder. Rates are resolved before the write.
2. **Group rows.** `mg_upsert` also writes `priced_cost_usd` and `price_status`. The CASE is: if a token column differs, take the new value when the "price now" flag is set, else NULL. If tokens are equal, keep the old value. The token comparison is null-safe and separate from the existing conflict WHERE, which also fires on name and `has_cost_daily`. A rate change never rewrites a group.
3. **Only the refresher prices groups.** `update_session_sort_keys` gets a keyword argument "price now", default False, appended as `$11` after the rate arrays. The refresher passes True. Backfill, reprice and the CLI do not, so groups they create have NULL cost. A non-flag write over a changed row sets its cost to NULL (the old cost no longer matches the tokens). Existing groups with NULL cost stay NULL until their own tokens change.
4. **Day rows, pricing pass.** After the daily rebuild, a second UPDATE pass fills `priced_cost_usd` and `price_status`. It runs in a nested savepoint of its own inside the existing sort-key savepoint, in the same transaction. It is keyed to the (day, session) keys that carry the usage bit. It touches only rows with no status. It never unstamps by itself. A failure of this pass is logged and rolls back only its own savepoint: the group costs and the sort-key stamps of the batch are kept, and the day rows stay as the restore left them (old cost for identical tokens, NULL otherwise). Each rewritten day is written twice.
5. **Rates for day rows.** `derive_session_sort_keys` reads the rates version first. It then resolves rates once, for the union of the names from `MODEL_NAMES_SQL` (group names) and the distinct `session_usage.model` (empty name for NULL) of the rewritten usage-bit keys. The same mapping and the same version go to the group statement and the day statement. A day row whose name is not a group name (for example a plain name when the group has the Bedrock route name) gets its own rates and is not `unpriced`. A name that is absent from the mapping counts as all-None rates and is never an error.
6. **Carry-over of the old day cost.** In `_recompute`, before the DELETE, only for keys with the usage bit, the old rows' key, token columns, cost and status are copied to a temporary table (`ON COMMIT DELETE ROWS`). The restore runs in the main transaction, outside the savepoint, and needs no rates. It is a pure copy, folded into the rebuild `INSERT ... SELECT` with a LEFT JOIN. The join is plain equality (`=`) on the row key (model, speed, inference geo, scope kind, scope name, agent), because every key column is NOT NULL and a plain equality lets Postgres use a hash join, and null-safe (`IS NOT DISTINCT FROM`) on every token column, which is nullable. A test pins the key columns to the migration's primary key and NOT NULL columns. A row with identical tokens keeps its old cost and status. Any other row comes out with no status. The key column list comes from one constant.
7. **Failure cases.** Because the restore is outside the savepoint, these cases keep the old cost of rows with identical tokens: an empty catalog, no rates configured (backfill refresher), a rates lookup error or timeout, and an error in the pricing pass. In every case new or changed rows stay NULL. Pricing never fails the ingest. The restore is a plain copy of columns the rebuild already writes, so it adds no new pricing error to the main transaction.
8. **A day row is priced by its own model name.** For route-priced models (for example Bedrock) the day row and the group row can differ. This is a known difference, shown by a test.
9. **Status.** `priced`: every used token kind has a rate. Zero tokens is `priced` with cost 0. `partial`: a used kind has no rate, so the cost is understated. `unpriced`: no used kind has a rate. Cost is NULL, never 0. The rules follow `CatalogPricer.price_flagged` (`coding_agent_pricing.py:249`) and the SQL tests `unpriced_test` and `priced_test` (`cost_key_sql.py:159,170`).
10. **`price_status IS NULL` means "price live as today".** Old rows, days past raw retention, rows from older servers, and rows the refresher could not price have no status. There is no fill-in or repair job. In this MR the pages and the `user_day_*` rollups read the stored group cost where a row has one and price live where it has none (see the scope update); Control Plane reads the day rows in its own MR. A row with status `unpriced` has NULL cost but is frozen as unpriced: readers must test the status, never the cost. Every reader treats a NULL status as "price live as today". A day row with no stored status counts as new: when its day is rewritten it is priced at the current catalog.
11. **Frozen means:** a catalog change, `reprice_cost_keys`, backfill, and a recompute with unchanged tokens do not change a stored cost. `reprice_cost_keys` keeps repricing only `session_dims.cost_key`. The structure of the `user_day_*` rollups is unchanged, but their money comes from the same stored-or-live group cost as the pages: a rebuild (when `user_rollup_day_state.rates_version` moves) re-reads the frozen stored costs, so a catalog change alone does not move a frozen session. `session_dims.cost_key` stays as it is. After a price change the session order (by `cost_key`, live rates) and the displayed stored costs can disagree until the sort key follows the stored cost (a tracked follow-up).
12. **One new event reprices more.** One new usage event for a day reprices the rows of that day whose tokens changed or that are new, at today's catalog. A new event that changes the tokens of a model in a session reprices the whole group row (all days of that model in that session).

## Known differences between a day row and a group row

Tests must name each of these:

- The 5m/1h cache split is clamped against the sum of the group, but against its own sums for a day row. The clamp is not additive.
- Rounding: the group rounds the sum once. Day rows round each row (up to 5e-10 per row).
- Row set: a group holds `cost_daily` rows plus subagent totals rows. Other `session_usage` rows are not in a group.
- Route names: a Bedrock route and its plain name can have different rates. The difference equals (route price minus plain price) times tokens, within 1e-9.
- After retention drops `cost_daily` partitions, day rows keep their old cost. A re-derive then shrinks the group tokens and reprices the group.
- Catalog skew: after a catalog change, one new event on one day reprices the whole group but only that day's changed rows. The older days keep the old price, so the day sum no longer equals the group cost. The same happens when a group is deleted and recreated (oversized arrays).

## Acceptance criteria

1. The refresher writes `priced_cost_usd` and `price_status` on rewritten day rows and on group rows, in the same transaction. Both writers use the one shared cost builder and the same rates, rounded to 9 decimals. `cost_terms` is unchanged.
2. Status is `priced`, `partial` or `unpriced`. Unpriced has NULL cost, never 0.
3. A pricing error or an empty catalog leaves ingest and the rollup working. New or changed rows stay NULL. Old day costs of rows with identical tokens are kept.
4. Tests show that day rows and group rows agree on: cache writes with a 5m/1h split, cache writes without a split, subagent totals-only rows, a plain model, a Bedrock route name (difference equals route price minus plain price times tokens, within 1e-9), an unpriced model, and NULL token columns. They also document the known differences above.
5. Rates test: a day row whose model name is not a group name (plain name in the day row, route name in the group) gets its own rates and is not `unpriced`.
6. Carry-over test: a day recompute with unchanged tokens keeps every old cost and status. This includes a row with NULL key columns (speed, geo, scope, agent). A changed row is priced at the current catalog.
7. Failure tests, each with identical tokens and a stored cost: (a) an empty catalog, (b) no rates configured, (c) the pricing UPDATE forced to raise. In all three the old cost and status are kept, and a changed row stays NULL.
8. Backfill test: backfill, reprice and the CLI insert group rows with NULL cost. Existing NULL groups stay NULL until their tokens change. A non-flag write over a priced group with changed tokens (the retention case) sets its cost to NULL.
9. Catalog-skew test: seed at price P0, change the catalog to P1, add an event on one day. The other day stays at P0 and the group is at P1.
10. Frozen-cost live test: after a rate change, `reprice_cost_keys`, backfill and a recompute with no token change, no stored cost changes (day or group).
11. A raw-driven live test: real events go through ingest and `RollupRefresher.refresh()`. It checks the stored day and group costs.
12. The tests that assert the cost columns are absent are inverted: `test_rollups.py:1888-1908` and `test_live_price_meta.py:233-271`. Pinned tests for `RECOMPUTE` identity and `SORT_KEYS_SQL` arguments (`test_rollups.py:151,157-166,759`) are updated, including a test that the refresher passes the flag True next to the `$4` pin. The `cost_terms` and `cost_key_from_groups_sql` digests (`test_cost_key_sql.py:30-37`) stay unchanged.
13. Live tests run once, at the end, on a throwaway schema in the docker container `postgres`. They never run in the real `codemie_analytics` schema.
14. Commits contain only files of this plan. Subjects are `EPMCDME-17196: <Description>`.

## Non-goals

- (Moved into this MR, see the scope update: pricing with `price_meta`, and reading the stored cost on pages.)
- A cost per individual request sent by the CLI, and its intake validation. The backend stores and uses only the session's price list (`price_meta`).
- A one-time history pass that preserves older figures and records progress, and removal of the live pricer and of the catalog-driven maintenance. Both are tracked as separate tasks.
- Storing the cache-read split of the cost. It still uses live rates, capped by the stored total.
- Price per individual request.
- Control Plane, CLI and UI changes.
- A fill-in or repair job for old rows, days past raw retention, or rows from older servers.
- Changing `session_dims.cost_key`, `reprice_cost_keys` (beyond leaving it alone), or the structure of the `user_day_*` rollups.
- Replacing the day rebuild (delete and reinsert) with an upsert.
- Price history. The catalog has none.

## Decisions

- Frozen cost over repricing on catalog change: a catalog change and `reprice_cost_keys` never touch stored costs. — user
- `session_dims.cost_key` stays as it is over aligning it with stored costs: order and costs can disagree until the sort key follows the stored cost (a tracked follow-up). — user
- Day cost in a second UPDATE pass inside the sort-key savepoint over a change to the parameterless rebuild statement: each rewritten day is written twice. — user
- A day row is priced by its own model name over the group's name: route-priced models can differ. — user
- Old rows and rows from older servers stay NULL over a fill-in job. — user
- A rewritten day without pricing keeps NULL for new or changed rows over writing 0. — user
- Group cost as a SET CASE with a token-only guard over adding the columns to the SET list and the guard: a rate change never rewrites a group. — user
- Carry over the old day cost for rows with identical tokens over pricing again on every rewrite. — user
- Identical means every token column equal and the same row key over comparing day totals. — user
- If pricing is unavailable, keep an old day cost over wiping it. — user
- Backfill, reprice and the CLI create group rows with NULL cost over pricing them at the backfill-day catalog. — user
- Existing NULL group rows stay NULL until their tokens change over a later fill-in pass. — user
- NULL stored price means "price live as today" for every future reader. — user
- Keep the delete-and-reinsert day rebuild with a carry-over over replacing it with a change-detect upsert (the smallest change; settled by the user's carry-over decision). Recorded as a follow-up.
- Carry-over restore in the main transaction, outside the savepoint, folded into the rebuild INSERT over restoring inside the pricing savepoint: the savepoint skips, returns early or rolls back exactly when the old cost is needed.
- Rates resolved once for the union of group names and day-row models over a second rates call: both statements see one catalog state and one version.
- `price_status IS NULL` as the "price live" marker over `priced_cost_usd IS NULL`: an unpriced row has NULL cost but stays frozen.
- A non-flag write over a changed group sets the cost to NULL over keeping the old cost: the old cost no longer matches the tokens.
- One shared cost builder with a day-row shim over a separate copy of the expression per statement.
- A "price now" flag on `mg_upsert`, default False, set only by the refresher, over a separate statement.
- Status mapping from `unpriced_test` and `priced_test` over a new Python-side rule.
- A day row with no stored status is priced when its day is rewritten over leaving it NULL until a repair job.

## Risks

- Old pods in a rolling deploy rewrite day rows with NULL cost.
- No stamp is stored with the costs. `price_status` is the only per-row marker. Resolving rates once for both statements removes the split-catalog case inside one run.
- Write amplification on `session_usage`: each rewritten day is deleted, inserted and updated, and the table has no fillfactor setting. The pass touches only rows with no carried status. The plan must measure rows per batch, dead tuples and WAL before and after, on a copy of production data.
- Day rows and group rows can differ (see known differences), including catalog skew. The pages read the group rows and Control Plane reads the day rows, so the two can differ by sub-cent amounts; they are to be reconciled later, together with the question of when the day columns can be dropped.
- A follow-up may replace the day rebuild with a token-only change-detect upsert. That would remove the temp table and the carry-over.
- A proxy-backed catalog may call out while the transaction is open. The cost of the rates lookup on a cold catalog is not measured.
- The primary key and nullable columns of `session_usage` were not read. The plan must confirm that the carry-over join is one-to-one.
