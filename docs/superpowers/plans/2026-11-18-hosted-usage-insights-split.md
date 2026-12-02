# Hosted app usage: Insights split Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the Insights hosted-app list people-centric (role-scoped, all common filters, tabular) and keep per-app figures on `/{app_id}/usage` for the app's Usage tab.

**Architecture:** The open event gets the attributed `project`; the list endpoint reads Elasticsearch through `AnalyticsQueryPipeline.secure_query` (which wraps `SecureQueryBuilder`) and groups by `hosted_app_id`; one short PostgreSQL query per page adds name, owner and `manageable`. `{app_id}/usage` is unchanged in behavior.

**Tech Stack:** FastAPI, SQLAlchemy async, Elasticsearch aggregations, pytest (`tests/codemie/service/hosted_applications`, `tests/codemie/rest_api/routers`).

**Spec:** `docs/superpowers/specs/2026-11-18-hosted-usage-insights-split-design.md` (EPMCDME-17242, MR !4880 note 2545462).

## Global Constraints

- Repo rules (AGENTS.md): run or write tests and do git operations only when the user asks; load `.ai-run/guides/quality-gates.md` before running `make ruff`/tests; the MR description must ask for `/sanity`.
- Naming stays "opens", `opens`, `unique_users`, `last_opened_at` (decision: not "uses").
- No user name, email or id in any usage response (NG2); the owner's display name is the only personal field.
- The list reaches Elasticsearch only through `SecureQueryBuilder` (via `AnalyticsQueryPipeline.secure_query`); no hand-written role logic.
- The list has no all-time columns (`all_time_unique_users`, `last_opened_at` are dropped from it).
- `/{app_id}/usage` keeps `usage_scope`/`scope_condition`, the hosted 404 for out-of-scope, and its own response model.
- OpenAPI baseline `tests/codemie/rest_api/router_guards/baselines/openapi.json` is patched by hand (no `codemie_enterprise`).
- Old events are not backfilled.

## Review Focus

- Viewer is a member of the app's project but the app is `is_global`: the event carries the viewer's default project, not the app's.
- Viewer has no default project and is not a member: `project` key absent, the open is invisible to role-scoped Insights (documented, not an error).
- Plain user: sees only own opens, and only those whose `project` is one of their projects (SecureQueryBuilder rule); an open attributed to the app's project counts for that project's admin.
- Page slice after dropping purged apps may hold fewer than `per_page` rows; `total` still comes from the cardinality aggregation.
- `sort=unique_users` ties and `sort=opens` ties rank by app id ascending, so paging is stable.
- Empty result (no opens in the filters): empty rows, `total_count` 0, no error.
- Elasticsearch down: follows the repository's own fail-open/503 rule like every other Insights table (the list no longer returns PostgreSQL-only figures).

---

### Task 1: Attribute the open event's `project`

**Files:**
- Modify: `src/codemie/service/hosted_applications/usage_events.py`
- Modify: `src/codemie/service/hosted_applications/launch.py` (`issue`, the `opened = SimpleNamespace(...)` line)
- Test: `tests/codemie/service/hosted_applications/test_usage_events.py`, `tests/codemie/service/hosted_applications/test_launch.py`

**Interfaces:**
- Produces: `attributed_project(user: User, app: Any) -> str | None` in `usage_events.py`; `emit_open(user, app, version_id, purpose)` unchanged signature, `app` now needs `.is_global`.

- [ ] **Step 1: Write failing tests** in `test_usage_events.py` (a `User` double with `project_names`, `admin_project_names`, `default_project`, `email`, `username`):
  - `test_member_of_the_app_project_is_attributed_to_it`: member of "P1", app project "P1", not global → `attributes["project"] == "P1"`, and `hosted_app_project == "P1"`.
  - `test_non_member_is_attributed_to_the_default_project`: viewer in "P2", default "P2", app "P1" → `project == "P2"`, `hosted_app_project == "P1"`.
  - `test_global_app_is_attributed_to_the_default_project`: member of "P1", default "P2", `is_global=True`, app "P1" → `project == "P2"`.
  - `test_no_default_and_not_member_omits_project`: no projects → `"project" not in attributes`.
  - Update the D14/AC11a test (line ~118): a user who opens an app of a project they belong to is counted by `SecureQueryBuilder` of that project's admin; a non-member's open is not.
- [ ] **Step 2: Run** `pytest tests/codemie/service/hosted_applications/test_usage_events.py -v` — expect the new tests to FAIL.
- [ ] **Step 3: Implement `attributed_project`** with `attribution_input_for_user(user, kind=AssetKind.<assistant-like asset kind used for non-CLI assets>, asset_project=app.project, is_global=app.is_global)` then `select_target(...)[0] or user.effective_default_project()`; use it for `MetricsAttributes.PROJECT` in `emit_open` (key omitted when `None`). Pick the existing non-CLI, non-NO_ASSET `AssetKind` member (see `attribution_resolver.AssetKind`); no funded probe, no LiteLLM context.
- [ ] **Step 4: In `launch.issue`**, build `opened = SimpleNamespace(id=app.id, project=app.project, is_global=app.is_global), version.id`; update `test_launch.py` expectations for the emitted app object.
- [ ] **Step 5: Run** `pytest tests/codemie/service/hosted_applications/test_usage_events.py tests/codemie/service/hosted_applications/test_launch.py -v` — expect PASS (only when the user asks to run tests).

### Task 2: Handler: ranked list over the secure query

**Files:**
- Modify: `src/codemie/service/analytics/handlers/hosted_usage_handler.py`
- Test: `tests/codemie/service/analytics/test_hosted_usage_handler.py`

**Interfaces:**
- Consumes: `AnalyticsQueryPipeline.secure_query(start, end, filters) -> dict`, `AnalyticsQueryPipeline.search_aggregation(body) -> dict`.
- Produces: `RankedApps(rows: list[tuple[UUID, int, int]], total: int)` (frozen dataclass) and `HostedUsageHandler.ranked(pipeline, start, end, filters, sort, *, size) -> RankedApps`. Removes `_app_filter` and the old `ranked(app_ids, ...)`. `for_app` and `PeriodUnavailable` stay (the tab).

- [ ] **Step 1: Write failing tests** with a fake pipeline whose `secure_query` returns a fixed bool query and whose `search_aggregation` records the body and returns canned buckets:
  - `test_ranked_keeps_the_secure_query_and_adds_purpose`: body `query.bool.filter` contains the secure query's filters and the term `PURPOSE_FIELD == "published_view"`; metric filter comes from `filters.metric_filters` (the pipeline), not re-added here.
  - `test_ranked_buckets_by_app_id_sorted_by_opens`: aggs `apps.terms.field == APP_ID_FIELD`, `size == size`, `order == [{"_count": "desc"}, {"_key": "asc"}]`, sub-agg `unique_users` cardinality.
  - `test_ranked_sorted_by_unique_users`: order `[{"unique_users": "desc"}, {"_key": "asc"}]`.
  - `test_ranked_reports_the_total_from_cardinality`: aggs include `total_apps.cardinality` on `APP_ID_FIELD` with `precision_threshold == CARDINALITY_PRECISION`; `RankedApps.total` equals its value; rows parsed as `(UUID, opens, unique_users)`.
  - `test_ranked_with_size_zero_asks_nothing`: returns `RankedApps([], 0)`, no search call.
- [ ] **Step 2: Run** the handler tests — expect FAIL.
- [ ] **Step 3: Implement** `ranked` per the tests, calling `pipeline.secure_query(start, end, filters)`, appending the purpose term to its `bool.filter`, and `pipeline.search_aggregation(body)`; no `PeriodUnavailable` conversion here (the repository's own unavailable rule applies).
- [ ] **Step 4: Run** the handler tests — expect PASS.

### Task 3: Service: people-centric list and page details

**Files:**
- Modify: `src/codemie/service/hosted_applications/usage_service.py` (`list_usage` rewritten; delete `_scope_ids`, `_page_rows`)
- Modify: `src/codemie/repository/hosted_applications/usage_repository.py`
- Test: `tests/codemie/service/hosted_applications/test_usage_service.py`, `tests/codemie/service/hosted_applications/test_usage_repository.py`, `tests/codemie/service/hosted_applications/test_query_plans.py`

**Interfaces:**
- Consumes: `HostedUsageHandler.ranked` (Task 2), `access.manageable(apps, user_id_expr)`.
- Produces: `usage_repository.page_details(session, user_id: str, app_ids: Collection[UUID]) -> dict[UUID, PageRow]` where `PageRow` has `name`, `project`, `created_by`, `manageable: bool`, only for `lifecycle_state == 'active'` apps (purged ids absent); and
  `usage_service.list_usage(sessions, handler, user, *, time_period, start_date, end_date, users, projects, sort, page, per_page) -> dict` returning the `ResponseFormatter.format_tabular_response` dict.

- [ ] **Step 1: Write failing repository tests**: `page_details` returns name/project/creator and `manageable` true for creator, project admin of the app's project and platform admin, false for a plain member and an auditor; a purged app id is absent; one statement for N ids (assert via the query-plan helper in `test_query_plans.py`, index on primary key).
- [ ] **Step 2: Write failing service tests** (fake pipeline/handler, seeded apps from `test_usage_scope.PERSONAS`):
  - `test_list_is_tabular_with_filters_echo`: result has `data.columns` ids `["app_id","name","project","owner","opens","unique_users","manageable"]`, `metadata.filters_applied` carries the given `time_period`, `users`, `projects`, `pagination.total_count == RankedApps.total`.
  - `test_list_has_no_all_time_columns`: neither `all_time_unique_users` nor `last_opened_at` appears in columns or rows.
  - `test_list_pages_from_the_ranking`: page 1 / per_page 2 slices `rows[2:4]` of the ranking and passes `size == (page+1)*per_page` to the handler.
  - `test_list_drops_apps_missing_from_page_details`: a purged id is not in the rows; `total_count` unchanged.
  - `test_list_rows_carry_manageable_and_owner_display_name`; `test_list_never_contains_user_fields` (privacy walk, as the existing test).
  - `test_filters_reach_the_pipeline`: the `AnalyticsQueryFilters` given to the handler has `metric_filters == [MetricName.HOSTED_APPLICATION_OPEN_TOTAL.value]`, the `users`, `projects`, and window.
  - Remove or rewrite the tests of the dropped scope/tail behavior (zero-open tail, `_scope_ids`).
- [ ] **Step 3: Run** the three test files — expect FAIL.
- [ ] **Step 4: Implement `page_details`** (one `select` over `_APPS` with `access.manageable(_APPS, user_id).label("manageable")`, `where id in ids and lifecycle_state == 'active'`).
- [ ] **Step 5: Implement `list_usage`**: `TimeParser.parse(...)`; `filters = AnalyticsQueryFilters(metric_filters=[...], time_period, start_date, end_date, users, projects, page, per_page)`; `pipeline = AnalyticsQueryPipeline(user, handler.repository)`; `ranked = await handler.ranked(pipeline, start, end, filters, key, size=(page+1)*per_page)`; one short session for `page_details` (released before returning); rows in rank order; response via `ResponseFormatter.format_tabular_response(columns, rows, tabular_filters_applied(filters, start, end), elapsed_ms, page=page, per_page=per_page, total_count=ranked.total)`. Columns: `{"id","label","type"}` with `app_id/name/project/owner` string, `opens/unique_users` number, `manageable` json (JSON boolean). `sort` falls back to opens when unknown (`SORT_FIELDS`).
- [ ] **Step 6: Run** the three test files — expect PASS.

### Task 4: Route, response model, OpenAPI baseline

**Files:**
- Modify: `src/codemie/rest_api/routers/analytics/hosted_applications.py`
- Modify: `src/codemie/rest_api/models/analytics.py` (delete `HostedUsageItem`, `HostedUsageOwner`, `HostedUsageListResponse`; keep `HostedUsageDay`, `HostedUsageAppResponse`)
- Modify: `tests/codemie/rest_api/router_guards/baselines/openapi.json` (by hand)
- Test: `tests/codemie/rest_api/routers/test_hosted_usage_routes.py`

**Interfaces:**
- Consumes: `usage_service.list_usage` (Task 3).
- Produces: `GET /v1/analytics/hosted-applications/usage` with `response_model=TabularResponse`, parameters from `AnalyticsQueryParams = Depends()` (`time_period`, `start_date`, `end_date`, `users`, `projects`, `page`, `per_page`) plus `sort: Literal["opens","unique_users"]`; no `usage_scope` text in summary or description.

- [ ] **Step 1: Write failing route tests**: 200 returns `data.columns`/`data.rows`/`metadata`/`pagination` (assert `TabularResponse` keys); `users` and `projects` are forwarded as lists; `sort` forwarded; feature-off still 403; invalid window still 400; `{app_id}/usage` keeps the hosted 404 and gains explicit tests for the Usage tab: `test_app_usage_daily_covers_every_day_of_the_chosen_period_zero_filled` (window of N days → N `daily` entries, missing days 0, in UTC date order), `test_app_usage_figures_ignore_users_and_projects_filters` (no role-based ES filter: the ES body has only the metric, purpose, time range and the one app id), `test_auditor_and_manager_see_it_but_plain_member_gets_the_hosted_404`.
- [ ] **Step 2: Run** `pytest tests/codemie/rest_api/routers/test_hosted_usage_routes.py -v` — expect FAIL.
- [ ] **Step 3: Implement** the route: `_reply(TabularResponse, data)` (keep `Cache-Control: no-store`); rewrite the description to: role-scoped like the other Insights tables (platform admin and auditor see all, project admin the opens by users of their projects, a plain user only their own), all common filters apply, grouped by `hosted_app_id`, paging is zero-indexed.
- [ ] **Step 4: Patch the OpenAPI baseline by hand**: the list path's response schema becomes `TabularResponse` with the new query parameters and description; remove the three deleted schemas.
- [ ] **Step 5: Run** the route tests and `tests/codemie/rest_api/router_guards` — expect PASS.

### Task 5: Rewrite story, spec, plan and architecture doc

**Files:**
- Modify (all under `docs/superpowers/tasks/2026-11-16-implement-the-back-end-part-of-jira-epmcdme-17242/`): `story.md` (AC7, AC9, AC10, AC11a, D3, D7, D13, D14, D15), `spec.md` (Usage APIs bullets and "Existing analytics" paragraph), `plan.md` (contract section, Tasks 3, 7, 8, 9, coverage line), `spec-common-time-filters.md` and `plan-common-time-filters.md` (superseded note at the top)
- Modify: `docs/hosted-applications/architecture.md` ("Usage analytics" section, lines ~942-951)

- [ ] **Step 1: story.md.** AC9 → "Given the Analytics page, when any user opens the hosted apps view, they see the apps their allowed opens belong to with opens and unique users within all Analytics filters (time, project, users), grouped by app; platform admin and auditor see all, a project admin the opens by users of their projects, a plain user their own opens." AC10 (people-centric visibility and the way into the app side) → "Insights visibility follows the viewer's analytics role like every other widget; the app name links to the app's details page when the viewer manages the app (`manageable`); Insights has no per-app details modal." AC7 (app-centric) → "On the app's details page, a Usage tab, visible to those who manage the app (creator, project admin of the app's project, platform admin) and to auditors whatever their analytics role, shows opens and unique users for the period chosen on the tab (its own picker, no Insights filter bar), a histogram of opens per day, all-time unique users, the last open and the note that period figures start on the release date, across every user who opened the app, aggregates only, never names or ids." **AC8** is reworded too (it still says "hosted-apps view ... not listed"): a user who may not manage the app and is not an auditor gets 404 on `/{app_id}/usage`; the Insights list is governed by AC9 and AC10 instead. AC11a/D14: the user counts under the project the open is attributed to (the app's project when the viewer is a member and the app is not global, otherwise the viewer's default project). D3: Usage tab on the app page is back. D7 and D13 reworded to match. **Replace D15** (it is not a reviewer decision, so no "reviewer decision" attribution): "Do the common project and user filters apply to the hosted-apps view in Insights? → Yes, all of them, with role-based visibility like every other Insights widget (people-centric); per-app usage lives on the app's Usage tab (app-centric) — proposed by PO: feedback on MR !4880".
- [ ] **Step 2: spec.md** Usage APIs bullets: list = people-centric, `TabularResponse`, no all-time columns, zero-open apps not listed; one-app view unchanged; Existing analytics: `project` is the attributed project, not always the default.
- [ ] **Step 3: plan.md / the two common-time-filters docs**: update the contract section and Tasks 3, 7, 8, 9 text; mark the common-time-filters spec/plan as superseded by `2026-11-18-hosted-usage-insights-split-design.md` for AC7/AC9/AC10.
- [ ] **Step 4: architecture.md** "Usage analytics": the list endpoint, its parameters and role scoping, the `project` attribution rule, the tabular response, `/{app_id}/usage` for the Usage tab; remove "usage_scope" from the list description.
- [ ] **Step 5: Check** with `grep -n "usage_scope\|filters do not\|D15" docs/hosted-applications/architecture.md docs/superpowers/tasks/2026-11-16-implement-the-back-end-part-of-jira-epmcdme-17242/*.md` that no stale statement remains.

### Task 6: Two-way view window and the retention guard (delta, note 2545499)

**Files:**
- Modify: `src/codemie/configs/config.py` (add `HOSTED_USAGE_RETENTION_DAYS: int = Field(default=180, ge=7)` beside `ACTIVITY_EVENTS_RETENTION_DAYS`)
- Create: `src/codemie/core/hosted_applications/usage_view.py`
- Test: `tests/codemie/core/hosted_applications/test_usage_view.py`

**Interfaces:**
- Produces: `View = Literal["daily_30d", "weekly_6m"]`; frozen dataclass `ViewWindow(view, interval: Literal["day","week"], start: datetime, end: datetime, retention_limited: bool)`; `view_window(view: View, now: datetime, retention_days: int) -> ViewWindow`; `bucket_starts(window: ViewWindow) -> list[datetime]` (UTC midnights, zero-fill axis); `bucket_end(window: ViewWindow, start: datetime) -> datetime`.

- [ ] **Step 1: Write failing tests** (pure, no DB; `NOW = 2026-11-18 12:00 UTC`, a Wednesday):
  - `test_daily_window_is_30_calendar_days_ending_today`: start 2026-10-20 00:00 UTC, end NOW, interval "day", `retention_limited` False, `len(bucket_starts) == 30`.
  - `test_weekly_window_starts_on_the_monday_of_the_week_182_days_back`: 182 days before NOW is 2026-05-20 (Wednesday) so start is Monday 2026-05-18 with retention 400; interval "week"; `retention_limited` False; every bucket start is a Monday; last bucket start 2026-11-16.
  - `test_default_retention_moves_the_weekly_start_up_to_the_next_week_boundary`: retention 180 → floor 2026-05-22 12:00 → effective start Monday 2026-05-25, `retention_limited` True, no bucket starts before it.
  - `test_retention_below_the_daily_window_limits_the_daily_view_too`: retention 10 → start 2026-11-09 00:00 (next midnight after 2026-11-08 12:00), limited True.
  - `test_retention_at_or_above_the_window_changes_nothing` (retention 183 for weekly).
  - `test_bucket_end_is_one_day_or_one_week_after_the_start`.
- [ ] **Step 2: Run** `pytest tests/codemie/core/hosted_applications/test_usage_view.py -v` — expect FAIL (module missing).
- [ ] **Step 3: Implement** per the design delta: nominal start by view; retention floor `now - timedelta(days=retention_days)` rounded up to the next bucket boundary (midnight for day, Monday 00:00 for week, unchanged when already on a boundary); effective start is the later of the two; `retention_limited` is true when the effective start is later than the nominal start.
- [ ] **Step 4: Run** the test file — expect PASS.

### Task 7: Handler: one histogram query with unique users per bucket

**Files:**
- Modify: `src/codemie/service/analytics/handlers/hosted_usage_handler.py`
- Test: `tests/codemie/service/analytics/test_hosted_usage_handler.py`

**Interfaces:**
- Consumes: `ViewWindow.interval` (Task 6).
- Produces: `AppPeriodUsage(opens: int, unique_users: int, buckets: dict[str, tuple[int, int]])` (key `YYYY-MM-DD`, value `(opens, unique_users)`) replacing `daily`; `HostedUsageHandler.for_app(app_id: UUID, start: datetime, end: datetime, interval: Literal["day","week"]) -> AppPeriodUsage`.

- [ ] **Step 1: Write failing tests:** `test_for_app_asks_one_histogram_with_unique_users_per_bucket` (body aggs: `buckets.date_histogram == {"field": "@timestamp", "calendar_interval": interval, "time_zone": "UTC", "format": "yyyy-MM-dd", "min_doc_count": 0}`, its sub-aggregation `unique_users` cardinality on `attributes.user_id.keyword` with `precision_threshold` 3000, plus top-level `opens` value_count and `unique_users`), parametrized for `"day"` and `"week"`; `test_for_app_parses_buckets_into_opens_and_unique_users`; `test_for_app_without_hits_is_zero`; the unavailable test stays.
- [ ] **Step 2: Run** the handler tests — expect FAIL.
- [ ] **Step 3: Implement** the new aggregation and parsing in `for_app`; keep the filters (metric, purpose, range, the app id).
- [ ] **Step 4: Run** — expect PASS.

### Task 8: Service, route, contract and documents

**Files:**
- Modify: `src/codemie/service/hosted_applications/usage_service.py` (`app_usage` takes `view`; add `_now()`), `src/codemie/rest_api/routers/analytics/hosted_applications.py`, `src/codemie/rest_api/models/analytics.py`, `tests/codemie/rest_api/router_guards/baselines/openapi.json`
- Modify: the story, spec, plan, `docs/hosted-applications/architecture.md` (AC7, D16, D17, one-app bullets, endpoint list, settings note)
- Test: `tests/codemie/service/hosted_applications/test_usage_service.py`, `tests/codemie/rest_api/routers/test_hosted_usage_routes.py`

**Interfaces:**
- Consumes: `view_window`, `bucket_starts`, `bucket_end` (Task 6), `for_app` (Task 7), `config.HOSTED_USAGE_RETENTION_DAYS`.
- Produces: `usage_service.app_usage(sessions, handler, user, app_id: str, *, view: View = "daily_30d") -> dict` returning `view, interval, period_start, period_end, retention_limited, first_data_date, period_available, opens, unique_users, buckets: [{start, opens, unique_users}], all_time_unique_users, last_opened_at`; models `HostedUsageBucket(start: str, opens: int | None, unique_users: int | None)` and `HostedUsageAppResponse` with these fields (`HostedUsageDay` and `daily` removed); route `GET .../{app_id}/usage?view=daily_30d|weekly_6m`.

- [ ] **Step 1: Write failing service tests** (rewrite the one-app tests; `_now` monkeypatched to 2026-11-18 12:00 UTC): `test_one_app_daily_view_covers_30_days_zero_filled`; `test_one_app_weekly_view_has_week_buckets_and_the_retention_guard_marks_it` (default retention → `retention_limited` True, `period_start` is the guarded start); `test_one_app_buckets_before_the_first_data_date_are_null_and_the_containing_one_keeps_its_numbers`; `test_one_app_bucket_uniques_come_from_the_histogram_and_the_period_figure_from_the_top_level_aggregation`; the scope matrix, "refused equals missing", the no-role-filter test and the "unavailable" test (`period_available` False, `buckets == []`) are kept and adapted; remove the `TimeParser` window tests for the one-app view.
- [ ] **Step 2: Write failing route tests:** `view` default is `daily_30d` and is forwarded; `view=weekly_6m` forwarded; an unknown `view` is 422; `time_period`, `start_date`, `end_date` are not accepted on this route (not forwarded); the list tests stay.
- [ ] **Step 3: Run** both files — expect FAIL.
- [ ] **Step 4: Implement** `app_usage` (guard in PostgreSQL first as today; window from `view_window(view, _now(), config.HOSTED_USAGE_RETENTION_DAYS)`; bucket list from `bucket_starts`; a bucket whose end is on or before `first_data_date` gets `None, None`; Elasticsearch unavailable → `period_available` False, period figures `None`, `buckets: []`), the route (a `view` query parameter with description of the two views and the retention note; remove the common time parameters here), the models.
- [ ] **Step 5: Patch the OpenAPI baseline** from the real route spec as in Task 4 (parameters, the new response schema, remove `HostedUsageDay`), then run `tests/codemie/rest_api/router_guards`.
- [ ] **Step 6: Documents.** AC7: the Usage tab has the two views and nothing else, the tiles follow the view, the histogram shows opens and unique users per bucket with the caption that bucket uniques do not add up, buckets before the release date are empty (not zero), and the note shows only while the release is later than the view's start. D16: "Which periods does the Usage tab offer? → Only 'last 30 days, by day' and 'last 6 months, by week', no custom range — proposed by PO: feedback on MR !4880 (note 2545499)". D17: "Retention of the open events → the weekly view is limited by `HOSTED_USAGE_RETENTION_DAYS` (default 180, set to the real index retention), the response says when it was limited — proposed by PO: feedback on MR !4880 (note 2545499)". Update the one-app bullets in spec.md and plan.md, the endpoint list in architecture.md, and mark the delta applied in the design doc.
- [ ] **Step 7: Run** the hosted, analytics and router-guard areas, then `make ruff`-equivalent (`ruff check`, `ruff format --check`).

## Self-review

- Spec coverage: `emit_open` attribution (T1), `SecureQueryBuilder` path with common filters and `usage_scope` removed from the list (T2, T3, T4), all-time columns dropped (T3), tabular shape (T3, T4), `{app_id}/usage` keeps the check and the daily histogram (T4 test), docs and D15 (T5). Calls from the design doc: purged dropped (T3), zero-open apps not listed (T3), `usage_scope` kept on one-app only (T4).
- Types: `RankedApps` (T2) is consumed by `list_usage` (T3); `page_details` (T3) feeds rows; `TabularResponse` (T4) wraps T3's dict.
- Proportion: five tasks, signatures and test names, no code bodies.
- Open for the builder: exact `AssetKind` member in T1, `PageRow` representation, label text of the columns.

## MR note

The MR description must ask a reviewer to post `/sanity` (this branch touches a migration and security-relevant code). Repo rule: no tests and no commits until asked.
