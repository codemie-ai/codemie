# Hosted usage endpoints on the common time filters: Backend Implementation Plan

> **Superseded in part (2026-11-18, MR !4880 feedback).** Insights is people-centric and the app's Usage tab is app-centric; AC7, AC9, AC10, D7 and D15 changed. See `docs/superpowers/specs/2026-11-18-hosted-usage-insights-split-design.md` and `docs/superpowers/plans/2026-11-18-hosted-usage-insights-split.md`. Where this document disagrees, those win.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The two hosted-usage endpoints take `time_period`, `start_date`, `end_date` instead of `period=7|30|90`.

**Architecture:** The service resolves the window with the existing `TimeParser.parse` (as every other analytics handler does) and passes `(start, end)` to the unchanged `HostedUsageHandler`. The per-app series stays daily (UTC), zero-filled from `start.date()` to `end.date()` inclusive. The router declares only the three time params, not the full `AnalyticsQueryParams`.

**Tech Stack:** FastAPI, SQLModel/SQLAlchemy async, Elasticsearch handler, pytest. Commands via `poetry run`.

**Spec:** `docs/superpowers/tasks/2026-11-16-implement-the-back-end-part-of-jira-epmcdme-17242/spec-common-time-filters.md` (reviewer decision on codemie-ui MR !2325). Counterpart plan in `codemie-ui`: `docs/superpowers/tasks/2026-11-16-epmcdme-17242-frontend/plan-common-time-filters.md`.

## Global Constraints

- Window = `TimeParser.parse(time_period, start_date, end_date)` (`service/analytics/time_parser.py:144`); nothing is re-implemented. No filter sent = last 30 days.
- Errors: `ValueError` from `TimeParser` is answered 400 by `handle_analytics_errors`; no new error type.
- `users`, `projects`, `page`/`per_page` of `AnalyticsQueryParams` are not accepted as filters; the list keeps its own `sort`, `page`, `per_page`.
- Daily buckets in UTC whatever the window; no hourly buckets; no cap on a custom range.
- Responses replace `period_days` with `period_start` and `period_end` (ISO 8601 UTC strings). Everything else in the responses is unchanged. `Cache-Control: no-store` stays.
- Scope rules, 404 for out-of-scope apps, `period_available`/nullable figures: unchanged.
- Ruff must pass, including the strict changed-lines check: `poetry run python scripts/check_ruff_changed.py --merge-base <sha>`.

## Review Focus

1. Window of 1h/6h/24h (same UTC day): `daily` holds that day only, with the app's opens, never empty or duplicated. (T1)
2. Window crossing midnight: both UTC dates present, zero-filled. (T1)
3. Custom range with only `end_date` or only `start_date`: `TimeParser` defaults apply (30 days back / now); future `end_date` or `start_date > end_date` is 400, not 500. (T2)
4. The old `period` query param still sent by a stale client: ignored, the default 30 days apply (no 422). (T2)
5. `users`/`projects` sent: ignored, scope and figures unchanged. (T2)

## File Structure

- Modify `src/codemie/service/hosted_applications/usage_service.py`: window resolution, signatures, response fields.
- Modify `src/codemie/rest_api/models/analytics.py` (`HostedUsageListResponse`, `HostedUsageAppResponse`): fields.
- Modify `src/codemie/rest_api/routers/analytics/hosted_applications.py`: query params, descriptions.
- Modify `tests/codemie/service/hosted_applications/test_usage_service.py`, `tests/codemie/rest_api/routers/test_hosted_usage_routes.py`.
- Regenerate `tests/codemie/rest_api/router_guards/baselines/openapi.json`.
- Docs: this task folder's `story.md`, `spec.md`, `plan.md`; `docs/hosted-applications/architecture.md`.

---

### Task 1: Service resolves the window with `TimeParser` and reports it

**Files:**
- Modify: `src/codemie/service/hosted_applications/usage_service.py` (`_period_window` at line 48, `list_usage`, `app_usage`)
- Modify: `src/codemie/rest_api/models/analytics.py:210-245`
- Test: `tests/codemie/service/hosted_applications/test_usage_service.py`

**Interfaces:**
- Produces: `list_usage(sessions, handler, user, *, time_period: str | None = None, start_date: datetime | None = None, end_date: datetime | None = None, sort: str = "opens", page: int = 0, per_page: int = 20) -> dict`; `app_usage(sessions, handler, user, app_id: str, *, time_period=None, start_date=None, end_date=None) -> dict`. The `period` and `now` parameters are removed.
- Produces: both dicts carry `period_start: str`, `period_end: str` (ISO UTC) and no `period_days`.
- Produces: private `_days(start: datetime, end: datetime) -> list[str]`: UTC dates `start.date()` through `end.date()` inclusive as `YYYY-MM-DD`.

- [ ] **Step 1: Write the failing tests.** In `test_usage_service.py`, add a fixture `window` that patches `usage_service.TimeParser.parse` to return a fixed `(start, end)` and records its call arguments. Tests: `test_window_comes_from_time_parser` (the three arguments reach `TimeParser.parse`; `handler.ranked` and `handler.for_app` receive the returned `start`, `end`; both responses hold `period_start == start.isoformat()` and `period_end == end.isoformat()` and no `period_days`), `test_one_app_series_for_a_sub_day_window_is_that_day_only` (start `2026-11-17T20:00Z`, end `2026-11-17T21:00Z`: `daily == [{"date": "2026-11-17", "opens": n}]`), `test_one_app_series_crossing_midnight_has_both_days_zero_filled`, `test_one_app_series_for_a_custom_range_has_one_entry_per_utc_day` (e.g. 2026-11-01..2026-11-10 gives 10 entries). Update the existing assertions that read `period_days` or pass `period=`/`now=` (lines 217, 330-358) to use `window`.
- [ ] **Step 2: Run to verify failure.** `poetry run pytest tests/codemie/service/hosted_applications/test_usage_service.py -q` (needs `HOSTED_TEST_DATABASE_URL`; if unset the DB-backed tests skip, so also run the pure `_days` test below). Expected: the new tests FAIL (unexpected keyword `time_period`, `TimeParser` not imported).
- [ ] **Step 3: Add `test_days_is_inclusive_and_utc`** (no database): `_days(2026-11-17T23:30Z, 2026-11-18T00:10Z) == ["2026-11-17", "2026-11-18"]`; a naive-offset input such as `2026-11-18T01:00+02:00` yields `2026-11-17`. Run it, expect FAIL (`_days` undefined).
- [ ] **Step 4: Implement** `_days` replacing `_period_window` (convert to UTC before taking the date); import `TimeParser`; both functions call `TimeParser.parse(time_period, start_date, end_date)` once and use its result for the handler and for `_days`; build `period_start`/`period_end` with `isoformat()`. In `models/analytics.py` replace the two `period_days` fields with `period_start: str` and `period_end: str` (descriptions: "Start of the resolved window (UTC)" / "End of the resolved window (UTC)").
- [ ] **Step 5: Run to verify pass.** Same command as Step 2 plus `poetry run pytest tests/codemie/service/hosted_applications -q`. Expected: PASS (DB-backed ones skip when no database).
- [ ] **Step 6: Commit** `EPMCDME-17242: Resolve hosted usage window from the common time filters` (with the Copilot co-author trailer).

---

### Task 2: Router takes the three time params

**Files:**
- Modify: `src/codemie/rest_api/routers/analytics/hosted_applications.py` (remove `PERIOD_DESC`, the `period` params; update both `description` strings and the module docstring)
- Test: `tests/codemie/rest_api/routers/test_hosted_usage_routes.py`
- Regenerate: `tests/codemie/rest_api/router_guards/baselines/openapi.json`

**Interfaces:**
- Consumes: `usage_service.list_usage` / `app_usage` from Task 1.
- Produces: both routes accept `time_period: str | None`, `start_date: datetime | None`, `end_date: datetime | None` as `Query(None, ...)`; `get_hosted_usage` also keeps `sort`, `page`, `per_page`.

- [ ] **Step 1: Write the failing tests** (the file already stubs `usage_service` and records `seen`). Replace `period=7` requests: `test_list_passes_the_time_filters` (`?time_period=last_7_days&sort=unique_users&page=2&per_page=5` leads to `seen == {"time_period": "last_7_days", "start_date": None, "end_date": None, "sort": "unique_users", "page": 2, "per_page": 5}`), `test_one_app_passes_the_custom_range` (`?start_date=2026-11-01T00:00:00Z&end_date=2026-11-10T00:00:00Z`), `test_old_period_param_and_foreign_filters_are_ignored` (`?period=7&users=a@b.c&projects=p` answers 200 and `seen` has no such keys), `test_invalid_window_is_400` for both paths with `time_period=garbage` and with `start_date=2026-11-10T00:00:00Z&end_date=2026-11-01T00:00:00Z`: the file's `usage_service` stub calls the real `TimeParser.parse(time_period, start_date, end_date)` before recording, so the router's `ValueError` to 400 mapping is what is tested. Remove `test_invalid_period_is_422`. Update the `period_days` fixtures (lines 32, 52) to `period_start`/`period_end`.
- [ ] **Step 2: Run to verify failure.** `poetry run pytest tests/codemie/rest_api/routers/test_hosted_usage_routes.py -q`. Expected: FAIL (unexpected keys, 422/200 mismatch).
- [ ] **Step 3: Implement** the params in both routes and pass them through by keyword; descriptions say "for the time window given by `time_period` or `start_date`/`end_date` (default: last 30 days)"; the `Literal` import is dropped only if no longer used (`sort` still uses it).
- [ ] **Step 4: Run to verify pass.** Same command. Expected: PASS.
- [ ] **Step 5: Regenerate the OpenAPI baseline** `poetry run python -m tests.codemie.rest_api.router_guards.regenerate_baselines`, then `poetry run pytest tests/codemie/rest_api/router_guards -q`. Expected: PASS; `git diff` on the baseline shows only these two routes' parameters and the two response schemas.
- [ ] **Step 6: Lint.** `poetry run ruff check src tests/codemie/rest_api/routers/test_hosted_usage_routes.py && poetry run ruff format --check src tests` then `poetry run python scripts/check_ruff_changed.py --merge-base $(git merge-base HEAD origin/main)`. Expected: no new issues.
- [ ] **Step 7: Commit** `EPMCDME-17242: Accept the common time filters on the hosted usage endpoints`.

---

### Task 3: Documents (AC7 rewrite, filters rule)

**Files:**
- Modify: `docs/superpowers/tasks/2026-11-16-implement-the-back-end-part-of-jira-epmcdme-17242/story.md` (AC7, AC9), `spec.md` (Usage APIs bullets at lines 26-28), `plan.md` (lines 18-19, 63-73, 80), `docs/hosted-applications/architecture.md` (lines ~944-950)

- [ ] **Step 1: story.md.** AC7 text becomes the wording in the delta spec ("the time period chosen in the Analytics filters"); AC9 "for the chosen period" becomes "for the time period chosen in the Analytics filters". AC10's new sentence and D15 are already there; do not duplicate.
- [ ] **Step 2: spec.md.** Replace "a period of 7, 30 or 90 days" and the endpoint query description with the three time params and the `TimeParser` rules; add `period_start`/`period_end`; point to `spec-common-time-filters.md`.
- [ ] **Step 3: plan.md.** Update the endpoint signature lines (`period=7|30|90` becomes the three params; `period_days` becomes `period_start`, `period_end`) and the router-test line ("invalid `period` is 422" becomes "invalid window is 400").
- [ ] **Step 4: architecture.md.** Update the two endpoint bullets and any `period` sentence in the "Usage analytics" section.
- [ ] **Step 5: Verify.** `grep -rn "7, 30\|7|30\|period_days\|period=" docs/hosted-applications/architecture.md docs/superpowers/tasks/2026-11-16-implement-the-back-end-part-of-jira-epmcdme-17242/{story,spec,plan}.md` returns nothing that still describes the fixed periods.
- [ ] **Step 6: Commit** `EPMCDME-17242: Document the common time filters on hosted usage`.

---

## Self-Review

- Spec coverage: parameters, resolution, errors, buckets, daily series, response fields, caching, docs, tests: T1 to T3. Out-of-scope items are not planned.
- MR note: the changes touch an endpoint contract and the OpenAPI baseline; the MR description must still ask a reviewer to post `/sanity`. Merge together with the codemie-ui MR !2325.
