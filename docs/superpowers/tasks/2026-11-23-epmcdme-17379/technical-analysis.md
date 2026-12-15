# Technical Research

**Task**: hosted apps favorites favourite user preferences assistants workflows skills
**Generated**: 2026-11-17
**Research path**: filesystem

Workspace root: `/Users/yanaasadchaya/Projects/epam/airun`. Repositories researched (worktree, HEAD):
`codemie` (`codemie/.claude/worktrees/hosted-apps-favorites-95c543`, da03a49826), `codemie-ui`
(`codemie-ui/.claude/worktrees/hosted-apps-favorites-922a60`, df405a5dc), `codemie-test-harness`
(`codemie-test-harness/.claude/worktrees/hosted-apps-favorites-12d4ea`, 910c4b7), `docs`
(`docs/.claude/worktrees/hosted-apps-favorites-9849ae`, a20c555). CodeGraph: no `.codegraph/` in `codemie` or `codemie-ui` (CODEGRAPH_UNAVAILABLE).

---

## 1. Original Context

"нужно добавить faivorits функционал для хостед аппов, при этом заложи в стори потенциальный рефактор, чтобы переиспользовать существующий подход других сущностей, в идеале копипасты должно быть не много" (Add favorites functionality for hosted apps; include in the story a potential refactor so the existing favorites approach of other entities (assistants, workflows, skills, etc.) is reused, ideally with little copy-paste.)

---

## 2. Codebase Findings

### Repository impact

- `codemie` — **affected**: owns favorites storage/API (`user_preferences`) and the hosted apps catalog.
- `codemie-ui` — **affected**: owns favorites store, star button, Favorites page, and hosted apps pages; no hosted favorites today.
- `docs` — **affected** (documentation only): `docs/user-guide/assistants/favorites.md`, `faq/how-do-i-favorite-an-assistant-skill-or-workflow.md`, `docs/admin/configuration/codemie/customer-feature-configuration.md:69-71` describe favorites for assistants/skills/workflows only.
- `codemie-test-harness` — **not_affected** by existing code: no favorites/preferences API tests and no hosted-apps tests (grep for `favorite|preferences|hosted_app|hosted-applications` in `*.py`); only a nav page object mentions the favorites nav (`codemie_test_harness/tests/ui/pageobject/navigation/navigation_menu_page.py:48`).

### Existing Implementations

**Purpose A — a user marks an item as favorite and the mark persists (store/toggle).**
- `codemie:src/codemie/rest_api/models/user_preferences.py:28-51` — `FavoritesData` (pydantic: `assistants`, `workflows`, `skills: list[str]`) stored in JSONB column `user_preferences.favorites` (one row per `user_id`, PK), alongside `pinned_assistants`. Server default `'{"assistants":[],"workflows":[],"skills":[]}'` (migration `src/external/alembic/versions/a9f3c1d2e4b5_create_user_preferences_table.py:26-38`).
- `codemie:src/codemie/repository/user_preferences_repository.py:30-55` — `upsert` replaces the whole `favorites` object when supplied (no per-item add/remove).
- `codemie:src/codemie/rest_api/routers/user_preferences_router.py:41-70` — `GET/PUT /v1/preferences/{user_id}`; `_check_user_access` (self or admin, :36). Toggle is client-side: UI reads the arrays, mutates, PUTs the full object.
- `codemie-ui:src/store/preferences.ts:35-63` — `preferencesStore` (valtio); on 404 PUTs `EMPTY_PREFERENCES` with hard-coded three keys (:21-25).
- `codemie-ui:src/store/favorites.ts:251-279` — `addFavorite/removeFavorite(resourceType, id)`; key derived as `` `${resourceType}s` `` (:254, :268) — generic over keys of `UserPreferences['favorites']`; name lookup map per type (:262-266) for the toast.
- `codemie-ui:src/types/entity/favorites.ts:16-58` — `ResourceType` = assistant|workflow|skill; `UserPreferences.favorites` typed with the three keys.
- `codemie-ui:src/components/FavoriteButton/FavoriteButton.tsx:31-57` — generic star toggle (`isFavorited`, `onToggle`), plus `RemoveFavoriteConfirmPopup.tsx`. Used in `AssistantCard.tsx:358`, `AssistantDetailsActions.tsx:184`, `WorkflowCard.tsx:194`, `SkillCard.tsx:207`.
- `codemie-ui:src/hooks/useAssistantPreferenceFlags.ts:30-33`, `src/hooks/useSkillWorkflowPreferenceFlags.ts:24-32` — one `useIs<Entity>Favorited(id)` hook per entity, each `preferences.favorites.<key>.includes(id)`.

**Purpose B — a user lists their favorites (per entity tab and on the Favorites page).**
- `codemie:src/codemie/service/user_preferences_service.py:79-255` — three near-identical methods `get_favorite_assistants/skills/workflows`: load profile → `_get_favorite_ids(profile, key)` (:272) → `select(Model).where(Model.id.in_(ids))` → optional `search_ranking`, `project`, `categories`, `created_by`, `shared`/`visibility` filters → count + offset/limit pagination → map to `FavoriteItem` (entity-specific: reactions, pinned, assistants_count). Rules: stale/deleted IDs silently skipped (IN query); **no access filter** on rows; order `update_date desc, id asc`; sync `get_session()`.
- `codemie:src/codemie/rest_api/routers/user_preferences_router.py:73-184` — three near-identical endpoints `GET /v1/preferences/{user_id}/favorites/{assistants|skills|workflows}`, `page`/`per_page` (≤100), returning `FavoritesListResponse` (`models/user_preferences.py:54-86`, one flat `FavoriteItem` union of all entity fields).
- `codemie-ui:src/store/favorites.ts:54-247` — per-entity arrays, paginations and `fetchFavorite{Assistants,Skills,Workflows}` (three copies of the same fetch/paginate code; skills additionally re-merges reactions); `fetchFavorites` fans out to all three (:144-163).
- `codemie-ui:src/pages/favorites/FavoritesPage.tsx:93-114,171-247` — `if filter === ...` chains per entity for fetch, filters and card rendering; routes `favorites*` in `src/router.tsx:937-948`, constants `src/constants/routes.ts:75-78`. Per-section "Favorites" tabs: `assistants/favorites`, `skills/favorites`, `workflows/favorites` (`router.tsx:246,269,488`), with `useFavoriteWorkflows.ts` and equivalents in `useAssistants.tsx:47`, `SkillsListPage.tsx:96`.

**Purpose C — hosted apps: favorites today.** None found. Searched `favorit` across `codemie:src/codemie/**/hosted*`, `rest_api/models/hosted_application*.py`, `codemie-ui:src/pages/applications/**`, `src/store/hostedApplications.ts`.
- Hosted app entity: `codemie:src/codemie/rest_api/models/hosted_application.py:66-148` (`HostedApplications`, `id: UUID`, `project`, `created_by`, `shared`, `is_global`, `name`, `description`, `lifecycle_state`, `security_state`, `updated_at`).
- Per-user hosted table exists: `HostedApplicationUserState` (:45-63) — quota/auth-cutoff only (`byte_limit`, `stored_bytes`, `auth_revoked_before`).
- Catalog list: `GET /v1/hosted-applications` (`rest_api/routers/hosted_applications.py:183-214`) → `HostedApplicationCatalog.list_apps` (`service/hosted_applications/catalog.py:466-539`): scopes `mine|project|marketplace|shared` (:59, `list_scope` :83-101), filters `q`, `project`, `created_by`, `shared`, `status`; **cursor** pagination, `limit` ≤100, sort `updated_desc|created_desc|name_asc`; card dict built by `app_projection` (`projections.py:19-74`).
- UI: Applications tabs `mine|project|marketplace|shared|platform` (`codemie-ui:src/pages/applications/applicationsRoutes.ts:20-27`), hosted tab config `HOSTED_COLLECTIONS` (`hosted/hostedCollections.ts:93-133`), card `HostedApplicationCard.tsx`, overflow menu `useHostedCardActions.tsx:129`, store `src/store/hostedApplications.ts`.

### Decisions Already in the Code

- Favorites stored as ID arrays inside one JSONB document per user, keyed by entity plural (`models/user_preferences.py:28-31`); alternative a normalized `(user_id, resource_type, resource_id)` table — reason none found.
- Toggle via full-document PUT (`user_preferences_repository.py:50-51`, `store/favorites.ts:255-257`); concurrent tabs can overwrite each other — no reason recorded.
- `FavoritesData` is a plain pydantic `BaseModel` (default `extra='ignore'`): an unknown key in a PUT body is dropped; a missing key on read takes the field default (`[]`).
- Favorites lists use sync sessions and page/per_page pagination; hosted apps use a separate async capped pool on the **same DB and schema** (`service/hosted_applications/runtime.py:45-79`) and `HostedActor` identity with `repository.transaction(...)` (`repository/hosted_applications/repository.py:292-315`), cursor pagination.
- Hosted rows are read through `access.readable(...)` (`core/hosted_applications/access.py:258`), lifecycle `active` only, and named grants (`catalog.py:95-100`); existing favorites lists apply no visibility filter.
- Hosted app IDs are `UUID` in DB; favorites arrays are `list[str]`.
- Convention: hosted capabilities exposed via `user_abilities` in projection (`projections.py:19-23`), same field name as `FavoriteItem.user_abilities`.

### Task Statements Checked Against the Code

- "reuse the existing approach of other entities (assistants, workflows, skills, etc.)" — holds: one shared mechanism exists (`user_preferences.favorites` + `FavoriteButton` + `favoritesStore`); "etc." — only these three entities have favorites (datasources, integrations etc. none found).
- "ideally little copy-paste" — the existing mechanism is itself copied per entity: 3 service methods, 3 router endpoints, 3 UI fetchers, 3 `useIs*Favorited` hooks, `if/else` chains in `FavoritesPage.tsx`.

### Consumers of Changed Contracts

- `user_preferences.favorites` / `FavoritesData`: `user_preferences_service.py:93,146,214,272`; router `:41-70`; `service/user/user_remap_service.py:73` (remaps `user_id` only, key-agnostic); UI `store/preferences.ts:21-25`, `store/favorites.ts:33-37,252-279`, `types/entity/favorites.ts:50-58`, three hooks above.
- `FavoriteItem` / `FavoritesListResponse`: three router endpoints; UI `types/entity/favorites.ts:26-48`, `FavoritesPage.tsx`, `useFavoriteWorkflows.ts`, `useAssistants.tsx:47-54`, `SkillsListPage.tsx:96,186`.
- `ResourceType` (UI): `AssistantCard.tsx:363,376`, `AssistantDetailsActions.tsx:189,220`, `WorkflowCard.tsx:199,325`, `SkillCard.tsx:212,225`, `FavoritesPage.tsx` (`FavoriteFilter`).
- `GET /v1/hosted-applications` scopes: `catalog.py:59` `SCOPES`, `_valid_list_filters` :179-196, `creators_query` :150-152; UI `hostedCollections.ts`, `applicationsRoutes.ts`.

### Architecture and Layers Affected

- Backend: model/migration (`user_preferences`), repository, service (`UserPreferencesService`, `HostedApplicationCatalog`), router (`/v1/preferences`, `/v1/hosted-applications`).
- UI: valtio stores (`preferences`, `favorites`, `hostedApplications`), shared components (`FavoriteButton`), pages (`favorites/`, `applications/hosted/`), router/constants.

### Integration Points

- `UserPreferencesService` → `Assistant`, `Skill`, `WorkflowConfig` models, `SkillRepository`, reaction services, `Ability`, `search_ranking`.
- Hosted catalog → `named_grant_service`, `access`, `Ability(user, grants=...)`, covers/eligible versions in `_project_page` (`catalog.py:550-560`).

### Patterns and Conventions

- Module-level singletons (`user_preferences_service = UserPreferencesService()`), `ExtendedHTTPException` in sync paths, `HostedApplicationError` in hosted paths.
- UI: valtio `proxy` stores, `useSnapshot`-derived flags, feature-gated routes (`FeatureGuard`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`codemie:.ai-run/guides/` present (api, data, architecture, testing…); none mention favorites or user_preferences. Prior task notes mention favorites: `docs/superpowers/tasks/2026-10-07-fix-favorites-usage-metrics/`.

### Architectural Decisions
No ADR on favorites storage. Hosted model docstring: "Seven SQLModel entities … (EPMCDME-16001)"; `runtime.py:45` comment on the isolated pool.

### Derived Conventions
Product docs (`docs` repo) describe favorites UI per section + Favorites page with "Filter by Type" (`docs/user-guide/assistants/favorites.md:15-84`).

---

## 4. Testing Landscape

### Existing Coverage
- `codemie:tests/codemie/service/test_user_preferences_service.py` — profile CRUD, per-entity list tests, `_FavoritesSearchRelevanceMixin` reused for 3 entities (:611-700).
- `codemie:tests/codemie/rest_api/routers/test_user_preferences_router.py` — 22 tests.
- `codemie:tests/codemie/service/hosted_applications/test_catalog.py`, `tests/codemie/rest_api/routers/test_hosted_applications_router.py`.
- UI: `src/store/__tests__/favorites.test.ts`, `src/hooks/__tests__/useAssistantPreferenceFlags.integration.test.ts`, `src/pages/favorites/__tests__/FavoritesPagePagination.integration.test.tsx`, `components/__tests__/FavoritesAllFilters.test.tsx`, `applications/hosted/__tests__/HostedApplicationCard.test.tsx`, `hostedCollections.test.ts`.

### Testing Framework and Patterns
Backend pytest with `patch` of `get_session`/repository (mock-heavy). UI vitest 5 + RTL.

### Coverage Gaps
No migration tests for `user_preferences`; no test-harness API/e2e tests for favorites or hosted apps; no UI test for `useSkillWorkflowPreferenceFlags`.

---

## 5. Configuration and Environment

### Environment Variables
`FEATURE_HOSTED_APPLICATIONS` overrides `features:hostedApplications` (`core/hosted_applications/settings.py:33`); `HOSTED_APPS_*` in `configs/config.py:99-121`. None for favorites.

### Configuration Files
`codemie:config/customer/customer-config.yaml:193` `features:favorites`, `:205` `features:favoritesPage`, `:376` `features:hostedApplications`. UI flags `src/constants/featureFlags.ts:23,25,56`.

### Feature Flags and Deployment Concerns
Favorites page gated by `FAVORITES` + `FAVORITES_PAGE` (`router.tsx:940`); hosted UI gated by `HOSTED_APPLICATIONS`. Docs describe `features:favorites` as "assistants, skills, and workflows".

---

## 6. Risk Indicators

- Duplication: any new entity added the current way copies a service method, endpoint, UI fetcher, hook and `FavoritesPage` branch (sections above).
- Hosted apps differ structurally from the three existing entities: async session/pool, `HostedActor` identity, cursor pagination, UUID ids, access via `readable()` + named grants + lifecycle/suspension (`catalog.py:83-101`).
- Existing favorites lists return items without a visibility check; hosted apps are access-sensitive (private, suspended, purged) — `user_preferences_service.py:99,150,218`.
- Full-document PUT with `extra='ignore'`: a UI that sends a key the backend does not know loses it silently; concurrent writes last-wins (`user_preferences_repository.py:50`).
- Hard-coded three-key defaults in several places: `models/user_preferences.py:49`, migration `a9f3c1d2e4b5`, UI `store/preferences.ts:24`, `store/favorites.ts:33-37`, `types/entity/favorites.ts:53-57`.
- Speculative: storing hosted favorites in the JSONB document needs no column change for reads (pydantic default fills missing keys), but `server_default` and UI defaults would diverge unless updated.
- Speculative: `FavoriteItem` is a flat union of entity fields; hosted card fields (`has_cover`, `artifact_kind`, `suspended`, `publisher`) are not in it.
- No test-harness coverage for favorites or hosted apps.

---

## 7. Summary for Complexity Assessment

Favorites today is one shared storage mechanism — a per-user JSONB document `user_preferences.favorites` with ID arrays for `assistants`, `workflows`, `skills`, toggled by full-document PUT `/v1/preferences/{user_id}` — wrapped by per-entity copies: three list methods in `UserPreferencesService`, three list endpoints, three UI fetchers in `favoritesStore`, three `useIs*Favorited` hooks and per-entity branches in `FavoritesPage.tsx`. The generic parts are `FavoriteButton`, `addFavorite/removeFavorite` (key derived from `resourceType`), and the `_get_favorite_ids/_paginated_result` helpers. Hosted applications have no favorites anywhere in the backend, UI or docs.

The change touches two code repositories (backend: model defaults, service, router; UI: types, stores, hosted card/details, Applications tabs, Favorites page) plus docs. Novelty comes from hosted apps not fitting the existing per-entity pattern: they live behind an async, separately pooled transaction with `HostedActor` identity, UUID ids, cursor pagination and access rules (`readable`, named grants, suspension, purge), while existing favorites lists use sync sessions, offset pagination and no access filtering.

Test posture: backend unit tests exist for preferences (service + router, with a mixin already reused across entities) and for the hosted catalog; UI has store and Favorites page tests and a hosted card test; the test harness has nothing for either area. Key risks: duplication growth, the access/visibility gap if hosted favorites follow the existing list approach, hard-coded three-key defaults in five places, and last-write-wins full-document PUT.

---

## 8. External References

None named by the task.

## Facts Added by Review

Researched for the names the spec relies on, after the analysis above was written. Read like the facts layer; where a line here contradicts one above, this one was read later.

- Defined `src/codemie/rest_api/security/hosted_applications.py:83`: `async def hosted_actor(request, user=Depends(authenticate)) -> HostedActor`.
- Defined `src/codemie/core/hosted_applications/access.py:58`: `async def platform_user(session, user) -> User`.
- What it keeps from the input `User`: `id`, `roles`, `default_project`, `email`, `username`, `name`, `is_auditor`, `knowledge_bases`, `auth_token` and the other fields. `model_copy` does not re-run the `resolve_is_admin` validator (`src/codemie/rest_api/security/user.py:160`). That validator sets `is_admin = True` for `ENV=local`, and from IdP roles when `ENABLE_USER_MANAGEMENT` is off; `platform_user` overwrites `is_admin`, so the local-env admin override does not survive the copy.
- `src/codemie/service/hosted_applications/administration.py:52`, in `security()` (suspend/reinstate): `user = await platform_user(tx.session, identity.user)`, then `user.is_admin` gates it.
- Docstring references in `projections.py:36` and `grant_descriptor.py:90` (they expect a `platform_user` copy as input). `access.py` lines 128 and 240 say the predicates must receive a `platform_user` copy, never the request user.
- Today on the list path (`HostedApplicationCatalog.list_apps`, catalog.py:514): inside `repository.transaction(*identity)`, `user = _platform_user(tx, identity.user)`, then `select(App).where(list_scope(App.__table__, scope, user), *filters)`, rows paged by cursor (`limit + 1`), then `_project_page(tx, user, selected)`. This is cursor paging with a `next_cursor`, and the signature has no `page`/`per_page`.
- Related predicate: `is_eligible(user)` (access.py:53) is just `user_type != EXTERNAL`; its docstring says that on a `platform_user` copy it also covers inactive and deleted.
- Admin status for hosted apps comes from the `users` row, not from request roles (`administration.py:49` docstring; `access.py:61`). Maintainers count as admins.
- `platform_user` is read once per transaction and cached on `tx` (`catalog.py:378`); the cache keys on `user.id`, so a second user in the same transaction is recomputed and replaces the cached one.
- "`hosted_actor` rejects external accounts with 403 ACCOUNT_NOT_SUPPORTED": holds (security/hosted_applications.py:85-86).
