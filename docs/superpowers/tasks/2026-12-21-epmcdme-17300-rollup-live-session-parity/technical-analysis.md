# Technical Research

**Task**: cli-analytics user-rollup session-count parity
**Generated**: 2026-12-21
**Research path**: codegraph

---

## 1. Original Context

task_context (verbatim ticket EPMCDME-17300, Bug, epic EPMCDME-12917, status Ready for dev):

Summary: [CLI Analytics][Data Consistency] Overview and Cost rollup session counts differ from Sessions and Efficiency live totals.

For the same filters and reporting period, rollup-served CLI Analytics views (Overview, Cost, Users) report more sessions than live-computed views (Sessions, Efficiency). Rollup is used only when no Users/project/repository filter is set (user_rollup.eligible()). Preview 2.67.0-SNAPSHOT.30: Sessions Last Year rollup 5,770 vs live 5,763 (+7); Last 30 days 5,276 vs 5,272 (+4); Dead sessions Last Year 5,360 vs 5,354 (+6). Cost rollup $1,422.60 vs live $1,337.10 (+6.4%); turns +159, tool calls +137; localized to 4 users. API: GET /v1/analytics/cli-analytics/overview?time_period=last_year&include_class_lists=false&include_buckets=false (rollup) vs include_class_lists=true&include_buckets=true (live) -> data.kpis.total_sessions; GET /v1/analytics/cli-analytics/sessions?time_period=last_year&page=0&per_page=1 -> data.total.

Expected: all CLI Analytics views report consistent session counts for the same filters, period and metric definition. The rollup's documented contract (user_rollup.py): "That equals the live result for the sessions that started in the window".

RCA from the ticket comments: the 7 extra sessions are each counted twice, in their own start-day rollup row; per-session values sum exactly to the Last Year excess; 6 affected rows look stale (built when the day's selection held the sessions twice, never rebuilt). The `started` cohort filter in materialize_sel has no upper time bound (reader.py, `WHERE started_at >= $start_dt`) - noted as a latent defect. Suggested: rebuild affected start days, add a duplicate guard in build_day, add a periodic rollup-vs-live parity check, bound the `started` cohort at both ends.

Required verification from the ticket: compare user_rollup_day_state / user_day_rollup / session_dims for affected days; identify exact session IDs and inclusion conditions; confirm whether only session counts or also Cost/Tokens/other KPIs are affected; verify rollup invalidation and refresh; add unit and integration regression tests for rollup/live consistency (parity after each mutation type: sub-agent flag, last_activity_day/resumed change, started_at move, activity rows added/removed, migration backfill; a change to any input of _admitted_arms or _is_listed invalidates the session's rollup day; the `started` cohort excludes sessions with started_at > end_dt; scheduled rollup-vs-live parity monitor).

Related: EPMCDME-17051 (introduced per-user rollups), EPMCDME-16496 (same symptom class, fixed), EPMCDME-17218 (rollup-never-rebuilt pattern for summary_state), EPMCDME-17307 (date-window rule differs from documented contract), EPMCDME-18308 (Control Plane: one rule for which period a session belongs to).

Prior art, for context only (baseline is current main): MR !4917 (closed, branch origin/EPMCDME-17300_rollup-live-session-parity, conflicts) proposed a "home day" rule, a build_day duplicate guard, a facts_sum signature column with migration, ROLLUP_SHAPE 4->5 rebuild, and a user_rollup_parity.py monitor. None of it is on main.

Verified locally by the user on a synthetic local stack (main, 4dcf38c80): 8 control sessions + 4 "drift" sessions whose agent.usage.request rows are dated 1-2 days before their first hook gives rollup=20 vs live=13 (+7). Mechanism read in code: _admitted_arms lets sessions that started AFTER the day (resumed / on_edge_day arms) into the day's selection when they have activity inside the day, and build_day's cohort="started" keeps started_at >= day start with no upper bound, so such a session lands in both its own start-day row and the earlier day's row.

feature_area: cli-analytics user-rollup session-count parity
run_dir: docs/superpowers/tasks/2026-12-21-epmcdme-17300-rollup-live-session-parity

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: count a session once per window, same figure on rollup-served and live-served views.

- Live selection `sel` — `src/codemie/repository/cli_analytics/postgres/reader.py:598` `_admitted_arms` (six SELECTs over `session_dims`, one session in exactly one arm per its docstring), rule statement `_SESSION_ADMITTED_IN_WINDOW` (`reader.py:588`, not executed). Rules: all arms require `started_at IS NOT NULL` and `_is_listed` (`reader.py:876`: sub-agent sessions listed only with own `cost_daily` rows). Arms (line 636-646):
  1. started in window, `has_activity`, not `resumed`, `last_activity_day >= window first day`, real-work check;
  2. started in window, `has_activity IS NULL` (underived), asked of tables;
  3. started outside, underived, `_active_in_window`;
  4. started outside, `resumed`, `last_activity_day >= first day`, `_active_in_window`;
  5. started outside, not `resumed`, `on_edge_day` (started on window's first day before start_dt, or on the day after end_dt: `started_at > end_dt AND < _AFTER_END_DAY`), `_active_in_window`;
  6. started in window, `resumed`, `_active_in_window`.
  Arms 3-5 admit sessions with `started_at` AFTER `end_dt` (the "started after the day" path named in the ticket); `_started_in_window` is `BETWEEN start_dt AND end_dt` (`reader.py:595`).
- Cohort split `materialize_sel` — `reader.py:1187`: `cohort="started"` appends ` WHERE started_at >= $start_dt::timestamptz` (no `<= end_dt`); `cohort="before"` appends `started_at < $start_dt` (`reader.py:1200-1204`). Port docstring `ports.py:521` says `started` "keeps only the sessions that started in the window". Callers: `build_day` (`user_rollup.py:916`, `cohort="started"`); `_merge_live_sessions` (`user_rollup.py:1628`, `cohort=None`).
- Rollup build `build_day` — `user_rollup.py:897`: per (sub_class, origin_class) pair found by `_DAY_CLASSES_SQL` (sessions with `started_at` in [day, day+1), `user_rollup.py:709`), builds filter `_day_filter` (start = day 00:00, end = day+1 - 1 ms, `user_rollup.py:886`), `materialize_sel(f, cohort="started")`, then `gather_cohort`/`gather_overview`/`gather_ranking`/`gather_tools`, then `write_day`. The class pair is a filter over the whole `sel`, so a session admitted into a day by arms 3-5 whose own class pair is among the day's pairs lands in that day's row. No duplicate guard; no check that a session's `started_at` is inside the day.
- Rollup serve `serve_cohort` — `user_rollup.py:1668`: sums `user_day_rollup` rows for whole start days d0..d1 (`_SESSIONS_SQL`, `user_rollup.py:1089`) plus live-merged sessions (`_sessions_read_live`, `user_rollup.py:1581`: sessions started before d0 and active in window via `_RESUMED_SQL`, and for a partial first day those started in the gap) merged via `_merge_live_sessions` (`user_rollup.py:1611`, `cohort=None`). Eligibility `eligible` (`user_rollup.py:1045`): super-admin exclude-mode scope, no users/projects/repositories/branch/developers/session_ids filter, window start at UTC midnight, end within `LIVE_END_SECONDS=120` of now.
- Handler consumers of the rollup: `src/codemie/service/analytics/handlers/cli_analytics_handler.py` `get_overview:1126`, `get_cost:1247`, `get_users:1449`, `get_tools:2294`, rollup branches at lines 1324, 1353, 1367, 1382, 1403, 1538 gated by `config.CLI_ANALYTICS_USER_ROLLUP_ENABLED` (`configs/config.py:438`). Live Sessions/Efficiency use the live statements over `sel` directly.
- Contract statement — `user_rollup.py:15-21` module docstring ("equals the live result for the sessions that started in the window").

Purpose B: keep a rollup day current when anything feeding its selection changes.

- Signature `_SIGNATURE_SQL` — `user_rollup.py:695`: grouped by session START day only, over `session_dims` columns: count, count with `has_activity IS TRUE`, sum of epoch `last_event_at`, sum `cost_key`, hashes of `user_email` and of `subscription_type||project_origin`. Compared in `confirm_recent` (`user_rollup.py:931`, last `RECENT_DAYS=2` days) and `_classify_days` (`user_rollup.py:956`). Not in the signature: `is_subagent`, `resumed`, `last_activity_day`, `started_at` (beyond day bucket), activity-table rows.
- Touch mark — `dirty.py:40` `TOUCH_USER_ROLLUP_DAYS`: increments `user_rollup_day_state.touched` for the START day of each recomputed session (`rollups.py:2654` `_touch_user_rollup_days`, also the price meta sweep). `touched_since_built` (`user_rollup.py:784`) compares to `built_touched`. A day that merely contains a session via arms 3-5 (session started later) is not touched when that session changes.
- Refresh — `refresh` (`user_rollup.py:984`): rebuilds missing / changed days, newest first within `CLI_ANALYTICS_USER_ROLLUP_RUN_S`; non-recent days are scanned only when `full_scan` (every `FULL_SCAN_SECONDS=600`). A past day is held `10 * min_rebuild_s`. `ROLLUP_SHAPE = max(7, 6, 8) = 8` (`user_rollup.py:121-126`); a day with `shape < ROLLUP_SHAPE` is rebuilt, equal or higher is kept. Jobs: `runtime.py:143-150` (`cli_analytics_user_rollup`, `cli_analytics_user_rollup_check`); scheduler `service/analytics/cli_analytics_jobs.py:103`.
- Freshness gate for readers — `_days_refusal` (`user_rollup.py:1561`): refuses on rates mismatch, missing day, shape below minimum, or newest day `checked_at` older than `max_age_s`. Only the newest day's `checked_at` is tested.

Purpose C: automated rollup-vs-live comparison.

- Existing test-time comparison helpers: `_rollup_and_live` / `_surfaces` in `tests/.../postgres/test_live_rollup_priced_evidence.py:123,208` (toggle `config.CLI_ANALYTICS_USER_ROLLUP_ENABLED`, assert `_Served.answers`), `_assert_the_rollup_gives_the_live_answer` in `test_live_tools_rollup.py:225`. No runtime parity monitor exists on main (searched `parity`, scheduled jobs in `runtime.py`, `cli_analytics_jobs.py`).

Other touched code: `ports.py:521` (`materialize_sel` docstring), `rollups.py:2572` `RollupRefresher`, `src/codemie/repository/cli_analytics/postgres/settings.py:475-479` (rollup settings).

### Decisions Already in the Code

- `started` cohort is a one-sided lower bound — `reader.py:1202`; alternative is `BETWEEN`; reason: none found. Docs in `ports.py:521` and `reader.py:1198-1199` describe it as "started in the window".
- `_merge_live_sessions` passes `cohort=None` with the comment "all live_sessions started before rollup_start, so the rollup cannot double-count them" (`user_rollup.py:1623`): the no-double-count guarantee is stated for the before-start side only; the after-end side is not addressed.
- Dirty marking is by session start day (`dirty.py:44`); signature is by start day (`user_rollup.py:696`). Convention: a session belongs to its start-day row. Arms 3-5 of `_admitted_arms` contradict this for sessions started after `end_dt`, with no recorded reason (arm 5 `on_edge_day` and the `_AFTER_END_DAY` constants in `reader.py` are the live rule for a window's edge day).
- A shape only grows; readers ask for a minimum (`user_rollup.py:109-118`, `_min_shape:1645`). A shape bump is the existing means to force rebuild of all stored days.
- The rollup is built by running the live reader's own statements ("not computed by a second implementation", `user_rollup.py:23`); parity is by construction except where the cohort split (`cohort`) differs from live.
- Data direction: the live view lists a session by admission arms (activity-based), while the rollup stores it by start day; the same session can be eligible for more than one day's `sel`.

### Task Statements Checked Against the Code

- "`started` cohort filter has no upper time bound (`WHERE started_at >= $start_dt`)": holds (`reader.py:1202`).
- "`build_day`'s cohort='started' ... such a session lands in both its own start-day row and the earlier day's row": consistent with code (`user_rollup.py:916`, `reader.py:636-646` arms 3-5 admit `started_at > end_dt` on the edge day); the 7-session / 4-user data itself is unverified here (production data not in reach; settled by `session_dims`/`user_day_rollup` queries from the ticket).
- "`_admitted_arms` lets sessions that started AFTER the day into the day's selection (resumed / on_edge_day arms)": holds for arm 5 (`on_edge_day` includes `started_at > end_dt AND < _AFTER_END_DAY`, requires `NOT resumed`, `has_activity`) and arm 3 (underived, `NOT started` includes after end). Arm 4 (`resumed`) has no day-edge restriction beyond `last_activity_day >= start` and `_active_in_window`.
- "6 affected rows look stale (never rebuilt)": consistent with code: a later change to such a session touches only its own start day (`dirty.py:44`), and the signature is by start day (`user_rollup.py:696`), so the earlier day's row has no invalidation path. Unverified on data.
- "Rollup is used only when no Users/project/repository filter is set": holds (`eligible`, `user_rollup.py:1045-1058`; also branch/developers/session_ids/deny_all/project_unattributed, and non-super-admin scope).
- "the rollup's contract: equals live for sessions started in the window": holds as text (`user_rollup.py:19`); the live result for a window also admits sessions started outside it (arms 3-5), so "live" and "started in the window" differ by those arms; the rollup reads them live only when started before d0 (`_sessions_read_live`).
- "Suggested: duplicate guard in build_day": keeps `build_day` (`user_rollup.py:897`, 11 callers incl. `scripts/cli_analytics_bench/run_ranking_bench.py` and tests) as the single build path; no guard exists.
- "Suggested: parity monitor": no existing mechanism for purpose C at runtime; test-time helpers listed above.
- "Prior art MR !4917 not on main": holds (no `user_rollup_parity.py`, no `facts_sum` in `_SIGNATURE_FIELDS`, `ROLLUP_SHAPE` = 8 not 5).
- Ticket says `ROLLUP_SHAPE 4->5` in prior art: contradicted for current main: shapes are 4/6/7/8, `ROLLUP_SHAPE` = 8 (`user_rollup.py:121-126`); a rebuild-forcing bump on main means a value above 8.
- "EPMCDME-17218 summary_state pattern", "EPMCDME-17307", "EPMCDME-18308": unverified (other tickets, not in reach).

### Consumers of Changed Contracts

Contracts the task touches: (1) `materialize_sel(cohort=...)` semantics; (2) `_SIGNATURE_SQL` / `_SIGNATURE_FIELDS` / `user_rollup_day_state` columns; (3) `ROLLUP_SHAPE`; (4) `build_day` / rows of `user_day_rollup` and sibling day tables; (5) `touch_user_rollup_days`.

- (1) `materialize_sel` consumers: `build_day` (`user_rollup.py:916`); `_merge_live_sessions` (`:1628`); port `ports.py:521`; tests `test_live_request_sel.py`, `test_live_user_rollup.py`, `test_live_overview_rollup.py`, `test_live_cost_rollup.py`. 9 callers in `user_rollup.py` per codegraph (including other reads), plus the live `bounded()` request paths in `cli_analytics_handler.py` that call it with `cohort=None`.
- (2) signature: `day_signatures` (11 callers: `user_rollup.py` `confirm_recent:931`, `refresh:1010,1032`; `scripts/cli_analytics_bench/run_ranking_bench.py`; tests `test_live_tools_rollup.py`, `test_live_user_rollup.py`, `test_live_overview_rollup.py`, `test_live_ranking_rollup.py`, `test_live_rollup_priced_evidence.py:161`); `_classify_days`; `check_user_rollup` (`runtime.py:152`); `touched_since_built`; state table writer `write_day` (`user_rollup.py:778`, INSERT ... `ON CONFLICT (start_day)`); `dirty.py:40` inserts state rows with zero signatures.
- (3) `ROLLUP_SHAPE`: `write_day`, `confirm_recent`, `_classify_days`, `_min_shape` readers (`SHAPE_*`); `test_user_rollup.py` (`test_a_day_of_a_newer_shape_is_neither_rebuilt_nor_left_unconfirmed`, `test_a_day_of_another_shape_is_not_confirmed`).
- (4) day rows: readers `_SESSIONS_SQL`, `_USERS_SQL`, `_MONEY_WINDOW_SQL` and ranking/tools/overview SQL in `user_rollup.py:1089+`; served to Overview, Cost, Users, Efficiency/ranking, Tools reads in `cli_analytics_handler.py`; warm job `cli_analytics_jobs.py:76-100` (`warm_user_rollup`) caches rollup overview for fixed windows.
- (5) `touch_user_rollup_days`: `RollupRefresher._touch_user_rollup_days` (`rollups.py:2654`), price meta sweep (`dirty.py:35-36` comment names it); test `test_live_session_sort_keys.py`.
- Live views (Sessions, Efficiency) read `sel` directly and are unaffected by rollup changes; Control-plane / other consumers of the rollup not found beyond the above.

### Architecture and Layers Affected

- Repository (Postgres adapter): `user_rollup.py`, `reader.py`, `dirty.py`, `rollups.py`, `runtime.py`, `ports.py` (port contract).
- Service: `handlers/cli_analytics_handler.py` (rollup-or-live branch), `cli_analytics_jobs.py` (scheduler, warm job).
- Config: `configs/config.py:438-446`, `settings.py:475-479`.
- Storage: `user_day_rollup`, `user_day_money_rollup`, `user_day_model_rollup`, ranking/tools tables, `user_rollup_day_state` (migrations: not located in this research).

### Integration Points

- Reader <-> rollup: `user_rollup.py` imports `reader._ConnectionPair`, `PostgresCliAnalyticsReader`, `window_params`; the reader imports nothing from rollup (`runtime.py:159` imports `user_rollup` lazily "the module imports the reader").
- Refresher -> rollup: `RollupRefresher` marks days via `dirty.touch_user_rollup_days`; job reads `session_dims` signature.
- Handler -> rollup via `rollup_users`, `rollup_cost`, `rollup_overview`, `rollup_tools`, `rollup_repository_ranking` (`ports.py:589+`).

### Patterns and Conventions

- Tests for rollup use live Postgres with `live_rollup_lock` (`tests/codemie/repository/cli_analytics/support/live_rollup_lock.py`), `_build` helper calling `ur.day_signatures` + `ur.build_day`, `_Served` spy, `model_rates_for`, toggling `config.CLI_ANALYTICS_USER_ROLLUP_ENABLED`.
- Scheduled jobs are `ScheduledJob(job_id, interval_s, coroutine)` listed in `runtime.py:_user_rollup_jobs`, run by `CliAnalyticsJobsScheduler` (`max_instances=1`, `coalesce=True`, exceptions logged and swallowed by `_guarded`).
- Rollup writes failures are non-fatal and logged (`rollups.py:2668`).
- Ruff, SQL assembled as module constants with `$n` params.

---

## 3. Documentation Findings

### Guides and Architecture Docs

- `.ai-run/guides/integration/cli-analytics-storage.md` — settings table (rollup env vars, lines 48-53), "User Start-Day Rollup" section referenced; `.ai-run/guides/integration/cli-analytics-events.md` — event contract. P0 for this task per classifier: `.ai-run/guides/data/database-patterns.md`, `.ai-run/guides/integration/cli-analytics-storage.md` (not fully read).

### Architectural Decisions

- Module docstring `user_rollup.py:15-37` (contract; shape history at `:109-118`); `_admitted_arms` docstring (`reader.py:599-621`); `_sessions_read_live` docstring; `cohort` comment `reader.py:1198`.

### Derived Conventions

- A session is stored in exactly one rollup row (its start day) per docstring; code does not enforce it.

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/repository/cli_analytics/postgres/test_user_rollup.py` — unit-level: eligibility, groupings, aggregation, `confirm_recent`, shapes, `write_day`.
- `test_live_user_rollup.py`, `test_live_cost_rollup.py`, `test_live_overview_rollup.py`, `test_live_ranking_rollup.py`, `test_live_tools_rollup.py`, `test_live_rollup_priced_evidence.py` — live-Postgres rollup-equals-live checks for the seeded users (e.g. `test_the_rollup_serves_what_the_live_statements_give_for_the_seeded_users`).
- `test_live_session_stored_paths.py` (`_admitted_arms` stored-path tests), `test_reader.py` (`_is_listed`), `test_live_request_sel.py` (`materialize_sel`), `test_live_session_sort_keys.py` (touch), `test_rollups.py`, `tests/codemie/service/analytics/test_cli_analytics_jobs.py` (scheduler).
- No grep hit for a test where a session started after the day is admitted into an earlier day (searched "drift", "cohort=", "duplicate", "parity" in `test_live_user_rollup.py`).

### Testing Framework and Patterns

- pytest + pytest-asyncio, live Postgres fixtures (skip when `to_regclass('user_rollup_day_state')` missing, see `test_live_rollup_priced_evidence.py:170`), seeders (`_Seed`, `seed.session`), spies on `ur._merge_live_sessions` and reader rollup reads.

### Coverage Gaps

- Sessions admitted into a day whose `started_at` is after its end (double count), mutation-parity tests (sub-agent flag, `resumed`/`last_activity_day`, `started_at` move, activity rows added/removed), invalidation of a non-start day, and a runtime parity monitor: none found.

---

## 5. Configuration and Environment

### Environment Variables

- `CLI_ANALYTICS_USER_ROLLUP_ENABLED` (true), `_INTERVAL_S` (30), `_DAYS` (90), `_RUN_S` (25), `_MIN_REBUILD_S` (120), `_WARM_S` (60) — `configs/config.py:438-446`; `CLI_ANALYTICS_ROLLUP_BATCH_SIZE`, `CLI_ANALYTICS_RAW_RETENTION_DAYS` (caps rollup days), `CLI_ANALYTICS_ROLLUP_REFRESH_SECONDS`.

### Configuration Files

- `settings.py:475-479`; guide `cli-analytics-storage.md:48-53`.

### Feature Flags and Deployment Concerns

- `customer_config.is_feature_enabled("cliAnalytics")` gates runtime and jobs (`cli_analytics_jobs.py:183`); multi-pod: shape values from newer pods are kept, not rebuilt down (`user_rollup.py:113`).

---

## 6. Risk Indicators

- Two sets of rules for the same purpose (which window a session counts in): live `_admitted_arms` (activity-based, admits after-end starts) vs rollup start-day rows; the task's proposed `started` bound and guard keep both in place (see Existing Implementations A and Task Statements).
- Task statement "bound `started` at both ends" keeps `build_day`/`materialize_sel(cohort="started")` as the build path; consumers listed under Consumers (1).
- Invalidation mismatch: dirty marks and signature use start day only (`dirty.py:44`, `user_rollup.py:696`); a day holding sessions via arms 3-5 has no invalidation path (`user_rollup.py:931`, `:956`).
- Signature excludes `is_subagent`, `resumed`, `last_activity_day`, activity rows: inputs of `_admitted_arms`/`_is_listed` (`reader.py:876`) that change membership without moving the signature; only `touched` catches recomputes.
- Past days are rescanned only on full scan (every 600 s) and held 10x `min_rebuild_s`; `_days_refusal` checks freshness of the newest day only (`user_rollup.py:1577`), so a stale old day is served.
- Shape-based rebuild: ticket prior art says 4->5 but `ROLLUP_SHAPE` is 8; mixed-version pods keep higher-shape days (`user_rollup.py:113`).
- Ticket's figures (5,770 vs 5,763 etc.) and the 6/7 stale-row facts are unverified against data in this research.
- Cost/turns/tool-call deltas in the ticket follow from the same duplicate rows (day cohort is gathered by the same `sel`: `gather_cohort`, `gather_overview`), so all rollup tables written by `build_day` carry them; unverified on data.
- Speculative: any change to `ROLLUP_SHAPE` or signature columns needs a migration of `user_rollup_day_state` (table definition not located); migration location not found.
- Speculative: a runtime parity monitor would need an additional `ScheduledJob` and live statements under the job lane limits (`CLI_ANALYTICS_PG_JOBS_SLOTS` = 1 default).
- Large blast radius of tests: 9+ rollup test files call `build_day`/`day_signatures`.
- No guide for the rollup invariants beyond module docstrings; "User Start-Day Rollup" section of the storage guide not read in full.

---

## 7. Summary for Complexity Assessment

The defect sits in the Postgres adapter's repository layer: `reader.py` (`materialize_sel` cohort filter at line 1202 and the six `_admitted_arms` arms at 636-646) and `user_rollup.py` (`build_day` at 897, signature at 695, refresh/confirm at 931/984), with the dirty-mark in `dirty.py:40`. Handler and scheduler layers consume these via ports and jobs. The change surface named by the ticket spans the reader, the rollup build, the invalidation (signature and touch), shape/migration, a new scheduled monitor and regression tests; the code establishes that membership of a session in a day's row depends on activity-based live arms while invalidation depends on the start day only.

Technical novelty is moderate: the mechanisms (shape bump, signature, touched marks, ScheduledJob) already exist and are conventions; a parity monitor has no precedent at runtime but test helpers for rollup-vs-live comparison exist. Prior art (MR !4917) is not on main and was against a different shape number.

Test posture: extensive live-Postgres rollup/live tests exist (about ten files), but none exercises a session admitted into a day it did not start on, nor the mutation invalidation matrix. Key risks: two rules for "which period a session belongs to", start-day-only invalidation, stale past days served, and unverified production data.

---

## 8. External References

None named by the task (ticket keys and MR !4917 / branch `origin/EPMCDME-17300_rollup-live-session-parity` are context only; not opened).
