# Hosted Apps Favorites (backend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a user favorite hosted apps and list them, filtered by the target user's read access.

**Architecture:** Add a fourth key `hosted_applications` to the existing JSONB `FavoritesData` (toggle stays a client-side PUT). A new async `HostedApplicationCatalog.list_favorites` reads ids off the loop, then runs count and page in one hosted transaction using one shared "active and readable" filter. A thin router endpoint under `/v1/preferences/{user_id}/favorites/hosted-applications` checks access and calls it.

**Tech Stack:** FastAPI, SQLModel, async hosted pool, pytest.

**Spec:** `docs/superpowers/tasks/2026-11-23-epmcdme-17379/spec.md`

Commit per task using the repository's existing convention.

## Global Constraints

- Backend repo only. No migration; column `server_default` (`models/user_preferences.py:49`) and migration `a9f3c1d2e4b5` stay untouched.
- Do not change `list_scope`, `GET /v1/hosted-applications`, `FavoriteItem`, or the three sibling favorites methods/endpoints.
- No filters (paging only), no cleanup of dead favorites, no new feature flag, no UI/docs.
- `page` is 0-based, `per_page` 1-100 default 12. Order `updated_at desc, id asc` (D3). Envelope `{data, page, per_page, total, pages}`.

## Review Focus

- Non-UUID strings in the stored id list: skipped, no 500 (Task 2).
- Empty favorites list: `data=[]`, `total=0`, `pages=0`, no hosted query error (Task 2).
- Page beyond last: empty `data`, correct `total` (Task 2).
- Stale/deleted ids and now-private apps: absent from `data` and `total` (Task 2).
- IdP/`ENV=local` admin who is not a DB admin requesting another user's list: 403 (Tasks 2, 3).

---

### Task 1: Storage key and response model

**Files:**
- Modify: `src/codemie/rest_api/models/user_preferences.py:28-86`
- Test: `tests/codemie/rest_api/models/test_user_preferences_models.py` (create if absent; otherwise the existing model test module)

**Interfaces:**
- Produces: `FavoritesData.hosted_applications: list[str] = []`; `HostedFavoritesListResponse` with `data: list[dict[str, Any]]`, `page`, `per_page`, `total`, `pages`, sharing a common envelope base with `FavoritesListResponse` (siblings' `data` types unchanged).

- [ ] **Step 1: Failing tests** `test_favorites_data_defaults_hosted_applications_empty` (old payload with three keys parses to `hosted_applications == []`) and `test_favorites_data_round_trips_four_keys` (all four keys survive `model_dump`/validate; the existing three unchanged, AC8). Also assert `HostedFavoritesListResponse` and `FavoritesListResponse` share the envelope base.
- [ ] **Step 2: Run** `pytest tests/codemie/rest_api/models -k favorites -v`; expect FAIL.
- [ ] **Step 3: Implement** the field and extract the envelope fields into a shared base model; `FavoritesListResponse` keeps its `data: list[FavoriteItem]`.
- [ ] **Step 4: Run** the same command plus `tests/codemie/rest_api/routers/test_user_preferences_router.py` and `tests/codemie/service/test_user_preferences_service.py`; expect PASS.

Test-first: yes — `FavoritesData(**three_key_payload).hosted_applications` raises AttributeError before the field exists.

### Task 2: `HostedApplicationCatalog.list_favorites`

**Files:**
- Modify: `src/codemie/service/hosted_applications/catalog.py` (beside `list_apps` `:466-539`; reuse `_project_page` `:608`, `_platform_user`, `_grants`; predicate model on `list_scope` `:93-111`)
- Test: `tests/codemie/service/hosted_applications/test_catalog.py` (follow its existing session/fixture style)

**Interfaces:**
- Consumes: `UserPreferencesService._get_favorite_ids(profile, key)` (`user_preferences_service.py:272`), `platform_user` (`access.py:58`), `readable` (`access.py:258`).
- Produces:
  - `def _active_readable_filter(table, favorite_ids: list[UUID], user: User)` returning one SQL condition (id in ids, `lifecycle_state == "active"`, `readable(table, user)`); used for both count and page.
  - `async def list_favorites(self, identity, target_user_id: str, page: int, per_page: int) -> dict` returning `{data, page, per_page, total, pages}`.

- [ ] **Step 1: Failing tests** in `test_catalog.py` (seed readable, private-unreadable, deleted, purged, suspended apps):
  - `test_list_favorites_returns_catalog_cards_paged` (AC3; a favorites card equals the catalog card for the same app and user, D5; order `updated_at desc, id asc`, D3 with equal `updated_at` ties broken by id).
  - `test_list_favorites_excludes_unreadable_deleted_purged_from_data_and_total` (AC5; `total` equals the readable count and `len(data)` on a single page).
  - `test_list_favorites_suspended_visible_only_to_managers` (AC6; creator, project admin, platform admin see it with the catalog's suspended flag; others do not).
  - `test_list_favorites_skips_non_uuid_ids_and_handles_empty_list` and `test_list_favorites_page_past_end_is_empty_with_total`.
  - `test_list_favorites_admin_sees_target_view` (caller DB admin != target: only target-readable apps, target's `user_abilities`).
  - `test_list_favorites_non_db_admin_other_user_forbidden` (caller differs from target and `platform_user(tx.session, caller).is_admin` is False even if the request user has `is_admin=True`: 403 "Access denied", AC7).
- [ ] **Step 2: Run** `pytest tests/codemie/service/hosted_applications/test_catalog.py -k list_favorites -v`; expect FAIL.
- [ ] **Step 3: Implement** the helper and `list_favorites`. Read ids via `run_in_threadpool` on the profile service before opening `repository.transaction(*identity)`; inside the one transaction: if target != caller, require DB admin via `platform_user`, else raise the catalog's access-denied error (403 "Access denied"); build the stand-in `identity.user.model_copy(update={"id": target})`, pass it through `platform_user` and `_grants`; run count and page with the same filter object (offset `page*per_page`, order above); project with `_project_page` using the stand-in. No per-app queries. Confirm by the card-equality test that the stand-in suffices (spec risk); read `access.py:258` and its tests for the inactive/external target question.
- [ ] **Step 4: Run** the `-k list_favorites` selection and the whole `test_catalog.py`; expect PASS (`list_scope` behavior unchanged).

Test-first: yes — `list_favorites` does not exist, so every new test fails with AttributeError.

### Task 3: Router endpoint

**Files:**
- Modify: `src/codemie/rest_api/routers/user_preferences_router.py` (beside `:73-184`; `_check_user_access` `:36`)
- Test: `tests/codemie/rest_api/routers/test_user_preferences_router.py`

**Interfaces:**
- Consumes: `HostedApplicationCatalog.list_favorites` (Task 2), `HostedFavoritesListResponse` (Task 1), dependencies `runtime` (`routers/hosted_applications.py:74-78`) and `hosted_actor` (`rest_api/security/hosted_applications.py:83`).
- Produces: `async def get_favorite_hosted_applications(user_id, page: int = Query(0, ge=0), per_page: int = Query(12, ge=1, le=100), ...)` at `GET /v1/preferences/{user_id}/favorites/hosted-applications`.

- [ ] **Step 1: Failing tests**:
  - `test_hosted_favorites_non_owner_non_admin_403_access_denied` (AC7).
  - `test_hosted_favorites_idp_admin_not_db_admin_403_access_denied` (request user admin, catalog raises access denied; assert the router maps it to 403 "Access denied").
  - `test_hosted_favorites_hosting_disabled_403_feature_disabled` (AC9) plus `test_sibling_favorites_lists_work_with_hosting_disabled` (assistants/skills/workflows endpoints answer normally).
  - `test_hosted_favorites_returns_envelope` (catalog mocked; response `{data,page,per_page,total,pages}`, `per_page=101` gives 422).
  - `test_profile_put_get_round_trips_four_keys` (AC8, through the existing endpoints).
- [ ] **Step 2: Run** `pytest tests/codemie/rest_api/routers/test_user_preferences_router.py -k hosted -v`; expect FAIL (404 route).
- [ ] **Step 3: Implement** the thin handler: `_check_user_access` first, then `list_favorites(identity, user_id, page, per_page)` via the `hosted_actor` identity; response model `HostedFavoritesListResponse`. If the repo keeps an OpenAPI baseline (`router_guards`), patch `openapi.json` by hand for the new route.
- [ ] **Step 4: Run** the whole router test module and `tests/codemie/service/hosted_applications/test_catalog.py`; expect PASS.

Test-first: yes — the route returns 404 until the handler exists.

---

## Self-review notes

- Coverage: AC3, AC5 (Task 2), AC6 (Task 2), AC7 (Tasks 2, 3), AC8 (Tasks 1, 3), AC9 (Task 3), D5 and D3 (Task 2). Arch-review plan_notes: one shared filter object for count and page (Task 2); no cap, no per-app queries, one transaction (Task 2).
- negative-constraints: honored. No migration, `list_scope` and `FavoriteItem` untouched, no filters, no cleanup, no UI/docs, and no generic refactor appear in no task.
