# Hosted usage endpoints: use the common time filters (change to spec.md)

> **Superseded in part (2026-11-18, MR !4880 feedback).** Insights is people-centric and the app's Usage tab is app-centric; AC7, AC9, AC10, D7 and D15 changed. See `docs/superpowers/specs/2026-11-18-hosted-usage-insights-split-design.md` and `docs/superpowers/plans/2026-11-18-hosted-usage-insights-split.md`. Where this document disagrees, those win.

Source: review of codemie-ui MR !2325, thread "use the time period from common filters, no extra picker". Reviewer's decision: change both repos, and AC7 (fixed 7/30/90 days) is no longer relevant.

## Problem

The two usage endpoints accept only `period=7|30|90`. Every other analytics endpoint takes `time_period`, `start_date`, `end_date` (hours, days, a year, custom dates). The Insights page therefore needed its own picker for this one widget.

## Decision

Replace `period` with the common time filters on both routes. Nothing else about the contract changes (scope, paging, sort, `period_available`, nullable figures, 404 for out-of-scope apps).

## Behaviour

1. **Parameters.** `GET /v1/analytics/hosted-applications/usage` and `GET /v1/analytics/hosted-applications/{app_id}/usage` take `time_period`, `start_date`, `end_date` (same names, types and UTC normalisation as `AnalyticsFilterParams`). `period` is removed. `users` and `projects` are not declared: scope is the caller's, and AC9/AC10 count every user whatever their project, so they must not be silently accepted.
2. **Resolution.** The service resolves the window with `TimeParser.parse(time_period, start_date, end_date)`, exactly as the other handlers do. This gives: last 30 days when nothing is sent, Kibana-style UTC midnight start for day-based periods, elapsed time for hour-based periods, and the custom-range rules (missing `start_date` = 30 days before `end_date`, `start_date` after `end_date` and future `end_date` rejected).
3. **Errors.** An invalid `time_period` or range raises `ValueError`, which `handle_analytics_errors` answers as 400 (it was 422 for a bad `period`). No new error type.
4. **Chart buckets.** Daily, in UTC, as in the project and user analytics charts, whatever the window. Sub-day windows (1h, 6h, 24h) therefore produce one or two daily buckets. Totals and unique users use the exact window. Hourly buckets are out of scope (YAGNI; the dashboard's other charts do not have them).
5. **`daily` series.** Zero-filled for every UTC date from `start.date()` through `end.date()` inclusive (was: exactly `period` entries). No cap on a custom range: the series is at most one small entry per day.
6. **Response fields.** `period_days` is replaced by `period_start` and `period_end` (ISO 8601 UTC timestamps of the resolved window) on both responses. `period_available`, `first_data_date`, `opens`, `unique_users`, `all_time_unique_users`, `last_opened_at`, `total`, `page`, `per_page`, `items` are unchanged. When Elasticsearch is unavailable the list stays in name order with null figures and `daily` is `[]`, as now.
7. **Caching.** Still `Cache-Control: no-store` (scope depends on the caller).

## Acceptance criteria

AC7 is reworded (story.md, spec.md, plan.md): *Given a user who sees an app in the hosted-apps view (AC9, AC10), when they select that app, then they see total opens, unique users and opens per day for the time period chosen in the Analytics filters, the all-time unique users and the time of the last open, across all users who opened it, whatever their project; period figures start at the release date and the view says so.* AC9 and AC10 drop the fixed period wording the same way. AC10 gains the sentence "The Analytics project and user filters do not narrow this view; only the time filter applies", and story.md gains D15 with the same decision (both already written in story.md). D2 and D9 keep "for a period".

## Components touched

- `rest_api/routers/analytics/hosted_applications.py`: params, `PERIOD_DESC` removed, descriptions.
- `service/hosted_applications/usage_service.py`: `_period_window` replaced by `TimeParser.parse`; `list_usage` / `app_usage` take `time_period`, `start_date`, `end_date`; `daily` and the response fields as above.
- `rest_api/models/analytics.py`: response models.
- `tests/.../router_guards/baselines/openapi.json`: regenerate with `poetry run python -m tests.codemie.rest_api.router_guards.regenerate_baselines`.
- `docs/hosted-applications/architecture.md` (endpoint list, "Usage analytics" section) and this folder's `spec.md`, `plan.md`, `story.md`.

## Tests

- Router: each predefined `time_period`, a custom range, no params (30 days), invalid `time_period` and `start_date > end_date` answer 400, the removed `period` param is ignored by FastAPI (assert it no longer shapes the window).
- Service: window passed to the handler per case; `daily` length and zero-fill for a 1h window (today only), 7 days, a custom range; `period_start`/`period_end` in both responses; unavailable-ES path unchanged.
- Existing hosted usage tests that pass `period=` are updated, not duplicated.

## Out of scope

Hourly chart buckets, `users`/`projects` filters on these endpoints, a cap on custom ranges, any change to scope rules or the 404 behaviour.

## Risks

- Contract change on an unreleased endpoint (feature flag `features:hostedApplications`, MR !4880 not merged): no other consumer, so no compatibility shim. Both MRs must merge together.
- `last_month` exists in the UI `TimePeriod` enum but not in `TimeParser.PERIODS`. The plan checks how the filter bar avoids sending it; if it can reach this endpoint it will be a 400 like on the other analytics routes, not something this change patches.
