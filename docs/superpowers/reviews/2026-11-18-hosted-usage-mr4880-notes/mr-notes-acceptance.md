# Acceptance criteria: MR !4880 review notes 2545462 and 2545499 (verbatim)

Audit the diff against every requirement below. Also check that the change introduces no new patterns and aligns with the existing implementation (existing analytics routes, SecureQueryBuilder / AnalyticsQueryPipeline, TabularResponse, attribution resolver, hosted access module).

## Note 2545462 by Yana_Asadchaya

## Hosted app usage: split the Insights view and the app owner's view

Right now the Insights widget is app-centric, so it has to ignore the project and user filters. That makes it the only Insights widget that silently drops half of the filter bar. D15 records this as a reviewer decision, but I only asked to use the common time filter. Two goals that cannot share one widget:

1. **On Insights, hosted app usage behaves like every other widget.** Visibility follows the viewer's analytics role, and the time, project and user filters all apply.
2. **An app manager sees their app's usage from the app's side**: every user's opens, as aggregates only.

So please split them into two places.

### 1. Insights widget: people-centric, like the other widgets

- **The open event** is a normal ES metric event:
  - `user_id` is the person who opened the app;
  - `project` is the project the open is attributed to, by the same rule as the other events (`get_current_project` / budget attribution). That is the app's project when the viewer is a member of it, and otherwise the viewer's default project (marketplace, grant, share link). Today it is always the viewer's default project;
  - `hosted_app_id`, the app's project and the purpose stay as separate attributes.
- **The list endpoint** reads through `SecureQueryBuilder` like the other analytics routes: platform admin and auditor see everything, a project admin sees opens by users of their projects, a plain user sees only their own opens. It takes the common `time_period` / `start_date` / `end_date` / `projects` / `users`, and `usage_scope` is no longer used here.
- **The widget** shows app, opens and unique users within the filters, grouped by `hosted_app_id`. All filters apply, and there is no "filters do not apply" note.
- **No details modal on Insights.** The app name links to the app's details page when the viewer manages the app.

### 2. App details page: a Usage tab, app-centric

- **The Usage tab** is on the hosted app's details page, visible to whoever may manage the app (`access.manageable`: creator, project admin of the app's project, platform admin) and to auditors. The analytics role does not matter here.
- **Contents:**
  - opens and unique users for the chosen period, plus a histogram of opens per day;
  - all-time unique users and the last open;
  - the note "period figures start on <date>".
- **Who is counted:** every user who opened the app, aggregates only, never names or ids.
- **The period picker is on the tab itself.** There is no Insights filter bar there.
- **Data** comes from `/{app_id}/usage`, filtered by that one app id. Access is checked in PostgreSQL (out of scope answers 404), with no role-based filter. The all-time figures come from the interactions table.
- **The card** keeps its "N uses".

### Backend changes (this MR)

- `usage_events.emit_open`: set `project` by the attribution rule, as described above.
- `GET /v1/analytics/hosted-applications/usage`: switch to the `SecureQueryBuilder` / `AnalyticsQueryFilters` path with the common `projects` and `users`, and group by `hosted_app_id`. Drop `usage_scope` from it, and rethink the all-time columns for this view: the interactions table has no project, so either drop them here or label them as unfiltered.
- `GET /v1/analytics/hosted-applications/{app_id}/usage`: keep the app-access check. It now feeds the Usage tab, so the response must carry the daily histogram for the chosen period.
- Story, spec and plan: rewrite AC7, AC9 and AC10 to say that Insights is people-centric and the app's Usage tab is app-centric. Replace D15; it is not a reviewer decision.

The UI side is described on epm-cdme/codemie-ui!2325.

## Note 2545499 by Yana_Asadchaya

Two additions to the proposal above, plus the period decision for the Usage tab:

**1. Insights table: plain numbers.** Show opens and unique users as plain numbers, like the other Insights tables, not as pills. `HostedUsagePill` can be removed.

**2. Usage tab: no free period picker, a two-way switch instead.**

- **The switch has two views:**
  - "Last 30 days, by day" (the default);
  - "Last 6 months, by week".

  There are no presets beyond these two and no custom range. The endpoint takes the view instead of `time_period` / `start_date` / `end_date`, for example `view=daily_30d|weekly_6m`, so the open-ended range question goes away for this route.
- **Histogram:** two series per bucket, opens and unique users within that bucket (unique users per day in the daily view, per week in the weekly view). It is one ES query: a `date_histogram` (`calendar_interval` `day` or `week`, UTC) with a `cardinality` on `user_id` inside each bucket. The legend or a caption must say that the bucket uniques do not add up to the period's unique users.
- **Tiles** follow the selected view: opens and unique users for the 30 days or the 6 months. All-time unique users and the last open stay as they are.
- **The "period figures start on <date>" note** shows only while the release is more recent than the start of the selected view. Buckets before that date render as empty, not as zero.
- **Retention:** please confirm that the metrics index keeps `hosted_application_open_total` events for at least 6 months. If it keeps them for less, the weekly view must be limited to the retention.
