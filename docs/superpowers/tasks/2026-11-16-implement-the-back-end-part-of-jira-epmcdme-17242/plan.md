# Hosted app usage analytics (backend) - Implementation Plan

> **Superseded in part (2026-11-18, MR !4880 feedback).** Insights is people-centric and the app's Usage tab is app-centric; AC7, AC9, AC10, D7 and D15 changed. See `docs/superpowers/specs/2026-11-18-hosted-usage-insights-split-design.md` and `docs/superpowers/plans/2026-11-18-hosted-usage-insights-split.md`. Where this document disagrees, those win.

**Goal:** count successful Opens, keep a per-app per-user record, expose aggregate-only usage APIs. Spec: `spec.md`. Commit per task using the repository's existing convention. MR note for the caller: it touches a migration, so the description must ask for `/sanity`.

## Verified against the code (settles the spec's open assumptions)

- **Alembic head** is `d4f8a2c691be` (`mark_legacy_ide_model_selections`, chain `...854f0f549445 -> ab20f38d912e -> d4f8a2c691be`; nothing names it as a parent). Re-run `alembic heads` before writing the file; chain from whatever it prints. Models live in `rest_api/models/hosted_application.py`, which `env.py` already imports.
- **Audit write** is now `service/hosted_applications/launch.py:227-241` inside `issue()` (:171-252), not :187-201. The return dict is built inside `async with repository.transaction(...)`, so "after commit" means restructuring `issue` to leave the block first.
- **Lock timeout / share links:** the 400 ms `lock_timeout` is set only in `catalog.open_share_link` (`catalog.py:673`), a separate request from launch. A launch carries no `lock_timeout`; the savepoint swallow covers any DB error. **Anonymous opens do not exist:** `POST /hosted-applications/{id}/launch` requires `authenticate` + `hosted_identity`, so `identity.principal_id` is always set. Guard anyway: skip recording when it is empty.
- **`send_count_metric` DOES register an OTel counter** (`base_monitoring_service.py:174-182`). Use the log-only `send_log_metric(name, attributes)` (:68) so no label exists.
- **Existing analytics:** summary unique users (`summary_handler.py:244`) and DAU/MAU (`engagement_handler.py:133,206`) use `metric_filters=None`, so the new event is counted with no change, under `attributes.project`. Handlers with a metric-name allowlist are the **users filter and projects list**, which read `ACTIVITY_METRICS` (`user_handler.py:833,1087`; `project_handler.py:573,829`). Add the new name to `ACTIVITY_METRICS` only (not `SPENDING_METRICS`/`PLATFORM_METRICS`: no cost; `SUMMARY_METRICS` has no readers).
- **ES mapping:** no index template or mapping lives in this repo (`es_index_rotation_service.py` has none; logs are shipped dynamically). No emitter uses `app_id`/`purpose`/`version`, but names are prefixed anyway: `hosted_app_id`, `hosted_app_project`, `hosted_app_version_id`, `hosted_app_purpose`. Strings get the dynamic `.keyword` sub-field, as the other handlers rely on. A strict template in a deployed cluster cannot be seen from here; flag it in the MR for the ES owner before first emit.
- **Purge** is in `service/hosted_applications/maintenance.py:264-289` (version/credential/cover rows deleted, app becomes `purged`), not `retention.py`. `retention._delete_purged_applications` (:351) later deletes the tombstone row, so the new table's FK uses `ON DELETE CASCADE`.
- **Roles for scope:** `access.platform_user(session, user)` gives DB roles (`is_admin`, `admin_project_names`); `is_auditor` comes from the request `User`. `User.effective_default_project()` (`rest_api/security/user.py:214`) is the viewer's default project.

## Contract for the UI child

- `GET /v1/analytics/hosted-applications/usage?time_period&start_date&end_date&users&projects&sort=opens|unique_users&page&per_page` returns a `TabularResponse` (`data.columns`, `data.rows`, `metadata.filters_applied`, `pagination`) with columns `app_id, name, project, owner, opens, unique_users, manageable`; see `docs/superpowers/plans/2026-11-18-hosted-usage-insights-split.md` (supersedes the earlier `items` shape).
- `GET /v1/analytics/hosted-applications/{app_id}/usage?view=daily_30d|weekly_6m` returns `{app_id, view, interval, period_start, period_end, retention_limited, first_data_date, period_available, opens, unique_users, buckets:[{start, opens, unique_users}], all_time_unique_users, last_opened_at}` (see the 2026-11-18 split plan, tasks 6-8; supersedes the `daily` shape). An out-of-scope or missing app answers the hosted `not_found()` error.
- Card and details responses gain `unique_users_count` (int for published apps, `null` otherwise).

## Tasks

### Task 1: Table, model and idempotent seed migration
Files: `rest_api/models/hosted_application.py` (append), new `src/external/alembic/versions/<rev>_add_hosted_application_user_interactions.py`.
- Model `HostedApplicationUserInteractions`, table `hosted_application_user_interactions`: `app_id` (FK `hosted_applications.id` ON DELETE CASCADE), `user_id` Text with `char_length BETWEEN 1 AND 255`, `last_opened_at` timestamptz not null, PK `(app_id, user_id)`. Nothing else (no `open_count`, no `first_opened_at`).
- Model `HostedApplicationUsageSeed`, table `hosted_application_usage_seed`: single row (`id` smallint PK `CHECK id = 1`, `cutoff_at` timestamptz not null). This holds the one release date (seed cut-off, catch-up window start and `first_data_date`); there is no `reconciled_at`.
- Migration creates both tables, inserts the marker with `cutoff_at = now()` (`ON CONFLICT DO NOTHING`), then `INSERT ... SELECT app_id, actor_id, max(created_at) FROM hosted_application_operations WHERE action='app.launch' AND audit_details->>'purpose'='published_view' AND created_at < cutoff AND app_id IN (SELECT id FROM hosted_applications WHERE lifecycle_state='active') AND app_id IS NOT NULL AND actor_id IS NOT NULL GROUP BY 1,2 ON CONFLICT (app_id, user_id) DO UPDATE SET last_opened_at = GREATEST(old, excluded)`. Downgrade drops both tables.
- Test-first: yes — extend `tests/codemie/service/hosted_applications/test_schema_parity.py` (models vs migration) and add `test_usage_seed.py`: seed `app.launch` rows (published_view before the cut-off, owner_preview, a row after the cut-off), run the seed SQL twice, assert one row per (app, user) with the audit maximum, previews and later rows excluded, a live row with a greater `last_opened_at` is never moved back.

### Task 2: Interaction repository
Files: new `repository/hosted_applications/usage_repository.py`, functions over an `AsyncSession` (style of `repository.py`; follows `assistant_user_interaction_repository.record_usage` / `get_unique_users_count`).
- `record_open(session, app_id, user_id, now)`: `INSERT ... ON CONFLICT (app_id, user_id) DO UPDATE SET last_opened_at = GREATEST(existing, excluded)`.
- `unique_user_counts(session, app_ids) -> dict[UUID, int]`: one `GROUP BY app_id` query (batched, never per app). `all_time(session, app_ids) -> {app_id: (count, last_opened_at)}` for the usage views. `first_data_date(session)` reads the seed marker.
- Test-first: yes — `test_usage_repository.py`: first call creates, a later time raises `last_opened_at`, an earlier time leaves it, counts are per app and batched in one statement; add a plan case to `test_query_plans.py` that the count by `app_id` uses the primary key index.

### Task 3: Metric name, attributes, log-only event, allowlist

> Updated 2026-11-18: the event's `project` is the attributed project (app's project for a member of a non-global app, otherwise the viewer's default project), not always the viewer's default; `emit_open(user, app, version_id, purpose)` reads `app.is_global`.
Files: `service/analytics/metric_names.py` (add `HOSTED_APPLICATION_OPEN_TOTAL = "hosted_application_open_total"`, append to `ACTIVITY_METRICS`), `service/monitoring/metrics_constants.py` (the four `hosted_app_*` attribute names), new `service/hosted_applications/usage_events.py` with `emit_open(user, viewer_project, app, version_id, purpose)` calling `send_log_metric` only (never `send_count_metric`, no OTel instrument). Attributes: `user_id`, `user_name`, `user_email`, `project` = `viewer_project` (key omitted when None, never the app's project), `hosted_app_project`, `hosted_app_id`, `hosted_app_version_id`, `hosted_app_purpose`, `count: 1`. Wrap in try/except that logs and never raises.
- Test-first: yes — `tests/codemie/service/hosted_applications/test_usage_events.py`: assert the log line carries the attributes, `project` is the viewer default and absent when there is none, the app project is only in `hosted_app_project`, and the OTel counter registry is untouched. Extend `tests/codemie/service/analytics/test_metric_names.py` for the new name. Add a regression test (D14/AC11a) using existing handler tests' fakes: a viewer event with project P2 and `hosted_app_project` P1 is not in the project admin of P1's summary unique users, DAU/MAU or users/projects lists, but is in P2's.

### Task 4: Record Opens in launch
Files: `service/hosted_applications/launch.py:171-252` (`issue`), `rest_api/routers/hosted_applications.py:395-407`.
- `issue` takes no `viewer_project`; `usage_events.emit_open` reads `user.effective_default_project()` itself, inside its try.
- After the `app.launch` `Operation` is added, when `purpose == "published_view"` and `identity.principal_id`: run `usage_repository.record_open` in `tx.session.begin_nested()`; catch `Exception`, log a dropped write (app id only), continue. Preview and every refusal path (raised before this point) record nothing.
- Restructure so the dict is built in the block and `usage_events.emit_open` is called after the block exits (after commit), only for `published_view`.
- Test-first: yes — extend `test_launch.py`: Open creates the row and emits once; Preview and refused launches (no access, no active version, expired) neither; a `record_open` that raises (also a lock-timeout `DBAPIError`) still returns the ticket, writes the audit row and logs; the event does not fire when the launch rolls back; no default project emits no `project`.

### Task 5: Purge deletes the records
Files: `service/hosted_applications/maintenance.py` near :266-268: `delete(UserInteractions).where(app_id == app.id)` beside the credential and cover deletes. Version retirement (`retention.py:241`, `maintenance.py` version paths) is untouched.
- Test-first: yes — extend `test_purge.py`: after the purge step the app's rows are gone and another app's remain; retiring a version leaves them.

### Task 6: `unique_users_count` on cards and details
Files: `service/hosted_applications/projections.py:33` (`app_projection` gains `unique_users_count=None`, key always present), `service/hosted_applications/catalog.py` (`_project_page` :552 sets `tx.unique_users` from one `unique_user_counts` call over the page's published apps; `_project` :362 reads it, else queries just that app).
- Value is an int for `is_global` apps, `None` otherwise, for any viewer who can see the app (same rule as the assistant count). No stored counter, no Redis.
- Test-first: yes — `test_projections.py` and `test_catalog.py`: published app shows the distinct-user count, unpublished shows `None`, a page of N apps issues one count query, get_app returns it.

### Task 7: One scope function

> Updated 2026-11-18: `usage_scope`/`scope_condition` now guard only the one-app view (the Usage tab); the Insights list is scoped by the analytics role through `SecureQueryBuilder`.
Files: new `core/hosted_applications/usage_scope.py` beside `access.py`. `usage_scope(user) -> UsageScope` with kind `all` (platform admin or maintainer, `is_auditor`) or `managed` (everyone else); `scope_condition(scope, apps, user_id_expr)` returns the SQL term (`all`: true; `managed`: `access.manageable`), always with `lifecycle_state = 'active'`. External or inactive users get `managed` (matches nothing via `manageable`). AC10 clause added in review: a project admin of A who created an app in B sees it (creator); the old project-list tier hid it.
- Test-first: yes — `tests/codemie/core/hosted_applications/test_usage_scope.py`: role matrix (admin, auditor, project admin of A, project admin of A who created an app in B, owner, plain member, external) returns the right shape and the SQL selects exactly the expected apps from seeded rows; a viewer who can launch an app but does not own it is out of scope.

### Task 8: Usage handlers (ES periods plus Postgres all-time)

> Updated 2026-11-18: the list is ranked in Elasticsearch through the secure query and paged from the ranking; no cap or `truncated`, no all-time columns, no zero-open apps. The one-app part is unchanged.
Files: new `service/analytics/handlers/hosted_usage_handler.py` (ES via `MetricsElasticRepository.execute_aggregation_query`), new `service/hosted_applications/usage_service.py` (orchestration).
- Filters: for the one-app view `metric_name.keyword` = the new name, `attributes.hosted_app_purpose.keyword` = `published_view`, `@timestamp` range for the period and `attributes.hosted_app_id.keyword` = the app id, with no role-based filter (the Usage tab). ES failure (503, fail-closed) gives `period_available: false` and null period figures on that view. Mapping verified on a live index: dynamic `text` + `.keyword` for all `hosted_app_*` fields and `user_id`.
- Insights list (superseded by the 2026-11-18 split plan): Elasticsearch ranks through the secure query (`terms` on `hosted_app_id.keyword`, `cardinality` of `user_id.keyword`, `precision_threshold: 3000`, a cardinality of the app ids for the total); one PostgreSQL read per page adds names and `manageable`; no all-time columns, no zero-open apps, no `usage_scope`.
- One-app (superseded by tasks 6-8 of the 2026-11-18 split plan): guard with `scope_condition` and answer `not_found()` otherwise; one ES `date_histogram` (day or week, UTC) with a per-bucket `cardinality`, plus total and cardinality; buckets zero-filled to the view window, `null` before the release; `first_data_date` from the seed marker.
- Pool: usage reads take a `sessions` callable bound to the core pool (`get_async_session`), not the hosted pool; each Postgres read is one short block released before any ES call, at most two checkouts per request.
- Responses contain no user name, email or id (only aggregates and the owner's display name).
- Test-first: yes — `tests/codemie/service/analytics/test_hosted_usage_handler.py` and `tests/codemie/service/hosted_applications/test_usage_service.py` with a fake ES repo: query bodies per shape, zero fill, sort, cap and `truncated`, scope matrix per role for both views (AC8-AC10), refused equals missing, period figures independent of all-time (AC11), privacy walk over the response asserting no user fields.

### Task 9: Routes and OpenAPI baseline

> Updated 2026-11-18: the list route returns `TabularResponse` and takes `users` and `projects`; the one-app route is unchanged.
Files: new `rest_api/routers/analytics/hosted_applications.py` (included in `routers/analytics/__init__.py:39-49`), response models in `rest_api/models/analytics.py` style. Dependencies: `authenticate`, a local hosted-runtime dependency (403 `FEATURE_DISABLED` when hosting is off, as `hosted_applications.py:73`), `time_period`, `start_date`, `end_date` query params (common time filters), `handle_analytics_errors`. Open to every authenticated user; scope does the narrowing.
- Patch `tests/codemie/rest_api/router_guards/baselines/openapi.json` by hand for the two paths and the `unique_users_count` field if hosted routes are listed there.
- Test-first: yes — `tests/codemie/rest_api/routers/test_hosted_usage_routes.py`: 200 shapes, invalid time window is 400, feature-off 403, out-of-scope one-app returns the same body as a missing app.

### Task 10: Architecture doc
Files: `docs/hosted-applications/architecture.md` (launch/audit section around :192 and :491-493, and the counters note near :786-797): document the interaction table, the log-only event, the two stores and the release date.
- Test-first: no — documentation only.

## Self-review
- Coverage: AC1-AC4 T3/T4; AC5 T6; AC6/AC6a T1/T2; AC7-AC10 T7-T9; AC11 T8; AC11a/D14 T3; AC12 T5. Plan notes: default project T4, allowlists and mapping (verified section, T3), cap/page and `precision_threshold` T8, `purpose` attribute T3.
- negative-constraints: Preview/refused record nothing (T4); no OTel labels, `HostedRequestMonitoring` untouched (T3); no `open_count`/`first_opened_at` (T1); no stored app counter or Redis (T6); no user list in any response (T8, tested); no ES backfill and no Postgres rollup (none planned; seed reads audit rows only, T1); no `ProjectAccessContext` (T8); audit/metrics retention unchanged (none touched); version deletion leaves records (T5, tested); no UI, export, Marketplace Management, or separate Usage tab (none planned).
