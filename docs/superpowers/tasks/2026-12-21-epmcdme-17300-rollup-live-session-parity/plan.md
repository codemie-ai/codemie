# EPMCDME-17300 Rollup vs live session parity - Implementation Plan

**Goal:** rollup-served Overview/Cost/Users equal live Sessions/Efficiency: one session, one start-day row, and every membership change refreshes the row that can hold it.

**Architecture:** bound the `started` cohort at both ends, guard `build_day`, mark the current and previous start day through the one existing `touch_user_rollup_days`, bump `ROLLUP_SHAPE` to 9, add a log-and-metric-only parity job. Package `src/codemie/repository/cli_analytics/postgres/` (abbrev. `pg/`); tests in `tests/codemie/repository/cli_analytics/postgres/` on live Postgres with `live_rollup_lock`, `_rollup_and_live`, `_build` (see `test_live_rollup_priced_evidence.py:123,208`).

Commit per task using the repository's existing convention. Tests are run by later stages; lint is `make ruff`.

---

### Task 1: Bound the `started` cohort at both ends

**Files:**
- Modify: `pg/reader.py:1198-1204`
- Modify: `src/codemie/repository/cli_analytics/ports.py:521`
- Test: `tests/codemie/repository/cli_analytics/postgres/test_live_request_sel.py`

Change the `"started"` where-clause to `started_at BETWEEN $start_dt AND $end_dt` (same typed params as `_started_in_window`, `reader.py:595`); `"before"` and `None` untouched. Update both docstrings to say "started in the window, both ends".

Test-first: yes - seed a session admitted by arm 5 with `started_at > end_dt` (on the day after); `materialize_sel(f, cohort="started")` must not contain it, `cohort=None` still does (AC2, AC7).

### Task 2: Duplicate guard in `build_day`

**Files:**
- Modify: `pg/user_rollup.py:913-925`
- Test: `tests/codemie/repository/cli_analytics/postgres/test_live_user_rollup.py`

After `materialize_sel`, delete from the request temp table (`scoped._sel_temp[0]`) rows whose `started_at` is outside `[day, day+1)`; log `logger.warning` with the count and day when any are dropped. Never write a session into two day rows.

Test-first: yes - patch `scoped.materialize_sel` (or `PostgresCliAnalyticsReader.materialize_sel`) to ignore `cohort` so an out-of-day session reaches the guard; assert the day row excludes it and a warning is logged (AC3).

### Task 3: Mark the previous start day on recompute

**Files:**
- Modify: `pg/dirty.py:40-54`
- Modify: `pg/rollups.py:2672-2697`
- Test: `tests/codemie/repository/cli_analytics/postgres/test_live_session_sort_keys.py`

`touch_user_rollup_days(conn, session_ids, extra_days: Sequence[date] = ())`: the SQL also inserts/increments the days in `extra_days` (single statement, still ordered by day). In `_recompute`, before the `RECOMPUTE` statements (line 2689) read `session_id -> start day` from `session_dims` for the keys' sessions; pass the previous days (those differing from the post-rewrite start day, plus the key day for sessions whose activity rows were removed) to `_touch_user_rollup_days`. The previous-day map is held on the call, not on `self`. Do not mark activity days. `cache_read_backfill.py:133` and `meta_reprice.py:261` call with ids only and are unchanged; `backfill.py` requeues keys through the recompute, so it is covered. No schema or signature change.

Test-first: yes - recompute a session whose `started_at` moved by 3 days; `user_rollup_day_state.touched` rises for the old and new start day only (AC8), and for an unchanged session only one day.

### Task 4: Rollup-vs-live parity regression suite

**Files:**
- Create: `tests/codemie/repository/cli_analytics/postgres/test_live_user_rollup_parity.py`

Cases, each building days with `_build`, refreshing, then comparing sessions, cost, turns and tool calls via `_rollup_and_live`:
- drift seed: 8 control + 4 drift sessions (usage rows 1-2 days before first hook), rollup == live == 13 sessions (AC1);
- mutation matrix, parametrized: `is_subagent` flag, `resumed`/`last_activity_day`, `started_at` move (1 day and more than 1 day), activity rows added, activity rows removed, backfill via cache-read backfill; after each, run the recompute and the rollup refresh, assert parity for the start day and the previous start day (AC4);
- session started on D with activity only on D+1: assert parity; if it fails, mark `xfail(strict=True)` with a reason and report it as a finding, do not fix `_admitted_arms`;
- enumerating test: read the column names `_admitted_arms`/`_is_listed` use (`reader.py:598-646,876`) and fail when one is absent from the matrix's covered-columns set.

Test-first: yes - the drift and `started_at`-move cases fail before Tasks 1-3.

### Task 5: Shape 9

**Files:**
- Modify: `pg/user_rollup.py:109-126`
- Test: `tests/codemie/repository/cli_analytics/postgres/test_user_rollup.py`

Add `SHAPE_PARITY = 9`, include it in `ROLLUP_SHAPE = max(...)`, extend the shape-history comment. Reader `_min_shape` values are untouched. Newest-first rebuild is existing `refresh` behaviour; the one-off load is sized operationally (largest day build `elapsed`, live Last 90 days latency) before release and deployed off-peak.

Test-first: yes - a day stored at shape 8 is rebuilt by `refresh`; a day at shape 9 or higher is kept (AC5), next to `test_a_day_of_a_newer_shape_is_neither_rebuilt_nor_left_unconfirmed`.

### Task 6: Parity check module

**Files:**
- Create: `pg/user_rollup_parity.py`
- Test: `tests/codemie/repository/cli_analytics/postgres/test_user_rollup_parity.py`

`async def compare_last_30_days(reader, conn, rate_of, version, now, max_age_s) -> ParityResult` (`match | mismatch(diffs) | skipped(reason)`): build the window start at UTC midnight 29 days back, end `now`, scope `ROLLUP_SCOPE`; skip when `eligible()` is false or the rollup read (`reader.rollup_overview`, the handler's serve path) answers `None`. Live side: `materialize_sel(f)` plus `gather_cohort`/`gather_overview` as `build_day` does. Compare sessions, cost, turns, tool calls. `ParityTracker` keeps the previous run's diff keys and reports only a mismatch repeated on two consecutive runs, labelled `rollup_shape_mixed` while any stored day in the window has `shape < ROLLUP_SHAPE`. Writes nothing.

Test-first: yes - match, persistent mismatch (reported on the second run only), refused rollup (skip, not match), ineligible window (skip).

### Task 7: Schedule the parity job

**Files:**
- Modify: `pg/runtime.py:134-190`
- Modify: `pg/settings.py:475-479`
- Modify: `src/codemie/configs/config.py:438-446`
- Modify: `src/codemie/service/analytics/cli_analytics_jobs.py:196-210`
- Test: `tests/codemie/service/analytics/test_cli_analytics_jobs.py`

Add `ScheduledJob("cli_analytics_user_rollup_parity", interval_s, self.check_user_rollup_parity)` to `_user_rollup_jobs`; interval setting `CLI_ANALYTICS_USER_ROLLUP_PARITY_S` defaults to hours (14400), `0` disables it. `check_user_rollup_parity` acquires `caller="job"` inside `asyncio.timeout` set below `max_age_s` (e.g. 60 s), returns quietly on a timeout, calls Task 6, and on a reported mismatch logs a warning and calls an injected reporter (`runtime.set_parity_reporter`, set in `start_cli_analytics_runtime` to send a count metric via `BaseMonitoringService.send_count_metric`, so the repository never imports the service). The job never rebuilds or touches day state. Confirm in code whether `engine.acquire(caller="job")` queues or fails on a taken slot and handle both (skip run).

Test-first: yes - with the job fed a mismatching result twice, one warning and one reporter call; a match and a skip stay silent; a timeout is swallowed; the job list contains the new id only when the rollup is enabled (AC6).

### Task 8: Document the invariants

**Files:**
- Modify: `.ai-run/guides/integration/cli-analytics-storage.md` (User Start-Day Rollup section; settings table near line 48)
- Modify: `pg/user_rollup.py:15-37` (module docstring)

One row per session in its start day; invalidation marks current and previous start day; the parity job and its setting; days 31-90 rest on the shape bump.

Test-first: no - documentation only.

---

## Negative-constraint pass

- No change to `_admitted_arms` / live admission (Tasks 1-7 never edit `reader.py:598-646`).
- No signature column, no `user_rollup_day_state` migration (Task 3 reuses `touched`; the signature is untouched).
- Monitor does not repair or dirty days (Tasks 6-7 write nothing).
- No change to `eligible()`, `_days_refusal` or retention settings (the monitor only reads through them).
- No Control Plane or frontend change; no whole-suite gate or manual-verification task.

negative-constraints: honored as listed.

## Spec review plan notes

- Shape-9 sizing: Task 5 (operational measurement, newest-first existing).
- Enumerating admission-column test and D/D+1 undercount seed: Task 4.
- Monitor window meets `eligible()`: Task 6.
