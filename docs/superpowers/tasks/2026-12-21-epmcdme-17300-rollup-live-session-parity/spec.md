# EPMCDME-17300: CLI Analytics rollup vs live session parity

## Problem

Overview, Cost and Users served from the user rollup report more sessions (and money, turns, tool calls) than live Sessions and Efficiency for the same window. A session that started after a day ended, but has activity inside that day, is admitted into that day's selection by `_admitted_arms` arms 3-5 (`reader.py:636-646`). `materialize_sel(cohort="started")` has only a lower bound (`reader.py:1202`), so `build_day` (`user_rollup.py:916`) stores the session in that earlier day's row and again in its own start-day row. Nothing invalidates the earlier row afterwards: dirty marks and the signature work by start day only (`dirty.py:44`, `user_rollup.py:695`). The signature also ignores `is_subagent`, `resumed`, `last_activity_day`, and activity rows.

## Goal

For rollup-eligible windows, rollup-served session counts and the money, turn and tool figures from the same selection equal the live figures. Each session is counted in at most one start-day row. Excluded, by user decision: a session whose only activity is before its start day is in no start-day row, while live counts it in every window that covers that activity. That is the known gap of the period rule, owned by EPMCDME-17307/18308; it is pinned by a strict `xfail` and labelled `rollup_known_gap` by the monitor (amended after the review of 2026-12-23). A change to any input of `_admitted_arms` or `_is_listed` refreshes every day row that could hold the session.

## Requirements

1. **Cohort bound.** `materialize_sel(cohort="started")` keeps only sessions with `started_at` between the window start and `end_dt`. The upper bound is `end_dt` plus 1 ms, half-open: the day build ends its window at the last whole millisecond of the day, so `end_dt + 1 ms` is exactly the next midnight and a session that started in the day's last millisecond stays in the day (amended after the review of 2026-12-23). Update the docstrings at `ports.py:521` and `reader.py:1198`. `cohort="before"` and `cohort=None` are unchanged, so live views are untouched.
2. **Duplicate guard.** `build_day` drops any session whose `started_at` is outside its day. It logs a warning when it drops one, and never writes a session into two day rows.
3. **Invalidation.** After Req 1 and 2 a day row holds only sessions that started in that day, so the only rows a change can leave stale are the session's current start day and, when `started_at` moved, its previous start day. When a session is recomputed and something that decides membership has changed, the recompute marks both through `touch_user_rollup_days`, which stays the one marking function. The inputs covered are `is_subagent`, `resumed`, `last_activity_day`, `started_at`, activity rows added or removed, and a backfill.
   - The previous start day is captured by the recompute before `session_dims` is overwritten (the touch runs after the rewrite, `rollups.py:2697`, and reads only the current `started_at`, `dirty.py:44`). `touch_user_rollup_days` takes it as an optional extra-days argument.
   - A session whose `session_dims` row is gone after the rewrite has its previous start day marked when it was read (that day's row still holds the session), else the key days the recompute already carries (`_days_left`; amended after the whole-branch review of 2026-12-23). A session whose row remains marks its current start day and, when it moved, its previous one, and no more (AC8), unless a failure leaves that unknown: when the read of the previous start days fails, the key days of the batch are marked; when the day mark fails after a good read, each session's previous start day is kept for the next mark, and its key days only when it had none (`_keep_days`). The day a session left cannot be read again, and an extra mark only costs a rebuild (amended after the review of 2026-12-23); removed activity rows on another day are not marked unless a test shows a row changing without a start-day mark.
   - The previous day and the activity days are not marked, unless a test shows a row changing without a start-day mark.
   - A backfill that rewrites a membership input calls `touch_user_rollup_days` for the ids it changes, as `cache_read_backfill.py:133` and `meta_reprice.py:261` already do. Any other backfill is covered by the shape bump. The maintenance backfill of the activity facts (`session_activity.backfill_session_activity`) rewrites no membership input: it fills facts that are NULL with what the activity tables already hold, and while they are NULL membership is read from those tables, so it touches nothing (a session it sets active also changes the day signature's active count, which the full scan rebuilds).
   - No schema change to `user_rollup_day_state`; the signature is unchanged.
4. **Shape bump.** `ROLLUP_SHAPE` goes from 8 to 9, so every stored day is rebuilt once after deploy. Readers ask for the minimum shape through the existing `_min_shape` mechanism.
5. **Parity monitor.** A new scheduled job in `runtime.py`, run by the existing jobs scheduler, compares rollup and live for the Last 30 days less today (today's rollup row can be up to its max age old, so today is excluded from both sides). It compares sessions, cost, turns and tool calls, using the existing live statements and the job lane.
   - It runs on an interval of hours and has a hard timeout below the freshness max age (held at half of it at most; default 25 s, under the 30 s the other jobs wait for the one job slot), so it cannot starve `check_user_rollup` on the one-slot lane.
   - A run skipped for a rebuild in progress (`pending_day`, `rollup_rebuilt`) tries again a few times minutes apart, and runs that keep ending so skipped are warned about (amended after the review of 2026-12-23).
   - Its window meets `eligible()` (UTC-midnight start, end within `LIVE_END_SECONDS`), and it reads the rollup side through the same serve function the handlers use.
   - It skips, and does not report a match, when the rollup path is refused or the window is not eligible.
   - It reports a mismatch only when it persists on two consecutive comparisons (a skipped, timed-out or failed run compares nothing and sits between them), with the same figure off in the same direction under the same label, and labels it while any stored day is below shape 9.
   - On a reported mismatch it logs a warning and emits a metric. A reported `rollup_known_gap` (every figure differs by exactly what the sessions with activity only before their start day hold live: the documented gap of EPMCDME-17307/18308, not a defect) is logged at info and still counted by the metric (amended after the whole-branch review of 2026-12-23). It does not rebuild anything, and its failures are swallowed like those of the other jobs.
   - Days 31-90 are covered only by the shape bump; the monitor does not watch them.
6. **Regression tests (live Postgres).** The tests use the existing `_rollup_and_live` / `live_rollup_lock` patterns. They cover:
   - a "drift" session whose activity precedes its first start, giving rollup equal to live;
   - parity after each mutation type: sub-agent flag, `resumed` or `last_activity_day` change, `started_at` move (including a move of more than one day), activity rows added or removed, and backfill;
   - a session that started on day D with activity only on D+1, to settle whether the rollup undercounts it; a failure is raised as a finding. User-approved deviation: it is fixed in the rollup build only (the `start_day` arms of `_admitted_arms`), live statements unchanged;
   - an enumerating test that fails when an input column of `_admitted_arms` / `_is_listed` is missing from the mutation matrix;
   - the `started` cohort excluding `started_at > end_dt`;
   - the guard in `build_day`;
   - the monitor reporting a match, a persistent mismatch, and a skip.

## Acceptance criteria

- AC1: Seeding 8 control sessions and 4 drift sessions gives rollup equal to live (13 sessions, same cost, turns and tool calls), not 20.
- AC2: `materialize_sel(cohort="started")` never returns a session whose `started_at` is after `end_dt`.
- AC3: `build_day` writes each session into at most one day row and logs a warning when it drops an out-of-day session.
- AC4: After each mutation type, the rollup refresh brings the session's start day, and its previous start day when `started_at` moved, in line with live; except a session whose only activity is then before its start day (for example `started_at` moved forward with activity only on the old day), which is the known gap named under Goal.
- AC5: Stored days with a shape below 9 are rebuilt once. Days of shape 9 or higher are kept.
- AC6: The monitor job logs a warning (info for a `rollup_known_gap`) and emits a metric on a Last 30 days less today mismatch that persists on two consecutive comparisons, stays silent on a match, skips when the rollup path is refused or the window is ineligible, and never changes rollup data.
- AC7: Live Sessions and Efficiency results are unchanged.
- AC8: After a session's `started_at` moves to another day, no rollup row for the old day still holds it, and no recompute marks more than the current and previous start day for it, except the key days marked after a failed read of the previous start days, or kept after a failed mark for a session with no previous start day (Req 3).

## Non-goals

- No home-day rule and no change to the live admission rule in `_admitted_arms` (user-approved deviation: a `start_day` variant, default off, is used by the rollup build only, so live statements are unchanged). EPMCDME-17307 and EPMCDME-18308 are separate.
- No signature column, no `user_rollup_day_state` migration, and no port of MR !4917.
- No auto-repair or dirty-marking by the monitor.
- No change to rollup eligibility, `_days_refusal` freshness, or retention settings.
- No change to Control Plane or frontend behaviour.

## Decisions

- Bound the `started` cohort at both ends and add a `build_day` guard, over a home-day rule change to the live admission rule — user
- Invalidate by extending touch marks, with no schema change, over adding admission inputs to the signature with a migration — user
- Bump ROLLUP_SHAPE to 9 to rebuild all stored days, over relying on normal refresh — user
- Add regression tests plus a log-and-metric-only monitor, over tests only or a monitor that dirties days — user
- Mark the current start day plus the previous start day when it moved, over the wider set of previous day and activity days, because after the cohort bound only start-day rows can hold a session and the wide set misses the old start day
- Capture the previous start day in the recompute and pass it to the existing touch function, over a second marking function
- Monitor compares Last 30 days only, over multiple windows, to keep within the single job slot; days 31-90 are left to the shape bump
- Monitor reports a mismatch only when it persists on two consecutive runs and skips refused or ineligible windows, over alerting on every difference

## Open risks

- The 7-session / 4-user figures and the 6 stale rows come from the ticket and are unverified on data here.
- The order of the touch against the `session_dims` rewrite in `_recompute` is not verified; planning must confirm where the previous start day can be read.
- The one-off rebuild of up to 90 days after deploy adds load and is unsized. Plan: measure the largest day's build time and live Last 90 days latency, rebuild the newest missing day first, deploy off-peak. Not measured yet: it needs Preview-sized data, was requested in review, and its owner and timing are to be agreed on the MR before the production deploy, with the off-peak deploy slot. Pods on older code rewrite days at shape 8 and those are rebuilt again.
- The monitor shares the job lane (1 slot by default) and runs live statements; whether `engine.acquire(caller="job")` queues or fails when the slot is taken is unverified.
- A persistent mismatch on days 31-90 is not detected until the next shape bump.
- A session that started on D with activity only after D may be undercounted by the rollup already; the seeded test settles it.
