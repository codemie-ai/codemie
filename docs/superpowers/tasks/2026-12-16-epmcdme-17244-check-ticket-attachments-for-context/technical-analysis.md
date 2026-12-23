# Technical Research

**Task**: hosted-applications grants download access
**Generated**: 2026-12-16
**Research path**: filesystem

---

## 1. Original Context

Implement EPMCDME-17244 "Backend: per-person download grant for hosted apps" in the codemie repo. Full story with ACs, decisions and constraints is at docs/superpowers/tasks/2026-12-16-epmcdme-17244-check-ticket-attachments-for-context/story.md (read; AC1-AC11, D1-D5, NG1-NG4, constraints: route check serves both routes, update docs/hosted-applications/architecture.md and the OpenAPI baseline). Product owner hints (2026-12-09): download check is `service/hosted_applications/downloads.py open_original -> tx.managed_app (WRITE)` shared by both routes; `sharing_manager` in `core/hosted_applications/access.py`; grants in `permissions` table via `named_grant_service.py` (Action READ/WRITE/DELETE shared with assistants; `_user_payload`/`list_statement` carry no level); `grant_descriptor.py`; activity taxonomy; flags `can_download_live` in catalog.py and projections.py; architecture.md; OpenAPI baseline. Open design question: how to store "download" next to view on the same permissions entry without a new Action enum value, without WRITE, without changing assistant behaviour (check existing columns such as grant_source, and alembic constraints).

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: a non-manager downloads the live original.**
- `service/hosted_applications/downloads.py:134` `open_original(identity, app_id, version_id|None)`: `directory.require`, then `tx.managed_app(app_id, user)` (line 143, WRITE action, no suspension check), `target = version_id or app.active_version_id`, `NO_LIVE_VERSION` 404, `_owned_version`, `stored_original` -> `VERSION_NOT_DOWNLOADABLE` 404, `download_eligible` -> `STORAGE_UNAVAILABLE` 503, then streams with capacity slots (`DOWNLOADS_BUSY` 503). Non-manager gets plain 404 from `managed_app` (`not_found()`).
- Routes `rest_api/routers/hosted_applications.py:450` (`/{app_id}/original`, passes `None`) and `:460` (`/{app_id}/versions/{version_id}/original`) both call `catalog.open_original` (`:457`, `:472`). The route cannot currently tell the service which route was used except via `version_id` being None/not None.
- `repository/hosted_applications/repository.py:111` `managed_app` -> `access.manageable(..., WRITE)` (`core/hosted_applications/access.py:230`). `MANAGER_GRANT_ACTIONS` (`access.py:45`) is an empty frozenset: the SQL manager term can admit a named grant at a covering level for WRITE, currently never.
- `readable()`/`_viewer()` (`access.py:219,258`): a READ grant admits viewing, never while suspended (`security_state != suspended`); `is_granted` (`:147`) is the Python twin, also false while suspended.

**Purpose B: who may grant/change/stop (D2).**
- `access.sharing_manager` (`access.py:206`) = creator, project admin, platform admin/maintainer, with no grant branch. `repository.sharing_app` (`repository.py:127`) selects active apps via it; `catalog._sharing_app` (`catalog.py:783`) maps 404 to 403 `ACCESS_DENIED` (descriptor `not_owner_message`) for readers. Used by `share` (`:802`), `unshare` (`:823`), `shared_with` (`:900`), `sharable_users`, share-link methods.
- `grant_descriptor.py:78` `before_grant` = `suspend_refuses(app, "share_on")` (409 `APP_SUSPENDED`); `is_owner` = `is_sharing_manager`. `named_grant_service._prepare_grant` calls `_check_owner` then `before_grant`; `_prepare_revoke` skips `before_grant` (revoke allowed while suspended).
- Routes: `POST/DELETE /hosted-applications/{app_id}/share` (`routers/hosted_applications.py:336,351`) body `body.user_ids` only; `GET .../shared-with` (`:309`).

**Purpose C: storing a per-person grant and its level.**
- `rest_api/models/permission.py:63` `Permission` (`permissions` table). Columns: `resource_type` (PG enum), `resource_id` uuid, `principal_type` (enum), `principal_id`, `permission_level` (PG enum `codemie.action` from `Action`, NOT NULL, default READ), `grant_source` varchar(16) NULL ('name'|'link'), `source_link_id` uuid FK `share_links`, `created_by` json. Unique `unique_resource_principal` (resource_type, resource_id, principal_type, principal_id): one row per person per resource. CHECK `permissions_grant_source_check` (`:73`) ties `grant_source`/`source_link_id` only; it does not constrain `permission_level` or any other column. No other flag column exists. Migration `src/external/alembic/versions/f8d24a6c0b17_platform_sharing_grants_and_links.py` added `grant_source`/`source_link_id`/CHECK; its permissions steps run inside `IF to_regclass('permissions') IS NOT NULL` (isolated hosted-only test schemas lack the table).
- `core/ability.py:32` `Action` READ/WRITE/DELETE; `_LEVEL_ORDER` (`:40`); `levels_covering` (`:43`) is the only definition of the level order.
- `named_grant_service.py`: `grant_rows` writes `permission_level=level`, `grant_source='name'`; `upsert_statement` (`:147`) ON CONFLICT updates only when existing row is a link grant or level not covering the new level (so a lower or equal level is not overwritten; comment: "a lower level is set by revoke and grant"); `live_grants`-based `preload_statement`/`_preloaded` (`:265,313`) read only (resource_id, permission_level) -> `PreloadedGrants` -> `Ability`/`is_granted`; `grant_exists_term` used by `access._grant` and `catalog.py:192` (scope=shared "any live per-person grant").
- `list_statement` (`:242`) selects principal_id, grant_source and user columns; `_user_payload` (`:501`) returns id, username, email, name, picture, grant_source; no level. `list_shared_with`/`alist_shared_with` are shared by assistants (`service/assistant/assistant_share_service.py:165`, `SharedWithResponse` at `rest_api/routers/assistant/management.py:87`) and hosted (`catalog._shared_with` `:914`, response is plain dict via `reply()`; OpenAPI response schema for hosted shared-with is `{}` at baseline `openapi.json:76855`).
- `link_grant_statement` (`:182`) writes READ link rows; `share_link_service.py` and `POST /v1/permissions` (refuses hosted/assistant grants) also touch the table.
- Other readers of `permissions` rows: `assistant_share_service.py` (via named_grant_service), `share_link_service.py`, `models/permission.py` APPLICATION-principal `get_for`.

**Purpose D: audit of grant changes (AC5).**
- `named_grant_service._event` (`:357`) builds `ActivityEventCreate` with attributes incl. `before`/`after` (Action values), `grant_source`, plus `extra`; event types from descriptor: `hosted_application.grant.added` / `.removed` (`grant_descriptor.py:99`), registered in `service/activity/activity_taxonomy.py:46-47`. `_grant_events` (`:404`): `before = prior.permission_level or READ` for updates; fires only for rows returned by upsert (inserted, or changed per upsert WHERE). `_removal_events` carries `row.permission_level` as `before`. Events are written in the same transaction (`insert_many_strict`). Assistant events use the same `_event`.

**Purpose E: UI flags (AC6).**
- `projections.py:28` `can_manage` = `WRITE in Ability(...).list(app)`; `app_projection` (`:33`) adds `can_download_live` only inside `if manager:` (`:82-93`); `can_share` from `access.is_sharing_manager`.
- `catalog.py:425` `_grants` loads the caller's grants once per transaction; `_project` (`:432`) computes `live_downloadable` only for `manageable_apps` (`:447-452`) via `DownloadServiceMixin._live_downloadable` (`downloads.py:123`); list path sets `tx.live_downloadable` (batch, around `:772`, `managed = {... can_manage ...}`). Version-level `can_download` flag at `service/hosted_applications/uploads.py:354` from `download_eligible`.

**Other touched code**: `service/hosted_applications/catalog.py` (HostedApplicationCatalog mixes in downloads), `rest_api/routers/hosted_applications.py` (`DOWNLOAD_RESPONSES`, `download_response`).

### Decisions Already in the Code

- Named grants are level-only: one `permission_level` per person; hosted uses READ only; "WRITE reserved for edit" is recorded in `access.py:42-45` (`MANAGER_GRANT_ACTIONS` comment: edit access adds `Action.WRITE` and `Role.GRANTED` under WRITE) and `grant_service.grant` docstring "Only READ is requestable through the APIs today (D9)". Alternative of a separate download flag/column: none found (no download column on permissions). Reason: recorded only as D9.
- Level order lives only in `levels_covering` (`ability.py:43`); PG enum `codemie.action` has the three values, so a new Action value would also need an enum migration and would enter `_LEVEL_ORDER`.
- Sharing rule excludes grantees (`access.py:206` docstring); download of the original is manager-only by reusing `managed_app` (`downloads.py:143`); docs describe it at architecture.md "Original download" (~line 756-790).
- Suspension: grants stop counting when suspended in `is_granted`/`_viewer`; `before_grant` blocks granting while suspended; revoke allowed (`_prepare_revoke` docstring). Download path does not check suspension (managers can download from suspended apps; confirmed by `downloads.py:143` using only `managed_app`).
- Convention: SQL term plus Python twin for each access rule, tested by `tests/.../test_access.py` and `test_access_matrix.py`; shared module changes also carry assistant behaviour (`named_grant_service` is shared; `test_named_grant_service.py`, `test_assistant_share_service.py`).
- Data direction: "download" needs to be stored per (app, person) and read both as "does person P have it for app A" (download path, once per request) and "list per app" (shared-with); stored today only as a level readable via `live_grants` (resource_id, level) tuples.

### Task Statements Checked Against the Code

- "Download ... manager-only, one access check serves both routes; non-manager plain not found": holds (`downloads.py:143`, `repository.py:111`).
- "Who may share: creator, project admins, platform admins/maintainers": holds (`access.py:125,206`).
- "Platform levels shared with assistants; hosted uses only view; edit reserved": holds (`access.py:42-45`; assistant READ/WRITE grants use the same enum; `grant`'s `level` param exists but is never given by hosted code `catalog.py:813`).
- "Share request accepts people only; shared list carries no level, format shared with assistants": holds (`routers/hosted_applications.py:348`; `named_grant_service._user_payload:501`). Hosted shared-with response is an untyped dict, baseline schema `{}`; assistant response is typed `SharedWithResponse` (`management.py:87`, baseline `openapi.json:30219`).
- "Grants and project membership stop counting while suspended, download path does not check suspension": holds (`access.py:147-154`, `:137-144`; `open_original` has no suspension check; managers bypass because `manageable` has no suspension term).
- "Every grant change is an activity event with level before/after; a lowered level has no event": holds for added/removed (`_event`); the lowering case holds in the sense that `upsert_statement` never lowers a level (WHERE `level not in levels_covering(new)`), so no event fires.
- "UI reads server-sent flags; live Download flag only for managers": holds (`projections.py:82-93`, `catalog.py:447`).
- AC10 / D1 "assistant levels/lists/responses byte-identical": keeps in place `named_grant_service` shared functions (`list_statement`, `_user_payload`, `upsert_statement`, `_event`, `grant_rows`) used by `assistant_share_service.py` (list at `:165`, grant `:50`, revoke `:66`) and baseline `SharedWithResponse`.
- Constraint "grantee rule live-only without loosening named-version route for managers": the two routes differ only by `version_id` argument to `open_original` (`routers:457,472`); `version_id=None` also happens for the live route, so the service cannot currently distinguish "live route" from "named route naming the live version" (D5: grantee cannot name a version) - the service signature would be the place; no existing distinction found.
- Hint "grants via Action enum shared with assistants; `_user_payload`/`list_statement` carry no level": holds.
- Hint "check grant_source and alembic constraints": `grant_source` is a provenance field ('name'/'link') constrained by `permissions_grant_source_check` (CHECK allows only NULL/'name'/'link'); extending its values needs a CHECK change; `permission_level` has no CHECK beyond the enum type.

### Consumers of Changed Contracts

- `permissions` table schema / `Permission` model (if changed): `rest_api/models/permission.py`, `named_grant_service.py` (all statements), `share_link_service.py`, `assistant_share_service.py` via service, `test_share_link_migration.py`, `test_schema_parity.py` (hosted schema parity tests), isolated-schema migration (`to_regclass` guard).
- `named_grant_service.list_statement`/`_user_payload`/`_sorted_users`: consumed by `assistant_share_service.list_shared_with` (assistant response, `SharedWithResponse`) and hosted `catalog._shared_with`; any new key leaks to assistants unless kept hosted-only.
- `upsert_statement`/`grant_rows`/`_grant_events`/`_event`: assistant grant and revoke, hosted share, link grants (`link_grant_statement` leaves existing rows).
- `live_grants` / `preload_statement` / `PreloadedGrants`: `Ability` (`core/ability.py` GRANT_LOADER), `access._grant`, `catalog._grants`, `catalog.py:192` scope=shared, assistant read paths.
- `Action`/`levels_covering`: all of the above plus `Permission.get_for` and PG enum `codemie.action`.
- `open_original`/`managed_app`: both routes; `DownloadServiceMixin._live_downloadable` consumers: `_project` (`catalog.py:448`) and list batch path; `tests/.../test_downloads.py` (47 matches).
- `app_projection` / `can_download_live`: `_project` and list; `test_projections.py`; OpenAPI baseline lists app responses as untyped `{}` for hosted (verified only for shared-with).
- Activity taxonomy `hosted_application.grant.added/removed` (`activity_taxonomy.py:46-47`): consumed by activity reader/UI; a new event type would require taxonomy registration.

### Architecture and Layers Affected

Router (`rest_api/routers/hosted_applications.py`), service (`catalog.py`, `downloads.py`, `projections.py`, `grant_descriptor.py`), shared permission service (`service/permission/named_grant_service.py`), core access rules (`core/hosted_applications/access.py`), repository (`repository/hosted_applications/repository.py`), model + alembic (`rest_api/models/permission.py`, `src/external/alembic/versions`), activity (`service/activity`), docs, OpenAPI baseline.

### Integration Points

Hosted code <-> shared `named_grant_service` <-> assistants; `Ability`/`PreloadedGrants`; activity repository; `users`/`user_projects` tables for recipients and managers.

### Patterns and Conventions

`NamedGrantDescriptor` registry (`named_grant_types.py`), SQL builder + Python twin, async `a*` twins of sync functions, grants preloaded once per `tx`, `HostedApplicationError(code, message, status)` for refusals, transaction lock order quota -> app.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists (AGENTS.md index; not individually read beyond relevance: api/provisioning, data/database-patterns). `docs/hosted-applications/architecture.md`: permissions table row (~213), sharing manager/viewer matrix (~617-624), named grants and share links (~682-714), "Original download" (~756-790, flags `can_download` / `can_download_live` ~768), migrations (~1072).

### Architectural Decisions
D9 (hosted grants view-only), S-17/S-18 labels in code comments (revoke by any sharing manager; recipient rule). Story decisions D1-D5.

### Derived Conventions
Access rules defined once in `core/hosted_applications/access.py`; docs updated alongside behaviour.

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie/service/hosted_applications/`: `test_downloads.py`, `test_projections.py`, `test_catalog.py` (271 share/grant matches), `test_access_matrix.py`, `test_share_links_pg.py`, `test_grant_descriptor.py`, `test_share_link_migration.py`, `test_schema_parity.py`; `tests/codemie/core/hosted_applications/test_access.py`; `tests/codemie/service/permission/test_named_grant_service.py`; `tests/codemie/service/assistant/test_assistant_share_service.py`; router guard baseline `tests/codemie/rest_api/router_guards/baselines/openapi.json`.

### Testing Framework and Patterns
pytest; some tests need PostgreSQL (`*_pg.py`, parity/migration tests).

### Coverage Gaps
No test exists for a non-manager downloading; no test of a download level on a grant; no test distinguishing live vs named version route for a non-manager.

---

## 5. Configuration and Environment

### Environment Variables
Download limits via `ContentLimits` (`hosted_apps_gateway/admission.py`): `download_concurrency`, `download_per_user`, `download_queue_seconds`, `download_seconds`; unchanged by the task as stated.

### Configuration Files
Alembic at `src/external/alembic/versions` (not the `clients/postgres` path hinted nowhere).

### Feature Flags and Deployment Concerns
None found for hosted download. Migrations run on the shared platform schema; hosted-only test schemas skip `permissions` DDL.

---

## 6. Risk Indicators

- Speculative: any new stored value on `permissions` touches a table shared with assistants (`named_grant_service` functions `list_statement`, `_user_payload`, `upsert_statement`, `_event`); AC10 requires byte-identical assistant output. See "Consumers of Changed Contracts".
- Speculative: a new Action value would change the PG enum `codemie.action` and `_LEVEL_ORDER`/`levels_covering`, which D1 forbids; WRITE is excluded by D1 and by `MANAGER_GRANT_ACTIONS` semantics (WRITE grantee would also pass `manageable`).
- `grant_source` is a provenance field with a CHECK on allowed values (`permissions_grant_source_check`); it is not a free-form flag.
- `upsert_statement` never lowers a level and only updates on link->name or non-covering level; changing or stopping download on an existing row is not expressible through it today (comment says lowering is done by revoke + grant), and lowering emits no event (AC5 requires events for stopped).
- `open_original` cannot tell the live route from the named route; `managed_app` is the only gate; `_live_downloadable` and flags are computed only for managers (`catalog.py:447`).
- Suspension: no check on download path; grants already ignored while suspended (`is_granted`), but a new grantee download rule needs its own suspended refusal with the same codes as managers (managers are not refused when suspended: AC11).
- Keeps an existing mechanism in place: the shared `list_statement`/`_user_payload` (no level) for assistants and hosted lists (see Task Statements).
- Migration: `permissions` DDL is guarded by `to_regclass` in isolated hosted-only schemas (`f8d24a6c0b17`); schema parity and migration tests exist.
- OpenAPI baseline: hosted shared-with responses are untyped; assistant `SharedWithResponse` is typed.

---

## 7. Summary for Complexity Assessment

Layers touched: router, hosted service (downloads, catalog, projections, descriptor), shared permission service, core access rules, repository, `permissions` model plus possibly one alembic migration, activity events, docs and OpenAPI baseline. The change surface is about 8-12 source files plus tests and two doc artifacts. Both download routes funnel through one `open_original` gate (`managed_app` WRITE); the route-to-service distinction between live and named version does not exist today.

Technical novelty: moderate. Grants today store only one level per person; hosted uses READ only and no per-grant flag exists, and the CHECK constraint on `permissions` covers only `grant_source`/`source_link_id`. `named_grant_service` is a shared module whose list, upsert and event code serves assistants, so hosted-only data must not leak into assistant output. Existing tests are strong around access matrix, grant events and download eligibility; there are no tests for non-manager download.

Key risks: assistant regression (shared statements and responses), the storage choice for the download state (no existing column fits; enum extension and WRITE are excluded by D1), suspension semantics distinct from managers, and event semantics for changing/stopping download which the current upsert does not express.

---

## 8. External References

None named by the task (story.md is in-repo and was read in full; see Section 1).
