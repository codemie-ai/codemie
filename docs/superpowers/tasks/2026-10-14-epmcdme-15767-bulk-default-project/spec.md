# EPMCDME-15767: Set Default Project on Bulk Assignment — Design Spec

Builds on EPMCDME-15109/15110 (default-project foundation, already in main). Backend only; codemie-ui and codemie-sdk are out of scope.

## Problem

Admins who bulk-add users to a project via `POST /v1/projects/{projectName}/assignments` must today follow up with one `PUT /users/{id}/projects/{name}/default` call per user, non-atomically. The ticket adds an optional flag so the same request can also make the target project each user's default, all-or-nothing.

## Scope

### In scope

1. `BulkAssignmentRequest` gains `set_as_default: bool = False`.
2. Flag false/absent: behavior identical to today, including role upsert for existing members. `is_default` is neither written nor changed.
3. Flag true:
   - Platform administrators and maintainers only (`User.is_admin_or_maintainer`). Anyone else, including project admins/owners who pass `_authorize_project_access`, gets 403 before any write. The check is separate from `_authorize_project_access`.
   - New member: membership created with the requested role and persisted `is_default=true`.
   - Existing member: role NOT changed; only `is_default=true` is persisted.
   - Another default already exists: the target replaces it; the previous membership row is untouched (only its flag flips). Index `uix_user_projects_one_default` is never violated.
   - Idempotent: a repeat request creates no duplicates and leaves the same default state.
   - The default must be one of the user's memberships (15109 invariant). This is enforced by explicit guards, not assumed: after the flush, `set_default` is called on an existing row, and if it returns None (membership vanished concurrently) the request is rolled back with 409 "Project membership changed concurrently - please retry", so such a user is never reported with `is_default=true`. If fewer user rows are locked than requested (a user was deleted concurrently), the request is rolled back with 404.
4. Atomic: all validation first, then all writes in the router-owned transaction. Any failure rolls back memberships and default flags.
5. Per-user result items report the outcome, including whether the default is set. Clients not sending the flag see an unchanged response shape plus one defaulted field.
6. Personal project is still rejected (existing `_reject_if_personal_project`, runs before any write).
7. Reuse `UserProjectRepository.set_default` (session-composable: flushes, never commits). No duplicated default logic.

### Non-goals

- No change to `UserAccessService.set_default_project` / `_change_default_project` behavior (only the shared 409 helper extraction).
- No UI, SDK, migration, new dependency, or new endpoint.
- No `set_as_default` on CSV import, bulk removal, or the single add-member endpoint.
- No change to `resolve_default_project` or the effective-default fallback; the fallback stays unpersisted.
- No new activity event type for default changes. Parity evidence: the single-user path `UserAccessService._change_default_project` (`user_access_service.py:165-188`) writes no activity event, only a `logger.info`; bulk does the same (log line, no event).
- No new `action` literal value; `BulkAssignmentResultItem.action` stays `assigned | updated | removed`.
- No change to budget-attribution behavior.

## Design

### Models (`rest_api/models/project.py`)

- `BulkAssignmentRequest.set_as_default: bool = False`.
- `BulkAssignmentResultItem.is_default: bool = False` (optional with default; DELETE and CSV import responses keep working and simply report `false`). Meaning (state-describing only): this project is the user's persisted default after this request, including idempotent retries. Always `false` when the flag is off.

### Router (`membership.py`)

Before opening the session, if `payload.set_as_default` and not `request.state.user.is_admin_or_maintainer`, raise `ExtendedHTTPException` 403 mirroring `admin_or_maintainer_access_only` (same message, details and help constants). Rationale: the existing dependency is unconditional and cannot be attached for a body-conditional case. Ordering consequence: `_authorize_project_access` still runs first, so users without WRITE on the project get 404 as today; project admins reach the 403.

The router passes `set_as_default` to the service, commits as today, and then, after a successful commit, invalidates the auth cache for each user whose result item has `is_default=true` (`authentication_service.invalidate_user_from_cache`, as `_change_default_project` does). Invalidation after commit, never before, so a rolled-back request does not evict anything.

### Service (`project_assignment_service.py`)

`bulk_assign_users_to_project(..., set_as_default: bool = False)`; the default keeps `csv_import_service` and other callers unchanged.

- Validation phase unchanged. With the flag off, no extra reads beyond existing `get_by_users_and_project`.
- Flag off: the existing loop, byte-for-byte in behavior.
- Flag on:
  - Pre-lock: lock the target user rows (see Locking) before any membership write; if fewer rows are locked than requested, roll back and raise 404.
  - Re-read: after `lock_users_for_update`, existing memberships are re-read (`get_by_users_and_project`) so that new/existing classification reflects state under lock, not the pre-lock validation read.
  - Existing member: skip role mutation and the ROLE_UPDATED event (role unchanged). Result: `action="updated"`, `is_project_admin` = the ACTUAL stored role, `is_default=true`.
  - New member: build `UserProject` and emit ASSIGNED event and budget sync exactly as today. Result `action="assigned"`, requested role, `is_default=true`.
  - After the loop, one `session.flush()` so new rows exist; a unique violation on `uix_user_project` there maps to 409 "Project membership changed concurrently - please retry" with rollback. Then call `user_project_repository.set_default(session, user_id, project_name)` for each user in ascending `user_id` order. A None return rolls back and raises 409 with the same message.
  - The returned result list keeps the request order of `users`, independent of the sorted processing order of locks and `set_default`.
- Idempotent retry: members already exist, already default; `set_default` is a no-op. The retry reports `action="updated"`, `is_default=true` (state-describing, not change-describing).

### Concurrent conflict (409)

`set_default` flushes inside the service, so `IntegrityError` on `uix_user_projects_one_default` surfaces in the service's flush calls (and possibly at the router commit). The mapping lives in the service for set_default/flush errors and is wrapped around the router's `session.commit()` as well. Both use one shared helper that converts a violation of that index, or a Postgres deadlock, to 409 "Default project changed concurrently — please retry" after `session.rollback()`; other errors re-raise unchanged. A violation of `uix_user_project` (membership insert/flush) maps to 409 "Project membership changed concurrently - please retry" with rollback; other IntegrityErrors re-raise unchanged. Deadlock is detected by SQLSTATE `40P01` read from the driver exception: `exc.orig.pgcode` (psycopg2) or `exc.orig.sqlstate` (psycopg3); no message-text matching. To avoid duplication, extract the existing check from `_change_default_project` (`_ONE_DEFAULT_INDEX` test and message) into a small shared function used by both callers, with no behavior change in the old path.

### Locking

`user_projects.user_id` has an FK to `users.id` (`UserProject.user_id`, `models/user_management.py:68`; migration `299a10eb05a0`, ondelete CASCADE). Inserting a membership therefore takes `FOR KEY SHARE` on the user row, and the later `FOR UPDATE` in `set_default` is a lock upgrade. Two concurrent bulk calls can deadlock on that upgrade even when both process ids in sorted order, so sorting alone does NOT avoid deadlocks. The spec requires both:

1. With the flag on, before inserting or updating any membership, lock all target user rows `FOR UPDATE` in ascending `user_id` order (one ordered SELECT). `set_default` then re-takes locks it already holds. Concurrent bulk calls on overlapping users serialize on the first overlapping row.
2. Fallback: a deadlock (SQLSTATE `40P01`) is mapped to the same 409 "retry" (above).

Cost: one extra locking query plus N flush round trips (bounded by the existing 1000-user cap); accepted.

## Acceptance criteria

1. Flag absent or false: new members get `is_default=false`, existing members get role upsert, no `is_default` row is changed, and the response has the same fields and values as before (plus `is_default=false`).
2. Flag true, admin or maintainer, new users: rows created with the requested role and persisted `is_default=true`.
3. Flag true, existing member: role unchanged, persisted `is_default=true`, no duplicate row, and the result reports the actual stored role.
4. Flag true when the user has another default: the old membership row still exists with `is_default=false`; exactly one persisted default per user.
5. Repeating the same request yields the same persisted state and no duplicates.
6. Mixed batch (new, existing, already-default): each result item reports its own action, role and `is_default`.
7. Atomicity: a failure mid-batch (including at default-setting or commit) leaves no new memberships and no flag changes.
8. Project admin/owner (not platform admin/maintainer) with flag true: 403 and zero writes; the same user without the flag still succeeds.
9. Personal project rejected with and without the flag.
10. A unique-index conflict maps to 409; other IntegrityErrors are not mapped.
11. Auth cache is invalidated post-commit for users whose default was set, and not on failure.
12. Results keep the request order of `users`, even though locking and `set_default` run in sorted `user_id` order (required test with unsorted input ids).
13. A deadlock (SQLSTATE `40P01` via `orig.pgcode` / `orig.sqlstate`, no message matching) maps to 409 retry, and target user rows are locked in ascending order before any membership write (required tests).
14. Tests assert persisted `UserProject.is_default`, never `resolve_default_project`.
15. If `set_default` returns None for any user, the whole request is rolled back with 409 and the exact message "Project membership changed concurrently - please retry" (the test asserts the full message), and no user is reported with `is_default=true`.
16. If fewer user rows are locked than requested, the whole request is rolled back with 404 and nothing is written.
17. With the flag on, existing memberships are re-read AFTER `lock_users_for_update`; a unique violation on the membership insert/flush (`uix_user_project`) maps to 409 with the same message as criterion 15 and a rollback; other IntegrityErrors re-raise unchanged (required tests assert the full message and the re-raise).

## Testing approach (strict TDD, red first)

- Service tests (`test_project_assignment_service.py`): criteria 1-7, 9, 10, 12, 13, 15, 16, 17, including lock and `set_default` called in sorted order, called only with the flag on, and not called when validation fails.
- Router tests (`test_projects_router.py`): criteria 8, 11, response compatibility; 403 produces zero service calls.
- Shared helper: existing `_change_default_project` 409 tests must pass unchanged.
- Repository integration style (real DB if the existing default repository tests use one) for criteria 4 and 5 persisted assertions.

## Assumptions to confirm

- Existing member with flag on reports `action="updated"` (no new literal) and emits no activity event, because neither role nor membership changed; default changes are not audited as events (parity with the single-user path).
- `is_default` on a result item means "default is set to this project after the request", including idempotent retries (state-describing only).
- Deadlock handling is pre-lock plus 409 fallback (both), because the FK makes sorted `set_default` calls alone insufficient.
- Permission check in the router (before session), not the service, so CSV import and other service callers are unaffected.
- The flag has no effect on a request that fails validation; validation errors keep today's codes (400/404), and the 403 takes precedence over body validation errors beyond schema parsing.

## Risks

- Per-user lock/flush round trips on large batches; the pre-lock holds user-row locks for the whole transaction, so concurrent bulk calls on overlapping users serialize.
- Residual deadlock risk with other code paths that lock user rows in a different order; covered only by the 409 fallback.
- If an `IntegrityError` surfaces only at router commit, the router must wrap commit; the plan must cover this explicitly.
- Cache invalidation failure after a successful commit should be logged, not turned into a failed response.
