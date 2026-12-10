# Technical Research

**Task**: cli-analytics priced_groups grouped_cost_sql session_model_groups priced_cost_usd cost read (EPMCDME-17196, Stage D)
**Generated**: 2026-12-08
**Research path**: filesystem

---

## 1. Original Context

Repository: C:\Repositories\codemie (CodeMie API, Python). Story EPMCDME-17196. Work on the CURRENT branch EPMCDME-17196_cost-columns-and-meta. Background: Stage B is DONE and committed (34b764ad51 code, 41d15a9672 artifacts; run docs in docs/superpowers/tasks/2026-12-08-store-cost-on-write/ spec.md and plan.md, read only what you need). Do not read the untracked folder docs/superpowers/tasks/2026-12-06-epmcdme-17196-b1-backend-cli-cost. Do not touch the user's dirty files (.ai-run/sdlc-factory/doctor.json, .codemie/codemie-cli.config.json, src/codemie/repository/hosted_applications/filesystem.py) or untracked specs.

TASK, Stage D: make the CodeMie CLI-analytics pages (the "AI Attribution" tab, UI key `cliAnalytics`, endpoints under v1/analytics/cli-analytics/*) READ the stored cost instead of pricing at read time. Stage B now fills session_model_groups.priced_cost_usd and price_status (and session_usage day rows) when the RollupRefresher rewrites a session. Rule: when a stored cost is present, use it; when it is absent (NULL price_status: old rows, rows written by older pods, days past retention, a group whose tokens changed outside the refresher) price live with the current catalog exactly as today. Status semantics: priced (zero tokens = priced 0), partial (a used token kind had no rate: cost understated), unpriced (stored NULL cost, never 0; readers must price live for it, as Stage B left unpriced rows frozen).

USER DECISION (2026-12-08): each consumer reads the table it already reads. The pages read the stored cost from session_model_groups (priced_groups in grouped_cost_sql.py and the sessions pricing read, about 14 places per the earlier analysis). Do NOT switch the pages to summing session_usage day rows. Control Plane (Stage E) and the CLI are out of scope. Known and accepted: after a catalog change the group cost and the sum of day costs can differ (catalog skew).

Research and report: the exact list of read sites and which ones price per group, per day, per session or per project; where a total mixes stored and live costs (mixed NULL/non-NULL rows in one aggregate must not silently understate: define the rule, e.g. per-row coalesce of stored vs live price); whether response shapes or sort keys change (session_dims.cost_key stays unchanged and still drives sort order); caching or version stamps (rates_version) that interact; which existing tests pin the read-time pricing. Pricing must keep working when the catalog is empty. Keep response JSON shape unchanged unless unavoidable.

Constraints: tests are only narrow unit tests per task; live tests only on a throwaway schema, never the real codemie_analytics schema.

---

## 2. Codebase Findings

Paths below are relative to `src/codemie/repository/cli_analytics/postgres/` (PG) or `src/codemie/service/analytics/handlers/` (H). Line numbers are from the current branch.

### Existing Implementations

**Purpose A: the money of the SQL-priced pages (spend, per-user, per-model, per-repo/project/branch, funding and personal-billed buckets).**
- `grouped_cost_sql.py:120` `priced_groups_cte(stored=False)` is the single builder of the CTE `priced_groups`, one row per (session, raw model). Every SQL money page reads it. Output columns: session_id, model_name, normalized_model_name, "user", project, repository, branch, funding_route, personal_billed, sub_class, has_cost_daily, `cost`, `cache_read_cost`, `unpriced`, `has_rate`.
  - `stored=False`: all-live. Tokens come from `cost_daily` plus subagent `session_usage` rows. `cost` is `round(cost_terms(),9)` against the request's rates (`RATES_JOIN`, bound by `rates_params`).
  - `stored=True` (`:133-140`): two CTEs. `live` is the sessions of `$stale`. `priced_groups` is `_STORED_ARM` (`:111-117`, tokens only from `session_model_groups`, sessions not in `live`) UNION ALL the live token build of `live`. Both arms are then priced by the same expressions (`:157-160`). The stored arm does NOT select `priced_cost_usd` or `price_status` today.
  - The all-live text is pinned by a sha256 (`tests/.../test_live_grouped_cost.py:202`); the stored form is free to change.
- `grouped_cost_sql.py:243` `grouped_cost_sql(groupings)` reads only `priced_groups` columns:
  - `_cells` (`:181`) does `sum(p.cost)`, `sum(p.cache_read_cost)`, `bool_or(p.unpriced)`, `bool_or(p.has_rate)`.
  - It adds zero-money `uname` rows for `p.unpriced` rows (the `unpriced_models` list).
  - `_arm` (`:219`) outputs `cost_usd`, `cache_read_cost_usd`, `session_count`, `unpriced_models`, `cost_incomplete`, `cost_priced`.
  - It needs no change if the CTE keeps its columns.
- Grain per site, all via `priced_groups_cte()`, all per (session, raw model) then summed to the grouping in SQL:
  - `reader.py:1651` `get_cost_money` (/cost: spend, per user, per model, buckets). It runs through `_money_rows` (`:1667`), which sets stored mode, `$stale` and one repeatable-read snapshot.
  - `reader.py:1689` `get_users_money_page`, also through `_money_rows`.
  - `user_rollup.py:476-481` `_money_sql`, also through `_money_rows`. It feeds the start-day rollup with exact `Decimal` and `cost_text`.
  - `reader.py:2261` `_dashboard_money`, called by `get_overview_money` (`:2306`, `exact` for the rollup) and `get_efficiency_money` (`:2314`). It adds `_SESSION_COST` (`:410`, `sum(cost)` per session) for the "dead sessions" row, `c.cost > 0`.
  - `reader.py:2318` `get_repository_ranking`, includes `money` and `ranked` by `coalesce(cost_usd,0)`.
  - `reader.py:2430` `get_branch_ranking`, through `branch_page_sql.py:33`.
  - `reader.py:2469` `get_repository_buckets`.
  - `reader.py:2498` `get_project_buckets`.
  - `reader.py:3108` `get_project_totals`, through `project_totals_sql.py:34`.
  - The seven `_priced_q` callers (`:1225`) swap the live CTE text for `priced_groups_cte(stored=True)` by `str.replace` (`:1233-1235`). They `assert live in sql`.
  - Total: 10 statements, one CTE builder, so one edit point for the SQL pages.

**Purpose B: per-(session, model) money priced in Python with `CatalogPricer` (not via `priced_groups`).** These read tokens only and are never given a stored cost:
- `reader.py:1593` `get_session_model_costs` reads `model_token_groups()` (cost_key_sql.py:107, live from `cost_daily` plus subagent `session_usage`). It is not `session_model_groups`. Consumer: `H/cli_analytics_handler.py:1968` (`_read_details`, Sessions page) then `session_money.py:122` `price_session_models` (`:2034`). It produces `by_session`, `cache_read_by_session`, `by_model`, `unpriced_by_session` and `cost_available` (`session_money.py:97`).
- `reader.py:1623` `get_session_funding_costs` (live token read, plus funding_route, personal_billed, subscription_type per session). Consumer: `cli_analytics_handler.py:1828` (project drill-down), then `funding_buckets.py:35` `price_bucket_rows`, then `buckets()` and `pricing_of_rows` (`:166`) per project. Per-session rows carry `missing` and `priced` flags from the pricer.
- `reader.py:3395` `get_session_detail_model_costs` (one session, gated). Consumer: `cli_analytics_handler.py:2057/2089` then `price_session_models`, and `cost_available` at `:2136`. `get_session_detail_cost` (`:3382`) is tokens only (no money).
- Grain: per (session, raw model) row, summed in Python per session, per model and per project (by session ids). None of these read per-day rows.

**Purpose C: the sort keys and project ordering. They stay live or stored-key as today.**
- `session_dims.cost_key` is written by `session_sort_keys.py:116` `SORT_KEYS_SQL` (`ck`, from `cost_key_from_groups_sql()`). It is read by `session_page_sql.py:217` `stored_cost_key` and `reader.py:2720-2726` `_sort_clause`. Live arm: `cost_key_from_groups_sql()` / `session_cost_key_sql()` and `live_keys` (`:2735`).
- `project_page_sql.py:35-105` orders projects by a live `cost_key_from_groups_sql()` over `g` (`model_token_groups`) and emits the kind flags. This is not a `priced_groups` site.
- `cost_key_sql.py:149-189` `cost_terms`, `unpriced_test`, `priced_test`, `RATES_JOIN` are the one definition of the per-kind terms. They are shared by the writer (`cost_row_sql.py`) and all readers.
- `get_window_model_flags` (`reader.py:1603`) and `kind_masks` feed `CatalogPricer.record_unpriced_from_flags`. This is the page-level `unpriced_models` metadata, derived from token flags against current rates. It is not from stored status.

**Purpose D: what Stage B stores.**
- `cost_row_sql.py:59` `priced_row_exprs`:
  - cost = `NULL` when (`unpriced_test` AND NOT `priced_test`), else `round(cost_terms,9)`.
  - status = `'unpriced'`, `'partial'` (a used kind has no rate but another has one) or `'priced'` (zero tokens included, cost 0).
- Same terms and 9-decimal rounding as the live `cost` column of `priced_groups` (`grouped_cost_sql.py:157`). For `priced` and `partial` rows, stored cost equals the live value at write-time rates.
- Writer: `session_sort_keys.py:169-199` upserts `session_model_groups` with `priced_cost_usd` / `price_status` only when `$11` (refresher). `_frozen_unless_tokens_change` (`:106`): unchanged tokens keep the stored value (a catalog change never rewrites it); changed tokens give the new value for the refresher and NULL for any other writer.
- Day rows: `cost_row_sql.py:90` `DAY_PRICING_SQL` (`session_usage.priced_cost_usd` / `price_status`). No page reads them, and the user decision keeps it so.
- Migration: `external/alembic_cli_analytics/versions/a1c1a0000023_cli_analytics_cost_columns.py`.

### Decisions Already in the Code

- **Stored groups trusted by rates_version stamp, not by catalog version.** `stored_mode.py:64` `GROUPS_STALE_SQL` marks a session stale iff `rates_version IS NULL OR model_groups_rev IS DISTINCT FROM 1`. The group tokens do not depend on the catalog, so a catalog change does not move sessions into `$stale`. A stored group cost is therefore frozen at write-time rates while `session_dims.cost_key` is re-derived on a catalog change (`session_sort_keys.py:319-320`, `_PENDING_STALE`). This is the "catalog skew" the user accepted, and it shows between a page's displayed cost and its sort order.
- **Fallback chain of money reads** (`stored_mode.model_groups_mode`, `reader.py:1260ff` `_model_groups_mode`):
  - kill switch off, S over `GROUPS_S_CAP` (1000) or a read error: whole request on the all-live CTE, which has no stored cost to read.
  - otherwise stored arm plus live arm of `$stale`.
  - Stage D's stored-cost read applies only to the stored arm.
- **Convention: one builder per fact.** The cost terms live in `cost_key_sql`; `cost_row_sql` and `grouped_cost_sql` import them. Tests such as `test_cost_row_sql.py` pin the equality.
- **Convention: `unpriced` and `has_rate` flags drive `cost_incomplete` / `cost_priced` / `unpriced_models`.** `has_rate` is true iff some used (tokens > 0) kind has a rate. A zero-token group is neither `unpriced` nor `has_rate` (`cost_key_sql.py:170-180`). A stored status carries the "unpriced" half but not the "has a rate" half for a `priced` zero-token row. Both must still come out as today. Stored `status` plus the tokens of the stored arm are enough to give the same flags (tokens are selected in `_STORED_ARM`).
- **`cache_read_cost` has no stored column.** It is `round(cache_read_term(),9)` against live rates (`grouped_cost_sql.py:158`). It feeds `cache_read_cost_usd` (bloat, wasted and similar KPIs).
- **Python pricers price per row with no stored input.** `CatalogPricer.price_flagged` returns `(cost, missing)` at the process catalog; `session_money.price_session_models` sums these. `get_session_model_costs` rows carry no cost columns today.

### Task Statements Checked Against the Code

- "Stage B fills session_model_groups.priced_cost_usd and price_status when the RollupRefresher rewrites a session" : holds (`session_sort_keys.py:169-199`, `$11`).
- "NULL price_status for old rows, older pods, a group whose tokens changed outside the refresher" : holds (`_frozen_unless_tokens_change`: NULL on a non-refresher token change). "Days past retention" concerns day rows, which the pages do not read.
- "unpriced = stored NULL cost, never 0" : holds (`cost_row_sql.py:64`).
- "priced_groups in grouped_cost_sql.py and the sessions pricing read, about 14 places" : partly holds. The SQL side is one builder with 10 statements (list above). The "sessions pricing read" is a different mechanism (Python pricing in H/session_money.py and funding_buckets.py, three repo reads). Reading stored cost there means changing three reader selects plus the two Python pricers.
- "session_dims.cost_key stays unchanged and still drives sort order" : holds. Nothing in Purpose C reads `session_model_groups` costs. The cost page sort and project order use `cost_key_from_groups_sql` / stored `cost_key`.
- "Pricing must keep working when the catalog is empty" : holds today. With empty `rates_params`, `RATES_JOIN` yields NULL rates, so every used kind is `unpriced` and cost is 0 with `cost_incomplete`. The writer then stores status `'unpriced'` and NULL cost (`test_rollups_empty_catalog.py`, `EMPTY_RATES_VERSION`). The reader must then price live and get the same as today.
- "Keeps a mechanism in place": the rule "NULL, unpriced rows price live" keeps `cost_terms` / `RATES_JOIN` / `rates_params` in the stored arm, so the reader still needs catalog rates for unstamped, unpriced and partial-NULL groups. `get_cost_models` -> `model_rates_for` (`cli_analytics_handler.py`) stays on every money path.
- Stage B spec/plan were not read; the facts above come from the Stage B code.

### Consumers of Changed Contracts

Changed contract: the stored-arm columns of `priced_groups` (`cost`, `unpriced`, `has_rate`, maybe `cache_read_cost`). Everything that reads `priced_groups` or `gc` sees it:
- `grouped_cost_sql.py:208,214` (`_cells`), the only SQL reader of the CTE's pricing columns.
- `reader.py:410` `_SESSION_COST` (`sum(cost)`, dead-session test `c.cost > 0`), used only in `_dashboard_money`.
- `reader.py:2290-2300` `_gc_part` / `grouped_money` (`:927`): maps `gc` rows to `GroupedMoney`. Response keys stay the same if the CTE columns stay the same.
- `project_totals_sql.py:34-51` and `branch_page_sql.py:33-48` embed the CTE as a string parameter.
- `user_rollup.py:480` stores `cost_usd` as `Decimal` per day cohort. `user_rollup_day_state.rates_version` (`:944`, `:971`, `:1573`) rebuilds a day when the catalog version differs. Rebuilds will now re-read frozen stored costs, so a catalog change rebuilds without moving the money of stored sessions.
- `NULL` handling: `sum(cost)` in `_cells` silently skips NULLs. A stored NULL leaking into `cost` understates without a flag (see Section 6).
- Python pricers (`session_money.price_session_models`, `funding_buckets.price_bucket_rows`, `pricing_of_rows`) consume rows from `get_session_model_costs` / `get_session_funding_costs` / `get_session_detail_model_costs`. Their columns (`session_id`, `model_name`, `normalized_model_name`, token sums, funding fields) are consumed by `token_counts(row)` and the handlers listed above.
- `cost_available` (`session_money.py:97`) and `unpriced_models` metadata read the pricer's `unpriced`, not stored status.

### Architecture and Layers Affected

- Repository SQL builders (`grouped_cost_sql.py` stored arm) and the readers `reader.py` (`get_session_model_costs`, `get_session_funding_costs`, `get_session_detail_model_costs`).
- Service handlers `session_money.py`, `funding_buckets.py`. There is no router change and no response model change.
- Not touched: writer (`session_sort_keys.py`, `cost_row_sql.py`), migrations (columns exist), `cost_key_sql`, project page order SQL, Control Plane, CLI.

### Integration Points

- `CatalogPricer` / `model_rates_for` / `catalog_rate_fingerprint` (`coding_agent_pricing.py:156-270`) are the live-pricing fallback. `rates_version.RatesVersionProvider` is wired in `cli_analytics_jobs.py:173-175`.
- `session_sort_keys_control.model_groups_enabled` / `model_groups_operator_disabled` switch stored-groups reads (`stored_mode.GROUPS_ENABLED_SQL`).

### Patterns and Conventions

- SQL fragments are composed as strings from shared builders and pinned by text tests (`assert "..." in sql`, sha256 of the all-live CTE). Live parity tests compare SQL money to the Python pricer.
- Per the Stage B convention, `priced_row_exprs` is the one definition of cost and status.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/integration/cli-analytics-storage.md` (settings, sizing, operations) and `cli-analytics-events.md`. Not read in depth. `.ai-run/guides/testing/testing-patterns.md` governs tests.
- `grouped_cost_sql.py:26` cites `docs/stories/2026-11-09-cli-analytics-python-load/shared-cost-sql-contract.md` (the shared cost SQL contract). Not read.

### Architectural Decisions
- Inline docstrings: `session_sort_keys.py:106` (frozen cost), `cost_row_sql.py:15-21` (status rule), `stored_mode.py:47-67` (groups validity, caps).

### Derived Conventions
- Stage B left NULL = "price live". Readers do not trust the status to be current with the catalog.

---

## 4. Testing Landscape

### Existing Coverage (tests under `tests/codemie/...`; the ones that pin read-time pricing)
- `repository/cli_analytics/postgres/test_live_grouped_cost.py` (live, sha256 of `priced_groups_cte()` at `:202`, stored/mixed/live parity of `gc` with the Python pricer, `:472-488` stored text and column set). It will need the stored arm's new columns; the all-live text must stay unchanged.
- `test_live_money_stored_source.py` (live, private schema; stored vs live `GroupedMoney` equality; edits `session_model_groups` tokens at `:151`).
- `test_grouped_cost_priced_evidence.py` (text and mapping of `cost_priced`, `has_rate`; no Postgres).
- `test_reader.py:3389` (`priced_groups AS MATERIALIZED` in SQL text).
- `test_cost_key_sql.py`, `test_cost_row_sql.py`, `test_session_sort_keys_cost.py`, `test_live_session_sort_keys*.py` (cost_key terms and the writer; they must stay green because the key is unchanged).
- `test_live_cost_frozen.py`, `test_live_cost_raw_driven.py`, `test_live_cost_rollup.py`, `test_rollups_empty_catalog.py`, `test_day_pricing_pass.py`, `test_rates_version.py` (Stage B writer and freeze rules).
- Handler tier (Python pricing, mocked rows): `service/analytics/handlers/test_cli_analytics_session_pricing.py`, `test_cli_analytics_row_pricing.py` (17), `test_cli_analytics_funding_buckets.py` (10), `test_cli_analytics_handler.py`, `test_cli_analytics_cost_efficiency_parity.py`, `test_projects_parity.py`, `test_cli_analytics_spend_scope.py`, `test_cli_analytics_class_lists.py`.
- `tests/.../support/grouped_money.py` and `aggregating.py` are helpers.

### Testing Framework and Patterns
- pytest. Live tests are skipped without `TEST_LOCAL_PG_URL` and use a private schema (`test_live_money_stored_source.py` header), which satisfies the throwaway-schema constraint.

### Coverage Gaps
- No test reads a stored `priced_cost_usd` on the page path (the stored arm never selects it). There is no mixed stored/NULL/`partial`/`unpriced` aggregate test, and none for the Python-priced reads with stored cost.

---

## 5. Configuration and Environment

### Environment Variables
- `TEST_LOCAL_PG_URL` (live tests only).

### Configuration Files
- DB switches: `session_sort_keys_control` (`enabled`, `model_groups_enabled`, `model_groups_operator_disabled`). `GROUPS_S_CAP = 1000` (`stored_mode.py:50`).

### Feature Flags and Deployment Concerns
- Rolling deploy: older pods write NULL status, so the NULL path must stay price-live (task rule). No new flag exists for the stored cost read.

---

## 6. Risk Indicators

- Speculative: per-row rule in the stored arm. Use stored `priced_cost_usd` when `price_status IN ('priced','partial')`, else the live term, so `cost` is never NULL in `priced_groups`. A stored NULL reaching `sum(cost)` in `_cells` (`grouped_cost_sql.py:203,206`) would understate silently, and `_SESSION_COST` / the `c.cost > 0` test the same.
- Speculative: the flags (`unpriced`, `has_rate`) also differ by source. A stored `partial` or `unpriced` row has no live-equivalent unless the flags are derived from the status plus the stored tokens, or are still computed live. If they stay live while cost is stored, `unpriced_models` and `cost_incomplete` reflect the current catalog while the amount reflects write-time rates.
- `cache_read_cost` has no stored column (`grouped_cost_sql.py:158`): it stays live-priced next to a stored `cost` in the same row. Two figures of one row can then use different catalogs (accepted skew class, but not named by the task).
- The Python-priced reads (Purpose B) do not read `session_model_groups` today. Their rows come from `cost_daily`, so reading stored cost there is a new join and a new row contract, not a rename. `cost_available` and `unpriced_by_session` are computed from the pricer's `missing`, which depends on the live catalog.
- Skew vs sort: stored group cost is frozen across catalog changes (`stored_mode.py:64` trusts groups regardless of catalog version) while `session_dims.cost_key` and `project_page_sql.py` order use the live catalog. After a catalog change the Sessions and Projects pages can show a cost that disagrees with the order of the rows. The user accepted this.
- Fallback paths (kill switch off, S over cap, read error) read all-live (`priced_groups_cte()` text, sha256-pinned). Money then differs from the stored read after a catalog change, and a page's totals depend on which path the request took.
- `_priced_q` does `assert live in sql` and a text replace (`reader.py:1233`). A change to the live CTE text breaks the replace for 7 statements and the sha256 test.
- User rollup (`user_rollup.py`, `user_rollup_day_state.rates_version`): days built before Stage D hold live-priced money, and rebuilds after a catalog change re-read frozen costs, so a day's stored money can mix vintages. Rollup answers and live answers may differ more than today.
- `partial` rows stay understated by design (`unpriced_models` still lists them); `unpriced` rows must be priced live (frozen NULL). An unpriced row can become priceable after a catalog update; a live price then applies to it with no stored refresh.
- Empty catalog: the writer stores `unpriced` / NULL for used tokens (and `priced` 0 for zero tokens), so the reader's live path is the only path with an empty catalog. This is the case to pin with a test.

---

## 7. Summary for Complexity Assessment

The SQL money pages are served by one CTE builder, `priced_groups_cte(stored=True)`, which feeds 10 statements through `_money_rows` / `_priced_q`. Its stored arm already reads `session_model_groups` for tokens, so reading `priced_cost_usd` and `price_status` there is a contained edit in `grouped_cost_sql.py`, with `grouped_cost_sql` and the response shapes unchanged. The Sessions list, the Sessions detail and the project drill-down buckets price per (session, model) in Python from live token reads (`get_session_model_costs`, `get_session_detail_model_costs`, `get_session_funding_costs`, `session_money.py`, `funding_buckets.py`). They never touch `session_model_groups`, so reading a stored cost there is a larger change: a new join and the pricer contract (`missing`, `priced`, `cost_available`). Sort keys (`cost_key`, project order) read no group cost and are unchanged.

Technical novelty is moderate: a per-row stored-or-live cost, with flag and `cache_read_cost` semantics to settle. The risk areas are NULL leakage into `sum(cost)`, the flags and `cache_read_cost` coming from the live catalog while the amount is stored, the sha256-pinned all-live text, and rollup interplay. Test coverage of money parity is strong and mostly live (private schema). No existing test exercises a stored cost on the read path, and the handler tests mock rows without cost columns.

---

## 8. External References

None named by the task as a source of truth (the Stage B spec.md and plan.md are background; they were not read, and the Stage B facts above are taken from the committed code).
