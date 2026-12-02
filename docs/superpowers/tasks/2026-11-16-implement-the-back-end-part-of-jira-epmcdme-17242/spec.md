# Hosted app usage analytics: backend (codemie) - Spec

Parent story: `story.md` (approved; decisions D1-D14, ACs below keep its ids). This spec covers only the `codemie` backend child. Paths and line numbers come from `technical-analysis.md`, written against another worktree; confirm them at plan time.

## Goal

Count successful hosted-app Opens, keep a per-app, per-user interaction record, and expose aggregate-only APIs so the UI can show unique users on cards and app pages, and an all-apps and one-app view on the Analytics page.

## Behavior

**Recording (AC1-AC4, D8, D10).** On a successful launch with purpose `published_view` (Open), in the same place the `app.launch` audit row is written (`service/hosted_applications/launch.py:187-201`), do two things:
- Upsert the per-app, per-user record: create it, or set `last_opened_at` to the greater of the old and new value.
- Emit one usage event to the ES metrics store through the log-metric path only (the structured metric log line shipped to ES). It creates no OTel instrument, so no user, app or version becomes a metric label (AR-3; the `HostedRequestMonitoring` rule that identities are not labels stays). If `BaseMonitoringService.send_count_metric` also registers an OTel counter, a log-only variant is used instead. A new `MetricName` carries the user, the viewer's effective default project (none if the user has none, never the app's project), the app's project as a separate attribute, the app id, the version and a `purpose` attribute (always `published_view` for now).

Preview (`owner_preview`) and every refused launch record nothing. A failure of the upsert or the event is caught and logged, and the launch still succeeds.

**Write seam (AR-2).** The hook sits in the launch service next to the `app.launch` audit write (`launch.py:187-201`), inside the launch's own transaction and hosted-pool connection, so it costs no second checkout. The upsert runs in a savepoint (nested transaction) whose errors are swallowed and logged as a dropped write; a failure rolls back only the savepoint, never the launch. The ES event is emitted after the launch commits and cannot affect it. Share-link opens set a 400 ms `lock_timeout` before the launch; the upsert runs under that timeout, and a timeout is a swallowed dropped write like any other. Opens with no authenticated user id record nothing, since the record is per user (assumption; confirm against the share-link path at plan time).

**Per-user record (D5, AC6).** A new hosted-DB table `hosted_application_user_interactions` (model and repository follow the `hosted_application_*` naming), one row per (app, user), holding only `last_opened_at` besides the keys. `open_count` and `first_opened_at` are not stored: no requirement reads them, and a column is added only when one does. Unique users is `COUNT(*)` per app, computed on read and never stored on the app. It follows the assistant interaction pattern (`record_usage`, `get_unique_users_count` in `repository/assistants/assistant_user_interaction_repository.py`).

**Seed (AC6a, D9, AR-5).** The Alembic migration creates the table and chains from the current Alembic head (verify the head at plan time). A one-time backfill reads `hosted_application_operations` rows with `action='app.launch'` and `audit_details->>'purpose'='published_view'`, created before the cut-off, grouped by (app, actor). The cut-off is the release date: one timestamp that is both the first time live recording is active and the first-data date of the period figures. The backfill is an assignment, not an addition: it inserts a row per (app, user) with `last_opened_at` from the audit maximum, and on conflict keeps the greater of old and new, so a re-run changes nothing and never moves a live row backwards. A marker guards it so it runs once. It reads only audit rows before the cut-off, so it is safe across a rolling deploy where old and new pods overlap. The seed skips purged apps. Opens served by old pods after the cut-off are folded in by an idempotent catch-up (`reconcile_from_audit`, `MAX(created_at)` per (app, user) from audit rows since the cut-off, same upsert) that runs in the retention loop and stops 24 hours after the cut-off; no counter is stored, so repeating it cannot double count. A marker row no longer records whether it ran.

**Unique users on the app (AC5).** The hosted projections used by the card list and the details endpoint gain `unique_users_count`. It is returned for published apps to any user who can see them, with the same rules as the assistant count. The count is an aggregate over the records table and is batched per page, not queried per app.

**Usage APIs (AC7-AC11).** Aggregates only. No user name, email or id appears in any response (NG2).
- Insights list (people-centric, AC9, AC10). `GET /v1/analytics/hosted-applications/usage` returns a `TabularResponse` like the other Insights tables, grouped by `hosted_app_id`, through `AnalyticsQueryPipeline.secure_query` (`SecureQueryBuilder`): the caller's analytics role scopes it (platform admin and auditor everything, project admin the opens by users of their projects, plain user their own) and `time_period`/`start_date`/`end_date`/`projects`/`users` all apply, plus `sort` (`opens` or `unique_users`), `page`, `per_page`. Columns: `app_id`, `name`, `project`, `owner` (display name), `opens`, `unique_users`, `manageable` (the caller manages the app, so the UI links to its details page). No all-time columns (the interactions table has no project or user, so they cannot follow the filters); apps without opens are not listed; apps no longer active are left out of the page; `usage_scope` is not used. If Elasticsearch is unavailable the route follows the repository's own rule, like every other Insights table. The list is open to every authenticated user.
- One-app view (app-centric, the Usage tab, AC7, AC8). `GET /v1/analytics/hosted-applications/{app_id}/usage?view=daily_30d|weekly_6m` (default `daily_30d`; an unknown view answers 422; `time_period`, `start_date`, `end_date`, `users` and `projects` are not accepted). Windows are UTC: the last 30 calendar days by day, or the last 6 months by ISO week starting on the Monday of the week that holds today minus 182 days; the start is always a bucket start. The window never starts before `HOSTED_USAGE_RETENTION_DAYS` (default 180): the start moves up to the next bucket boundary and `retention_limited` is true (D17). One Elasticsearch query: a `date_histogram` (`calendar_interval` day or week, UTC) with a `cardinality` of `user_id` per bucket, plus the window's opens and unique users (their own cardinality: bucket uniques do not add up). Response: `view`, `interval`, `period_start`, `period_end`, `retention_limited`, `first_data_date`, `period_available`, `opens`, `unique_users`, `buckets: [{start, opens, unique_users}]` zero-filled (`null` figures for a bucket that ends on or before `first_data_date`), `all_time_unique_users`, `last_opened_at`. Access is checked in PostgreSQL against the app (`usage_scope`/`scope_condition`: whoever may manage it, platform admins and auditors); anyone else is refused (AC8) with the same error as for a missing app. There is no role-based Elasticsearch filter: every user who opened the app is counted, whatever their project (D6).
- Period figures come from the ES usage events (D9) and start at the release date. They are best-effort and approximate: the event is a log line whose loss the app cannot see, and ES unique users is a cardinality estimate. All-time unique users and last open come from the exact Postgres records table. All-time is not the sum of the periods, and a period figure may differ from, or exceed, the all-time one. The response carries the first-data date (the release date, the same one as the seed cut-off) so the UI can say so.
- The open event's `project` is the attributed project (D12); the app's project is a separate attribute (`hosted_app_project`). The Insights list does not filter on it: the secure query filters on `project` like every other event. The one-app view filters only on the app id.
- One scope function (AR-4), beside the hosted access module, takes the user and returns one of two shapes: `all` (eligible platform admin, auditor) or `managed` (everyone else, including project admins). The one-app guard calls it. The Insights list does not (D7). The guard answers as for a missing app when the app does not match. This rule may differ from who can launch an app; that is intended and tested.

**Existing analytics (D11, D12, AC11a, D14).** The open event carries the attributed project in the standard project field (D12): the app's project when the viewer is a member of it and the app is not global, otherwise the viewer's effective default project, by `attribution_input_for_user` and `select_target` (no funded walk, no LiteLLM context). Existing reads (summary unique users, DAU/MAU, users filter, projects list) and the Insights hosted list count the viewer under that project only. The app's project also lives in `hosted_app_project`, which existing handlers ignore. A test shows that a member's open is visible to a project admin of the app's project and not to one of an unrelated project, and that a non-member's open follows their default project.

**Lifecycle (AC12).** The purge in `service/hosted_applications/retention.py` also deletes the app's rows in `hosted_application_user_interactions`. A purged app is absent from the usage views. Events already in ES keep the store's own retention. Deleting an app version does not touch the records.

## Acceptance criteria (backend scope)

AC1-AC4, AC5 (API side: the count on card and details responses), AC6, AC6a, AC7-AC10 (APIs), AC11, AC11a, AC12 as written in `story.md`. The UI wording of AC5, AC7, AC9 and AC10 is for `codemie-ui`.

## Non-goals

- All `codemie-ui` work: marketplace card, app page, and the Analytics hosted-apps view. The backend only exposes the APIs they consume.
- NG1 time spent in an app; NG2 any list of individual users; NG3 export; NG4 changing audit (180 days) or metrics-store retention; NG5 card impressions, searches and per-file gateway requests; NG6 Preview usage; NG7 the Marketplace Management view.
- The Usage tab UI on the app's details page (D3) is for `codemie-ui`; the backend serves it from `/{app_id}/usage`. The app page's own responses carry only the unique-user count (AC5).
- A stored counter on the app row, or a Redis counter (D5; the old removal in `architecture.md:786-797` is respected).
- Changing the `HostedRequestMonitoring` OTel metrics, which stay label-free.
- Backfilling period (ES) data from audit rows.
- A Postgres daily rollup for period figures (AR-1 Plan B).

## Decisions

- Unique users computed from the per-app, per-user table at read time over a stored counter on the app — user (D5)
- Period figures from ES events over the audit rows, so they start at release — proposed by PO (D9)
- Period figures kept on ES and stated as best-effort and approximate, with all-time (Postgres) not the sum of periods, over a Postgres daily rollup — user, answers AR-1
- Per-user table keeps only what is read (`last_opened_at`), over also storing `open_count` and `first_opened_at` — user, answers AR-1
- One release date is both the seed cut-off and the first-data date, over two separate dates — user, answers AR-1
- One-time seed from 180 days of Open launch rows, Open only, to give a non-zero all-time count — proposed by PO (D9)
- Seed is an idempotent assignment from audit rows before the cut-off, plus a 24-hour idempotent catch-up for old-pod opens, over an additive backfill or a stored `usage_count` — my call (AR-5), revised after review (MR !4880): no counter, so no double count to guard
- An open is a successful launch (ticket issued) over a loaded app — proposed by PO (D10)
- Preview not counted — user (D8)
- Open event carries the attributed project (the app's project for a member of a non-global app, otherwise the viewer's default project) as its project, and the app's project as a separate attribute — proposed by PO: feedback on MR !4880 (D12)
- Hosted-app opens count as platform activity under the project they are attributed to — user (D11)
- Insights list scoped by the viewer's analytics role (SecureQueryBuilder); the one-app Usage tab scoped by the app (manage rights and auditors) — proposed by PO: feedback on MR !4880 (D7, D15)
- Owner and managers see one app's usage across all viewers — user (D6); "managers" is `access.manageable`, not creator-only, after review (MR !4880)
- Usage reads run on the core Postgres pool, not the 10-connection hosted pool, which stays reserved for launches (review, MR !4880)
- Period figures count `published_view` opens only (purpose filter on the ES query) and report `period_available: false` with null figures when ES is down, instead of zeros (review, MR !4880)
- Aggregates only in every response — user (D4)
- Recording failure never fails the launch — my call (AC4), to protect launch availability
- Upsert in a swallowed savepoint inside the launch transaction, over a post-commit write that needs a second pool checkout — my call (AR-2)
- Usage event emitted through the log-metric path only, with no OTel instrument, over accepting user/app/version label cardinality — my call (AR-3)
- One scope function beside the hosted access module for both handlers and the one-app guard, over per-handler rules — my call (AR-4)
- Usage views use new dedicated handlers and filter on the app-project attribute, over reusing `ProjectAccessContext` — my call, because the scoping rule differs
- Usage ES reads and the per-app records are read through repositories separate from the launch path, so reads do not add load to launch — my call
- Period aggregation (opens, unique users, daily series) comes from ES, with the series zero-filled in the service — my call
- A refused one-app request answers the same as a missing app, so existence is not leaked — my call
- Endpoint paths and response field names are chosen at plan time following the analytics router conventions, and are listed in the plan for the UI child — my call

## Risks

- Launch-path write adds one upsert and a log line on the hot path, inside the launch connection. It is guarded by a swallowed savepoint and logging; a dropped write (including a share-link `lock_timeout`) leaves that open uncounted in all-time, with a log line as the only trace.
- Two stores: period figures (ES, approximate, lossy) and all-time (Postgres, exact) can disagree. Accepted and stated in the API contract (AR-1, user).
- Opens by old pods during a rolling deploy are missing from the records table.
- Peak hosted pool utilisation is unknown; the plan checks that the usage reads fit within 10 connections.
- Existing summary and DAU/MAU handlers are shared code. Regression tests cover them.
- Line references in the analysis may differ from this branch.

## Plan notes

- Attribute the open's project in `usage_events.attributed_project` (budget attribution rule, no funded walk); test member, non-member, global app and no project.
- List the analytics handlers whose metric-name allowlists need the new name, and verify the ES mapping (new attributes, any `app_id` field collision) before the first emit.
- Cap and page the all-apps aggregation, and set a cardinality precision threshold.
- The `purpose` attribute is on the event now to prepare for counting Preview later (NG6 stays).

## Testing

Unit tests for recording (Open vs Preview vs refused vs failing store; savepoint failure and share-link lock timeout leave the launch succeeding), the upsert and its idempotency, the seed (re-run and overlap with live rows change nothing), the scope function shapes and the scope matrix per role for both usage views (AC8-AC10), the privacy shape (AC11), existing-analytics project attribution (AC11a, D14), and purge deletion (AC12). Add a query-plan test in the style of `test_query_plans.py` for the aggregate count.
