# Technical Research

**Task**: project bulk assignment default-project
**Generated**: 2026-10-14
**Research path**: codegraph

---

## 1. Original Context

Task: EPMCDME-15767 "Allow setting the default project when bulk adding users to a project". Backend only (codemie-ui and codemie-sdk out of scope). Python, FastAPI, SQLModel, Poetry.

Existing code to reuse (do not reimplement):
- src/codemie/rest_api/routers/projects/membership.py (bulk_assign_users_to_project handler)
- src/codemie/rest_api/routers/projects/_common.py (_authorize_project_access)
- src/codemie/service/project/project_assignment_service.py (bulk_assign_users_to_project)
- src/codemie/repository/user_project_repository.py (set_default, get_default_for_user, get_by_users_and_project)
- src/codemie/service/user/user_access_service.py (set_default_project, _change_default_project)
- src/codemie/rest_api/security/authentication.py (admin_or_maintainer_access_only)
- src/codemie/rest_api/security/user.py (resolve_default_project, resolve_membership_default)
- BulkAssignmentRequest / BulkAssignmentResponse models
- EPMCDME-15109 / 15110 (default-project foundation, already in main; reference artifacts in docs/superpowers/tasks/2026-09-23-epmcdme-15110-default-project-foundation/)

Required behavior (confirmed by ticket author). Endpoint stays POST /v1/projects/{projectName}/assignments. Add optional `set_as_default: bool = False` to BulkAssignmentRequest.
1. false/absent: behavior EXACTLY as today (incl. role upsert for existing members). is_default must not be written or changed.
2. true:
 a. Only platform administrators and maintainers may use it. Everyone else (incl. project admins/owners who pass _authorize_project_access today) gets 403 and NOTHING is written. Enforced on backend, separately from _authorize_project_access.
 b. New member: create membership with requested role AND persist is_default=true.
 c. Existing member: DO NOT change role. Only persist is_default=true.
 d. User already has another default: target replaces it; previous membership untouched. Exactly one default per user (partial unique index uix_user_projects_one_default must never be violated).
 e. Idempotent: repeated request creates no duplicates and no conflicting default state.
 f. Invariant from 15109: default project must be one of the user's memberships.
3. ATOMIC (all-or-nothing) like current bulk op: validate everything first, then write in one transaction; any failure rolls back everything (memberships AND default flags).
4. Per-user result list must report what happened (existing `action` values plus whether default was set). Response backward compatible for clients not sending the flag.
5. Personal project still rejected.
6. Reuse existing set-default logic from 15109, do not duplicate. Handle concurrent-change IntegrityError same as _change_default_project (409), if applicable.

Domain facts: the UI "Default" badge is an EFFECTIVE value from resolve_default_project (stored default, else personal project, else first by name); fallback never persisted. Tests must assert the PERSISTED is_default on UserProject rows, never resolve_default_project output.
Constraints: no new dependencies, no DB migration (is_default and partial unique index exist). Tests are explicitly requested (strict TDD). Existing test patterns: tests/codemie/service/user/test_user_access_service_default_project.py and tests/codemie/rest_api/routers/test_user_management_router_default_project.py.

In your analysis pay special attention to: session/transaction handling (does set_default / get_by_users_and_project commit internally, which would break atomicity?), how existing bulk validation works, how admin/maintainer is determined, and exact response model shape.

---

## 2. Codebase Findings

### Existing Implementations
- `src/codemie/rest_api/routers/projects/membership.py:116` — `POST /projects/{projectName}/assignments` sync handler `bulk_assign_users_to_project(request, payload, project_name, authorized_project=Depends(_authorize_project_access))`. Opens `with get_session() as session:`, calls `project_assignment_service.bulk_assign_users_to_project(session=, project=, users=[{"user_id","is_project_admin"}...], project_name=, actor=request.state.user, action=f"{method} {path}")`, then `session.commit()` (router owns the commit). Builds `BulkAssignmentResponse(message=f"Bulk assignment completed: N users processed", project_name, total, results=[BulkAssignmentResultItem(**r)])`. Actor is `request.state.user`.
- `src/codemie/service/project/project_assignment_service.py:519` — `ProjectAssignmentService.bulk_assign_users_to_project(session, project, users, project_name, actor, action) -> list[dict]` (static). Validation phase (no writes): `_reject_if_personal_project(project, actor, action)`; duplicate user_ids -> 400 "Duplicate user IDs in request"; `_validate_user_id_format` (UUID, skipped when ENV=local); `user_repository.get_existing_user_ids` -> 404 "One or more users not found"; `user_project_repository.get_by_users_and_project(session, user_ids, project_name)` -> dict user_id->UserProject. Execution: per user, existing -> sets `is_project_admin`, `update_date`, `session.add`, action "updated", event USER_PROJECT_ROLE_UPDATED; new -> `UserProject(...)` built directly (NOT via add_project), `session.add`, action "assigned", `_sync_project_budget_member_added(session, project_name, user_id, actor.id)`, event USER_PROJECT_ASSIGNED. Each user gets `activity_event_repository.insert(ActivityEventCreate(... attributes={"project_name","is_project_admin"}), session)`. Ends with one `session.flush()`; no commit. Result dict: `{"user_id","action","is_project_admin"}`.
- Same service method is also referenced by `src/codemie/service/project/csv_import_service.py` (6 callers total listed); CSV import router (`import_users_from_csv`) also returns `BulkAssignmentResponse`. Signature/result changes must stay compatible with these.
- `src/codemie/repository/user_project_repository.py`:
  - `get_by_users_and_project(session, user_ids, project_name)` (~L489): single SELECT via `session.exec`, no flush/commit.
  - `get_default_for_user(session, user_id)` (L128): SELECT where `is_default`.
  - `set_default(session, user_id, project_name)` (L141): `_lock_default_changes` (SELECT user row `FOR UPDATE`), loads target via `get_by_user_and_project` (returns None if no membership, writes nothing), un-defaults previous default + `session.flush()` first (index ordering), sets target `is_default=True`, flush, `session.refresh(target)`. **Never commits** -> atomic with caller's transaction. Idempotent if already default. Requires the target row to exist in the DB (query) -> for new members the UserProject must be added and flushed before calling `set_default`.
  - `add_project(...)` (L83): creates row, flush + refresh; no `is_default` param.
  - `clear_default` (L179) same locking pattern.
- `src/codemie/service/user/user_access_service.py`: `set_default_project(user_id, project_name, actor)` (L144) delegates to `_change_default_project(user_id, project_name, actor, mutate, event)` (L165), which opens its OWN `get_session()`, checks user exists (404 "User not found"), runs `mutate`, **commits itself**, maps `IntegrityError` containing `_ONE_DEFAULT_INDEX = "uix_user_projects_one_default"` to 409 "Default project changed concurrently — please retry" (after `session.rollback()`; other IntegrityErrors re-raised), `StaleDataError/ObjectDeletedError` -> rollback + 404 "User does not have access to this project"; then `_invalidate_auth_cache(user_id)` (`authentication_service.invalidate_user_from_cache`) and logs. Because it owns session+commit, **it cannot be called per user inside the bulk transaction** without breaking atomicity; only the repository `set_default` is session-composable. The 409 mapping and auth-cache invalidation are inside this private helper, not reusable as-is.
- `src/codemie/rest_api/routers/user_management_router.py:355` — `PUT /{user_id}/projects/{project_name}/default` is guarded by `Depends(admin_or_maintainer_access_only)` plus `config.ENABLE_USER_MANAGEMENT` check; reference for guard usage.

### Architecture and Layers Affected
Router (`rest_api/routers/projects/membership.py`) -> Pydantic models (`rest_api/models/project.py`) -> Service (`service/project/project_assignment_service.py`) -> Repository (`repository/user_project_repository.py`). Possibly `service/user/user_access_service.py` if the 409 mapping / cache invalidation is shared. Security layer (`rest_api/security/*`) read-only for the admin check.

### Integration Points
- `_sync_project_budget_member_added` (budget provider coroutine runner) is called for new members within the loop; activity-event inserts in same session.
- Auth cache: `invalidate_user_from_cache(user_id)` must be called after commit for any user whose default changed (bulk handler currently does NOT invalidate cache at all; User.default_project is loaded at authenticate time).
- CSV import path shares service method.

### Patterns and Conventions
- Router opens `get_session()` and commits; services only flush (service-layer guide).
- Errors via `ExtendedHTTPException(code, message, details, help)`.
- Static methods on service class, singleton `project_assignment_service`; repositories are singletons.
- Admin/maintainer determination: `User.is_admin_or_maintainer` property -> `rest_api/security/permissions.is_admin_or_maintainer(user)` (`is_admin or is_maintainer`, bool-typed). `User.resolve_is_admin` forces is_admin=True for ENV=local, and when `is_maintainer` set. `admin_or_maintainer_access_only(request)` (authentication.py:217) is an async FastAPI dependency reading `request.state.user.is_admin_or_maintainer`; raises 403 `ACCESS_DENIED_MESSAGE` with `_ADMIN_OR_MAINTAINER_REQUIRED` details and `_ELEVATED_ACCESS_HELP` help. Because it is a route-level dependency (unconditional), it cannot be attached to the endpoint for the conditional `set_as_default=true` case; a body-conditional check must be done in the handler/service (reusing `user.is_admin_or_maintainer`, mirroring the 403 shape). Existing precedent: `ProjectService._get_project_for_update` uses `user.is_admin_or_maintainer` inline with 403.
- `_authorize_project_access` (`_common.py:47`): `_ensure_user_management_enabled()` (400), loads project (404 if missing/deleted), `Ability(user).can(Action.WRITE, project)` else 404 (hides existence). So non-write users get 404, project admins/owners pass.
- `resolve_default_project`/`resolve_membership_default` (`security/user.py:31,49`) are read-side effective-value derivations only (stored default, else personal project = email, else min name); not for assertions or writes.

---

## 3. Documentation Findings

### Guides and Architecture Docs
Guides present under `.ai-run/guides/` (architecture/service-layer-patterns.md, data/repository-patterns.md, testing/testing-patterns.md, testing/testing-api-patterns.md, testing/testing-service-patterns.md, development/error-handling.md, api/rest-api-patterns.md). Not read in depth; conventions confirmed from code. 15110 reference artifacts exist: `docs/superpowers/tasks/2026-09-23-epmcdme-15110-default-project-foundation/{spec,plan,technical-analysis,qa-report}.md`.

### Architectural Decisions
- Comments in `set_default`: flush ordering of old-default UPDATE before new-default UPDATE is required by the per-statement partial unique index.
- `_lock_default_changes` locks the user row `FOR UPDATE` to serialize set/clear per user.
- Fallback default is never persisted (EPMCDME-15738 comment in `resolve_default_project`).

### Derived Conventions
Concurrent default conflict -> 409 "Default project changed concurrently — please retry"; unrelated IntegrityError re-raised.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/user/test_user_access_service_default_project.py` — service default set/clear, not-member, unknown user, personal project, auth cache invalidation, IntegrityError->409, unrelated IntegrityError not mapped, StaleDataError->404.
- `tests/codemie/rest_api/routers/test_user_management_router_default_project.py` — router guard (admin_or_maintainer), 400 when user mgmt disabled, args passed to service.
- `tests/codemie/repository/test_user_project_repository_default.py` — repository `get_default_for_user`/set/clear.
- `tests/codemie/service/project/test_project_assignment_service.py` — bulk assign service (e.g. duplicate IDs, users not found, personal project).
- `tests/codemie/rest_api/routers/test_projects_router.py` — bulk assignment router tests (e.g. `test_bulk_assign_duplicate_ids`, `test_bulk_assign_users_not_found`).

### Testing Framework and Patterns
pytest (project policy in testing-patterns guide); mocks of session/repositories in service tests; FastAPI TestClient/dependency overrides in router tests. Repository default tests exist (check whether they use a real DB or mocks before choosing a persisted-is_default assertion style).

### Coverage Gaps
No tests for any `set_as_default` behavior (feature does not exist). `membership.py` handler is reported "no tests found within 3 caller hops" by the graph, though `test_projects_router.py` references it by route.

---

## 5. Configuration and Environment

### Environment Variables
- `config.ENABLE_USER_MANAGEMENT` — `_ensure_user_management_enabled()` returns 400 when off (in `_authorize_project_access`).
- `config.ENV` (`Environment.LOCAL`) — makes `User.is_admin` True and skips UUID format validation.
- `config.ADMIN_USER_ID`, `config.ADMIN_ROLE_NAME` — legacy admin resolution when user management disabled.

### Configuration Files
None needed; `is_default` column and partial unique index `uix_user_projects_one_default` already exist (per ticket).

### Feature Flags and Deployment Concerns
No migration, no new deps. No feature flag for this behavior found.

---

## 6. Risk Indicators

- Atomicity: repository `set_default`/`get_by_users_and_project` do not commit (flush only) so they compose with the router-owned transaction; `UserAccessService.set_default_project/_change_default_project` open their own session and commit, so they are NOT composable per user in bulk (`user_access_service.py:165`).
- 409 mapping for `uix_user_projects_one_default` lives only inside `_change_default_project`; in the bulk path IntegrityError would surface at flush/commit, in the service flush or in the router `session.commit()` (outside the service). Where the catch sits matters (rollback is implicit on `get_session` exit but unverified here).
- `set_default` takes a `FOR UPDATE` user-row lock per user and flushes per call; for up to 1000 users this is N lock/SELECT/flush round trips. Lock ordering across concurrent bulk calls (user order in request) could deadlock; no ordering exists today.
- New members are constructed with `UserProject(...)` + `session.add` (no flush until end); `set_default` re-queries the target, so rows need flush (autoflush is likely on in SQLModel sessions but unverified).
- Auth cache (`invalidate_user_from_cache`) is not called by current bulk path; default change needs post-commit invalidation, which must happen after the router commit.
- `admin_or_maintainer_access_only` is an unconditional async route dependency; conditional-on-body enforcement needs a different mechanism. Ordering vs `_authorize_project_access`: that dependency returns 404 for non-WRITE users before body-based 403 can run; project admins pass it, so 403 for them must be done in handler/service before any write.
- Response model: `BulkAssignmentResultItem.action` is `Literal["assigned","updated","removed"]`; `is_project_admin` Optional. Item reused by DELETE and CSV import. Adding an optional field (e.g. default flag) with a default keeps back-compat; `is_project_admin` for an existing member whose role is NOT changed must report the actual stored role, not the requested one (service currently echoes requested).
- Behavior change in service for existing members when `set_as_default=true` (skip role update) and the activity event: currently emits ROLE_UPDATED event with requested role; semantics under the new flag need a spec decision.
- Shared surface: service method also used by `csv_import_service`; new param must be defaulted.
- Speculative: reporting a "default set" signal in the result dict/model may require adding an optional field to `BulkAssignmentResultItem`.
- Speculative: a new service helper may be needed to flush new rows prior to `set_default`.

---

## 7. Summary for Complexity Assessment

The change touches four layers in a single vertical slice: request/response models (`rest_api/models/project.py`), the router handler (`membership.py`), `ProjectAssignmentService.bulk_assign_users_to_project`, and reuse of `UserProjectRepository.set_default`. Likely 3-4 source files plus new tests (service, router, possibly repository integration). No migration, config or dependency changes.

Technical novelty is low-to-moderate: the building blocks exist and are session-composable (repository `set_default` flushes without committing; bulk service flushes and the router commits). The nontrivial parts are the conditional platform-role check (existing guard is an unconditional dependency), duplicating no logic from `_change_default_project` (which owns its session, so its 409 mapping and cache invalidation cannot be reused directly), and correct per-user ordering/locking under a single transaction.

Test posture: the default-project foundation has solid service, router and repository tests to mirror; bulk assignment has service and router tests but nothing for default semantics. Key risks are atomicity/IntegrityError placement, auth-cache invalidation after commit, lock/flush cost across up to 1000 users, and result-item accuracy for existing members.

---

## 8. External References

None named by the task (the 15110 artifacts directory is in-repo: `docs/superpowers/tasks/2026-09-23-epmcdme-15110-default-project-foundation/`, not read in detail).
