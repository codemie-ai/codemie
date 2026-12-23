# EPMCDME-17244 Per-person download grant for hosted apps (backend) Implementation Plan

**Goal:** A sharing manager can allow, stop and list per-person download of a hosted app's live original; that person downloads it through the existing routes.

**Requirements source:** `story.md` (AC1-AC11, D1-D5, NG1-NG4) in this directory. Analysis: `technical-analysis.md`.
Commit per task using the repository's existing convention. Tests are scoped to the new behaviour only.

## Storage decision (D1)

New column `permissions.can_download boolean NOT NULL DEFAULT false`. The person keeps their one row; `permission_level` stays READ; `Action`, `_LEVEL_ORDER` and the PG enum `codemie.action` are untouched, and WRITE is never used.

Why this and not the alternatives:
- Reusing `grant_source` is a provenance field under CHECK `permissions_grant_source_check`; overloading it breaks link-to-name upgrade.
- A second row per person breaks "one entry per person" and the unique constraint.
- A new `Action` value or WRITE is forbidden by D1 (a WRITE grantee also passes `manageable`).

Assistant safety (AC10): no shared statement in `named_grant_service` (`list_statement`, `_user_payload`, `upsert_statement`, `_event`, `grant_rows`, `preload_statement`) is edited. Their inserts omit the column, so it defaults to false; upsert's `set_` does not name it, so an existing flag survives a re-share or a link-to-name upgrade. Hosted-only code reads and writes the column.

Migration cost: one `ADD COLUMN ... DEFAULT false NOT NULL` on a shared table. On PostgreSQL 11+ a constant default is metadata-only, with no rewrite and a short `ACCESS EXCLUSIVE` lock. The DDL runs inside the `IF to_regclass('permissions') IS NOT NULL` guard used by `f8d24a6c0b17`, because hosted-only test schemas lack the table. Downgrade drops the column.

## Assumptions (not in the story)

1. Granting download to someone with no entry creates a normal by-name READ grant first (via `named_grant_service.agrant`, so validation, creator rule and `grant.added` event come for free), then sets the flag.
2. Removing a person (existing `DELETE /share`) deletes the row and so ends download. Its existing `hosted_application.grant.removed` event is the AC5 record; no extra event or attribute is added, to keep the shared `_event` unchanged.
3. Allow and stop write two new hosted events, `hosted_application.download.allowed` and `.stopped`, with actor, principal, project, `before`/`after` (bool) and `occurred_at`.
4. A suspended app refuses allow with 409 `APP_SUSPENDED` (reusing the `share_on` gate, so `SUSPEND_GATED_ACTIONS` and `suspension_refuses` are unchanged). Stop is allowed while suspended.
5. For a grantee, a suspended app or a named-version request gets the plain `not_found()` 404 of AC8. A manager's named-version download is untouched. The other refusals (`NO_LIVE_VERSION`, `VERSION_NOT_DOWNLOADABLE`, `STORAGE_UNAVAILABLE`, `DOWNLOADS_BUSY`) are the same code path a manager takes (D3).
6. The live vs named route is distinguished by `version_id is None`, because the live route already passes `None`. No router change is needed for that.
7. `can_download_live` is sent to a grantee only while the app is not suspended; absent means "do not show Download".
8. The stored flag is read through one SQL term plus a hosted-only id query. No Python twin is added, because the flag is never evaluated from preloaded `Ability` grants.

## Tasks

### Task 1: Column and migration
**Files:** `src/codemie/rest_api/models/permission.py` (class body near line 105), new revision in `src/external/alembic/versions/` (its `down_revision` is the current head, found with `alembic heads`; `f8d24a6c0b17` is not the head).
Add `can_download: bool` as a `sa.Boolean` column, `nullable=False`, `server_default=sa.false()` and Python default `False`. The migration adds the column under the `to_regclass('permissions')` guard and drops it on downgrade.
**Test-first: yes** - a migration/parity test (beside `test_share_link_migration.py` and `test_schema_parity.py`) fails because `permissions.can_download` is absent. After upgrade existing rows read false, and the isolated hosted-only schema still migrates.

### Task 2: Access term and repository reads
**Files:** `src/codemie/core/hosted_applications/access.py`, `src/codemie/repository/hosted_applications/repository.py:111-140`.
- `access.download_grantee(apps, user_id_expr)` is a SQL `EXISTS`: eligible user, `apps.c.security_state != SECURITY_SUSPENDED`, and a `permissions` row for this app and user (`principal_type` USER, `can_download` true, principal an eligible internal user via `grant_recipient`). It never joins `manageable`, `sharing_manager` or `MANAGER_GRANT_ACTIONS`.
- `repository.download_granted_app(app_id, user)` returns the active app when `download_grantee` holds, else `not_found()`. It goes through `_gated_app(query, lock=False)`.
- `repository.download_granted_ids(user, app_ids)` returns the subset of ids where the term holds.
**Test-first: yes** - `test_access.py` / `test_access_matrix.py`: a flagged grantee passes, and these do not pass: a READ-only grantee, a flagged grantee of a suspended app, a flagged external or ineligible user, a link-grant row with the flag false, and a project member or marketplace viewer with no row.

### Task 3: Grantee download through `open_original`
**Files:** `src/codemie/service/hosted_applications/downloads.py:134-160`.
Replace the single `tx.managed_app(...)` call (line 143) with a helper. It tries `managed_app` first. On a 404 and only when `version_id is None`, it tries `download_granted_app`; any other 404 is re-raised unchanged. Everything after the app is resolved (target, `NO_LIVE_VERSION`, `_owned_version`, `stored_original`, `download_eligible`, slots) stays shared, so the codes match a manager's. The manager path is byte-identical, including named versions and suspended apps (AC11).
**Test-first: yes** - `test_downloads.py`: a flagged grantee gets the live original with its original file name (AC1) and the new live version after a version change (AC2). A grantee gets 404 with no bytes for a named version (the live id too), for a suspended app, and with no flag (AC7, AC8). `NO_LIVE_VERSION` and `VERSION_NOT_DOWNLOADABLE` are returned as a manager gets them. Manager named-version and suspended downloads are unchanged.

### Task 4: Allow and stop download (service, events, routes)
**Files:** new `src/codemie/service/hosted_applications/download_grants.py`, `catalog.py` (beside `share`/`unshare`, lines 802-835), `grant_descriptor.py`, `src/codemie/service/activity/activity_taxonomy.py:46-47`, `src/codemie/rest_api/models/hosted_application_requests.py:34`, `src/codemie/rest_api/routers/hosted_applications.py` (beside `/share`, lines 336-363).
- `catalog.allow_download(identity, app_id, user_ids)`: `_sharing_app(lock=True)`, the same `CREATOR_ALREADY_HAS_ACCESS` check as `share`, then `named_grant_service.agrant` (refuses a suspended app with `APP_SUSPENDED`, and a non-manager with 403 via `descriptor.is_owner`). Then `download_grants.set_flag(session, app, user_ids, True)` runs an `UPDATE ... SET can_download=true WHERE can_download=false RETURNING principal_id`, and one `.allowed` event is written per returned row in the same transaction with `activity_event_repository.async_insert_many_strict`.
- `catalog.stop_download(...)`: `_sharing_app(lock=True)`, with no suspension check, then the same helper with `False`, which writes `.stopped` events. The person's row and READ access stay. A missing id or an unflagged person is a no-op.
- Event type constants live in `grant_descriptor.py` and both types are registered in `activity_taxonomy.py`. Request model `DownloadUsersRequest(user_ids)` has the shape of `ShareUsersRequest`.
- Routes `POST` and `DELETE /hosted-applications/{app_id}/download-access`, with the `mutation` guard like `/share`, return the shared-with payload (Task 5).
**Test-first: yes** - `test_catalog.py` / `test_download_grants.py`: a creator, project admin or platform admin allows download to a new, an already shared and a project-member person (AC1). Stopping applies at once, so the next download is 404 (AC3). While suspended, allow gives 409 and stop and `DELETE /share` succeed (AC3). A flagged grantee or a plain viewer who calls allow or stop gets 403 (AC9). Each change writes one activity event with actor, person and time (AC5). A repeated allow writes no event.

### Task 5: Shared-with list and UI flags
**Files:** `catalog.py:914` (`_shared_with`), `catalog.py:432-464` (`_project`) and `:768-781` (`_project_page`), `downloads.py:123`, `projections.py:33-95`.
- `_shared_with` merges a hosted-only `SELECT principal_id WHERE can_download` into each user dict as `can_download: bool`. `named_grant_service.list_statement` and `_user_payload` are not touched.
- `app_projection` gets a `download_grantee: bool = False` argument and puts `can_download_live` in the result when `manager or download_grantee`. A plain viewer still gets no such key.
- `_project` and `_project_page` pass the apps that are managed or granted (via `download_granted_ids`) to `_live_downloadable`. `can_download_live` reuses `download_eligible`, so it matches `open_original`.
**Test-first: yes** - `test_catalog.py`: shared-with shows true for a flagged person and false for the others (AC4). `test_projections.py`: a grantee gets `can_download_live` true only with a stored original and a live version, false without one, and absent while suspended. A viewer has no key, and the manager projection is unchanged (AC6).

### Task 6: Assistant regression guard
**Files:** `tests/codemie/service/permission/test_named_grant_service.py`, `tests/codemie/service/assistant/test_assistant_share_service.py`.
Add assertions that assistant share, list and revoke return the same keys and levels (no `can_download` in the payload, no new event type), and that a hosted flag survives a re-share of the same person.
**Test-first: no - characterization; passes before and after the change (AC10).**

### Task 7: Architecture doc
**Files:** `docs/hosted-applications/architecture.md` (permissions table row ~213, access matrix ~617-624, named grants ~682-714, "Original download" ~756-790, migrations ~1072).
Document the `can_download` column and why it was chosen, `download_grantee` and the live-only rule, the new routes, events and `can_download` in shared-with, the suspension rules (D4), and the grantee flag.
**Test-first: no - documentation only.**

### Task 8: OpenAPI baseline
**Files:** `tests/codemie/rest_api/router_guards/baselines/openapi.json` and `route_precedence.json`.
Run `poetry run python -m tests.codemie.rest_api.router_guards.regenerate_baselines` once the routes exist, and check that the diff holds only the two new `download-access` operations and the new request schema (no assistant paths).
**Test-first: no - generated artifact; `test_openapi_snapshot.py` is the check.**

## Negative-constraint pass

negative-constraints:
- "not the level reserved for edit": Task 1 never writes WRITE, and `MANAGER_GRANT_ACTIONS` stays empty.
- "no new value in the platform level order": Task 1 touches no `Action`, enum or `levels_covering`.
- "assistant levels/lists/responses byte-identical": the shared statements are untouched, and Task 6 guards it.
- "share request accepts people only / no level": `/share` is unchanged, and downloads use their own route.
- "grantee rule live-only without loosening the named-version route for managers": Task 3 falls back to the grant only when `version_id is None`, and the manager path comes first and is unchanged.
- "person who cannot share (incl. a grantee) is refused": Task 4 uses `_sharing_app`, which has no grant branch.
- "managers unchanged incl. suspended": `managed_app` has no suspension term and is not edited.
- NG1-NG4 (UI, share link granting download, groups and edit access, SDK/CLI wording, version-live reminder): no task touches them. Link grants keep `can_download` false.
