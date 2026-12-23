# Cohort Storage and Admin API Implementation Plan (EPMCDME-19240)

**Goal:** Platform-admin cohort API per `spec.md`. Commit per task using the repository's existing convention. Each task leaves the tree green and is committable alone.

**Decisions the spec left to the plan**
- Background mechanism: FastAPI `BackgroundTasks` with a plain `def` function. Starlette runs it in the threadpool, off the event loop. `assistant_handlers.py:35,1144` already uses `BackgroundTasks`. No new queue. The task opens its own `sqlmodel.Session(PostgresClient.get_engine())`, the pattern in `main.py:1080`.
- Restart behavior: a restart or replica loss kills the task and leaves a Creating row. It reads as Failed ("interrupted") once older than `COHORT_CREATION_TIMEOUT_MINUTES` (default 15). The read path also deletes that cohort's partial members. Delete works on it.
- Admin dependency: router-level `dependencies=[Depends(authenticate), Depends(admin_access_only)]` (`rest_api/security/authentication.py:177`; same shape as `marketplace_management.py:211`). It admits admin or maintainer.
- Stored model name: the catalog entry's `deployment_name`, matching what whitelists store. The value is resolved from the request name through the catalog lookup at `model_availability_service.py:113`. Unknown names are rejected.
- Router file: `rest_api/routers/cohorts.py`, prefix `/v1/admin/cohorts` plus `/v1/admin/enrichment-users`. Register it next to `main.py:1780`.
- Migrations go in `src/external/alembic/versions/`. Check the current head first.

## Acceptance coverage
AC1 T1/T4, AC2/3/15/16 T5, AC4/13 T3/T6, AC5/14 T3/T6, AC6/12/17/18 T7, AC7 T8, AC8 T4 onward (a refusal test per route, added with each route), AC9 T1/T3, AC10 T5, AC11 T5/T8.

## Negative-constraints pass
- Do not change the enrichment sync or table: T1 only adds reads. T2 adds new tables only. Honored.
- Do not store a predefined key inside the cohort or enrichment tables: T2 keeps it in the assignment table. Honored.
- Do not decide how cohort lists combine with project and user lists: no task touches `model_availability_service`. Honored.
- Do not notify the admin and do not enforce models: no such task. Honored.
- No user list in the creation body (AC10): T5 takes filters and exceptions. Honored.
- Admin check must not be per route: T4 sets it on the router, and T4 adds a test that fails if any route lacks it. Honored.

## Task 1: Enrichment queries
**Files:**
- Modify: `src/codemie/repository/user_enrichment_repository.py`
- Test: `tests/codemie/repository/test_user_enrichment_repository.py`

Test-first: yes — a paged search with country=[A,B] and skill=[X] returns only rows matching (A or B) and X with the correct total. A search term containing `%` or `_` matches literally.

Add `search_users(text, filters, page, per_page)`, `distinct_values(attribute, text, limit)`, `count_by_filters`, `emails_by_filters`, and `emails_by_attribute_value`. Use SQL filtering and paging with bound parameters, and escape LIKE wildcards with `escape=`. A single `COHORT_ATTRIBUTES` allow-list (country, job_title, primary_skill, job_title_group) lives in this module. Reject any other attribute with a `ValueError`. With an empty table, every query returns empty or zero.

## Task 2: Cohort tables, models, repository
**Files:**
- Create: `src/external/alembic/versions/<rev>_create_cohorts.py`
- Create: `src/codemie/rest_api/models/cohort.py`
- Create: `src/codemie/repository/cohort_repository.py`
- Test: `tests/codemie/repository/test_cohort_repository.py`

Test-first: yes — inserting a second cohort whose name differs only by case fails on the unique lower-name index. Deleting a cohort cascades to its members. A models assignment round-trips for both a custom id and an (attribute, value) key.

Tables: `cohort` (id, name, name_lower unique, status Creating/Failed/Ready, failure_reason, member_count, created_at, updated_at). `cohort_member` (cohort_id FK cascade, email, index on email). `cohort_model_assignment` (kind, key_a, key_b nullable, models, unique on kind+key). The key for a custom cohort is its id. For a predefined cohort the key is attribute plus value. Repository methods: create, get, list, `mark_ready` (only `WHERE status = 'Creating'`), `mark_failed`, `add_members_batch`, `delete_members`, `delete`, and assignment get/upsert/delete/list. Module-level singleton.

## Task 3: Cohort key, resolver, predefined and listing service
**Files:**
- Create: `src/codemie/service/cohort/cohort_service.py`
- Create: `src/codemie/service/cohort/cohort_key.py`
- Test: `tests/codemie/service/cohort/test_cohort_service.py`

Test-first: yes — a predefined id built from (country, "PL") decodes back to the same key. The one resolver returns kind and key for custom and predefined ids and raises not-found for an unknown or malformed id. A predefined cohort is not produced for an empty value or when there is no enrichment.

`cohort_key.py` has deterministic encode/decode (URL-safe base64 of attribute and value) and the single `resolve(cohort_id)` used by members, models and delete. The service builds the merged list. Plan: one GROUP BY per attribute with the distinct counts of the other filter attributes, combined in memory, sorted by (name, id), paged. Custom attribute values show a common value or "Mixed". Orphaned assignments are listed in a separate field. Also in this task: the lazy "Creating older than timeout reads Failed" rule, as one helper.

## Task 4: Router, authorization, user list and distinct values
**Files:**
- Create: `src/codemie/rest_api/routers/cohorts.py`
- Modify: `src/codemie/rest_api/main.py:1780`
- Test: `tests/codemie/rest_api/routers/test_cohorts_router.py`

Test-first: yes — a non-admin gets 403 on `GET /v1/admin/enrichment-users`. An admin gets items, a total, and page sizes limited to 25/50/100. A test iterates `router.routes` and fails if any route is missing the admin dependency (this guards the routes in later tasks too).

Router-level dependencies as decided above. Endpoints: `GET /v1/admin/enrichment-users` (search, multi-value filters, page, per_page) and `GET /v1/admin/enrichment-values?attribute=&q=`. Follow the `test_cost_centers_router_http_auth.py` style for the HTTP auth tests.

## Task 5: Cohort creation in the background
**Files:**
- Modify: `src/codemie/service/cohort/cohort_service.py`
- Modify: `src/codemie/rest_api/routers/cohorts.py`
- Modify: `src/codemie/configs/config.py` (max selection 10,000, timeout 15 min)
- Test: `tests/codemie/service/cohort/test_cohort_creation.py`

Test-first: yes — a duplicate name differing only by case (custom, or a current predefined value) is rejected and nothing is stored. A selection that resolves to zero users, includes unknown ids, or exceeds the maximum is rejected. A valid request returns Creating at once. After the task runs, the status is Ready with the member count. A forced error mid-batch leaves zero members and status Failed with a reason.

`POST /v1/admin/cohorts` takes name, filters, exceptions and chosen ids. It validates and counts, stores Creating, and schedules the task with `BackgroundTasks`. The sync task resolves filters minus exceptions plus chosen ids, writes members in batches, then calls `mark_ready`. A delete during creation is respected because `mark_ready` is conditional on the status. The response never carries a user list. Add `GET /v1/admin/cohorts/{id}` for polling (applies the timeout rule from T3).

## Task 6: Cohort list and members endpoints
**Files:**
- Modify: `src/codemie/rest_api/routers/cohorts.py`
- Modify: `src/codemie/service/cohort/cohort_service.py`
- Test: `tests/codemie/rest_api/routers/test_cohorts_list_members.py`

Test-first: yes — the list filters by type, country, job title, skill and group (multi-value) and returns pages in a stable (name, id) order. Members of a predefined cohort are live. Custom members come from the snapshot joined to enrichment and are searchable and paged. Members of a Failed cohort are empty. A 6,000-row fixture list query is timed and its p95 over 20 runs is logged. The assertion is a generous bound only. The result is recorded in the MR description. A cache is added only if the measurement requires it.

`GET /v1/admin/cohorts` and `GET /v1/admin/cohorts/{id}/members`, both through the T3 resolver.

## Task 7: Allowed models, user lookup, orphans
**Files:**
- Modify: `src/codemie/service/cohort/cohort_service.py`
- Modify: `src/codemie/rest_api/routers/cohorts.py`
- Test: `tests/codemie/service/cohort/test_cohort_models.py`

Test-first: yes — saving an empty list is rejected, as is a name not in the catalog. Saving for a Creating or Failed cohort is rejected. A saved list is stored as the deployment name. Clear removes the assignment. A predefined assignment whose value no longer exists in enrichment appears in the orphaned field. `GET /v1/admin/cohorts/by-user?email=` returns each cohort containing that email with its list (custom through members, predefined through live attribute values).

`PUT` and `DELETE /v1/admin/cohorts/{id}/models`. Both kinds use the one assignment store from T2.

## Task 8: Delete cohort
**Files:**
- Modify: `src/codemie/service/cohort/cohort_service.py`
- Modify: `src/codemie/rest_api/routers/cohorts.py`
- Test: `tests/codemie/rest_api/routers/test_cohorts_delete.py`

Test-first: yes — deleting a custom cohort in Creating, Failed or Ready removes the row, members and assignment. A creation task that finishes after the delete does not resurrect it. Deleting a predefined cohort returns a 4xx. A non-admin is refused.

`DELETE /v1/admin/cohorts/{id}`, through the T3 resolver. Edit endpoints for predefined cohorts do not exist, and the models route covers assignments only.
