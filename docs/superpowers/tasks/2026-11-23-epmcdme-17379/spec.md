# Hosted Apps Favorites - Backend Spec (EPMCDME-17379)

Scope: this repository (`codemie`) only. The UI and docs repos follow in later runs. Story: `story.md` (approved; AC1-AC10, D1-D8). Backend serves AC3-AC9; AC1/AC2/AC4 star behavior and AC10 docs belong to UI and docs.

## Approach

Hosted app favorites copy the existing favorites mechanism, with one difference: the list is filtered by the target user's read access.

1. **Storage.** Add `hosted_applications: list[str]` (default `[]`) to `FavoritesData` (`rest_api/models/user_preferences.py:28`). IDs are the app UUIDs as strings. The toggle stays a client-side full-document PUT `/v1/preferences/{user_id}`. No migration. The model default fills the key on read for old rows. The column `server_default` (`:49`) and migration `a9f3c1d2e4b5` stay as they are, so model and database do not drift. The three existing keys are untouched (AC8).
2. **List endpoint.** `GET /v1/preferences/{user_id}/favorites/hosted-applications` in `user_preferences_router.py`, with `page` (0-based) and `per_page` (1-100, default 12), like the three siblings (`:73-184`). `_check_user_access` runs first (self or admin, else 403, AC7). The handler is async and thin: it validates access and calls the one service entry point in item 3. It depends on `hosted_runtime` from `rest_api/security/hosted_applications.py` (not the alias in the hosted router, so one router does not import another), so a disabled or missing hosting runtime answers 403 `FEATURE_DISABLED` (AC9). It also depends on `hosted_actor` for the caller's hosted identity. Assistant, workflow and skill endpoints do not touch these dependencies and keep working with hosting off.
3. **Service.** One async entry point beside the catalog, `HostedApplicationCatalog.list_favorites(identity, target_user_id, page, per_page)` in `service/hosted_applications/catalog.py`. It first reads the id list from the target's profile off the event loop (`UserPreferencesService.read_favorite_ids(user_id, "hosted_applications")`, the one shared reader keyed by the favorites field, run through `run_in_threadpool`; only the first `MAX_FAVORITE_IDS` (500) stored ids are used), then, unless the caller lists their own empty list (answered without touching the hosted pool), opens `repository.transaction(*identity)` on the hosted pool and runs the page and count queries in that one transaction, with no per-app queries. The router carries no ids between the two backends. The query selects `App` rows where:
   - `id` is in the favorites (strings that are not valid UUIDs are skipped);
   - `lifecycle_state == "active"`; and
   - `readable(App.__table__, <target user id>)` holds (`core/hosted_applications/access.py:258`, as in `list_scope`, `catalog.py:93-111`).

   The three predicates are built once in a new "active and readable" helper in `catalog.py` and the same filter object serves both the count and the page query, so `total` never reveals an unreadable app. `list_scope` is not changed (see Non-goals). `readable` already admits a suspended app only to its managers (`catalog.py:96`; AC5, AC6, D6). Deleted, purged, revoked and now-private apps fall out of the query, so nothing reveals them. Nothing is cleaned up (NG2).
4. **Target user's access (D5) and caller check.** The filter uses the target user, not the caller. The stand-in user is the caller's hosted `User` copied with the id replaced (`identity.user.model_copy(update={"id": target})`), never a bare `User(id=target)`. It is passed through `platform_user(...)` (`access.py:58`) and `_grants(...)`, which read roles, projects and named grants from the DB by id, so an admin sees exactly what the target sees. When the caller is the target, this is the caller's own access. When the caller differs from the target, the caller must also be an admin in the hosted sense: `platform_user(tx.session, caller).is_admin`, read from the users row inside the transaction, else 403 "Access denied". The request-level admin flag of `_check_user_access` (IdP roles or `ENV=local`, `user_preferences_router.py:36-38`) is not enough on its own, because hosted code ignores that flag (`access.py:58-64`).
5. **Response.** `{data, page, per_page, total, pages}`, the envelope of `FavoritesListResponse`; `pages` comes from `FavoritesPageEnvelope.pages_for`, which the three older lists use too. `data` holds the catalog card dicts from `_project_page` (`catalog.py:608`), so cards match the catalog and carry the "Suspended" mark and `user_abilities` (AC3, AC6). The cards are the target's view: `_project_page` takes one user, so `user_abilities` and the working-or-active version choice are the target's, as D5 requires. A new model `HostedFavoritesListResponse` shares the envelope fields with `FavoritesListResponse` through a common base, leaving the siblings' `data` types untouched, and types `data` as the catalog card model when one exists, else `list[dict[str, Any]]`. `FavoriteItem` is not extended: its flat union lacks the hosted card fields. Order is `updated_at desc, id asc` (D3).

## Acceptance (backend-verifiable)

- AC3: a user with favorited readable apps gets them as catalog-shaped cards, paged with `page` and `per_page`.
- AC5: a favorited app that is unreadable, deleted, purged or suspended-for-a-non-manager is absent from `data` and from `total`; for a mixed set `total` equals the count the readable filter yields.
- AC6: a suspended app is listed for its creator, project admin or platform admin, with the same suspended flag as the catalog.
- AC7: a non-owner, non-admin caller gets 403 "Access denied". A caller whom the request marks as admin but whose users row is not admin also gets 403 "Access denied" for another user's list.
- AC8: PUT and GET of the profile round-trip all four keys, and the existing three keys behave as before.
- AC9: with hosting disabled or not ready, the new endpoint answers 403 `FEATURE_DISABLED`, and the other three favorites lists answer normally.
- D5: an admin requesting another user's list sees only apps that user can read, with that user's `user_abilities`. A favorites card equals the catalog card for the same app and the same user.

## Non-goals

- A generic or refactored favorites mechanism across entities. The three existing methods and endpoints stay as they are.
- A Favorites tab in the Applications catalog (NG1), automatic cleanup of dead favorites (NG2), other entity types (NG3), pinning hosted apps (NG4), test-harness coverage (NG5), and concurrent-edit merging (NG6).
- UI, docs and any new feature flag.
- A change to `GET /v1/hosted-applications` or to its scopes, including rewriting `list_scope` onto the new helper.

## Decisions

- Store hosted favorites as a fourth key `hosted_applications` in the existing JSONB document over a separate table: it reuses the toggle PUT and needs no migration.
- Leave the column `server_default` and its migration unchanged over editing the model default: reads already fill the key from the model default, and the edit would drift from the migration.
- Serve the list from `/v1/preferences/{user_id}/favorites/hosted-applications` over `/v1/hosted-applications/favorites`: it matches the sibling endpoints and the existing owner-or-admin check.
- Use `page`/`per_page` offset paging over cursor paging: it matches the other favorites lists and the Favorites page.
- Return catalog card dicts in a new response model over extending `FavoriteItem`: cards stay identical to the catalog.
- Filter with `readable(...)` plus `lifecycle_state == "active"` and no scope term over reusing `list_scope`: a favorite may come from any scope the user can read.
- Put the active-and-readable predicate in one new helper used by count and page over repeating it per query: `total` cannot disagree with `data`, and a new lifecycle state is edited in one place for this list.
- Run the list through one async catalog entry point that reads ids in a threadpool over an async handler calling the sync profile service on the loop: the loop that serves hosted content never waits on the profile read.
- Require the caller to be a DB admin when viewing another user's list over trusting the request's admin flag alone: hosted access reads admin status from the users row.
- Build the stand-in from the caller's `User` with the id replaced over a bare `User(id=target)`: no card field sees empty email, username or name.
- Show cards as the target's view (abilities, version choice) over the caller's view: it follows D5 and the story's "sees exactly what the target sees".
- Give the favorites list the filters of the other favorites lists (`search`, `project`, `categories`, `created_by`, `shared`) rather than offering paging with no filters: the Favorites page sends the same query to every entity type. `shared` keeps the siblings' meaning, a yes/no on the app's project-shared flag, and is not the catalog's three-way sharing scope.
- Cap the ids read at 500 (`MAX_FAVORITE_IDS`) over reading the whole stored list: the ids go into one `IN` clause on the small hosted pool, so a broken client cannot slow other users' hosted requests. Favorites past the 500th stored id are not listed.
- Share the favorite-id reader and the page-count rule with the older lists over a hosted copy of each; moving the three older lists onto them is a follow-up.
- Hosted app favorites follow the later-write-wins behavior (D8) — user
- Unreadable or deleted favorites are hidden, not removed (D2) — user
- Suspended apps are visible only to managers (D6) — user, answers AR-1
- 403 FEATURE_DISABLED when hosting is off (D7) — user, answers AR-2

## Risks and assumptions

- `hosted_actor` rejects external accounts with 403 `ACCOUNT_NOT_SUPPORTED`. The UI must not call this endpoint for them (assumed, not verified in the UI).
- An older UI that PUTs `favorites` without the new key resets `hosted_applications` to `[]`, since the PUT replaces the whole object (`user_preferences_repository.py:50`). The landing order (backend first) and D8 accept this.
- The stand-in user is assumed sufficient for `platform_user` and `_grants` and for every card field, since both read the DB by id (`access.py:66-77`). The implementer confirms this by comparing a favorites card with the catalog card.
- Whether `readable(...)` alone excludes an inactive, deleted or external target is not verified; the implementer reads `access.py:258` and its tests, and the spec relies on `platform_user` failing the Python predicates.
- A long favorites list makes a large `IN` clause on the hosted pool, so the ids read are capped at 500 (`MAX_FAVORITE_IDS`). The cap is silent: a user with more than 500 favorites does not see the later ones.
- Each request holds one hosted-pool connection for the count and page statements. No cap is set; measure p95 and pool checkouts under catalog and content traffic before adding one.
- The two filter paths (`list_scope` and `list_favorites`) share the helper only on the new side, so a new lifecycle state must be considered in both places until `list_scope` adopts the helper in a later change.
