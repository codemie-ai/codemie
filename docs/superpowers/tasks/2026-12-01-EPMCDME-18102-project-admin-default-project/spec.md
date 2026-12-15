# EPMCDME-18102 Backend: project administrators set a project as the default of one or several members - Spec

Repository: `codemie` only. No schema change. Size M (18/36).

## Goal

A project administrator can make the project they administer the default project of 1-100 of its members in one all-or-nothing request, without User Management access. The platform default endpoint stays as is.

## Behavior

- New route `POST /v1/projects/{projectName}/assignments/default` next to the other project-scoped member routes (`src/codemie/rest_api/routers/projects/membership.py`, template: bulk removal at `:252`). Body: `user_ids` (1-100). The only project is the path one, so no other project can be named (story AC3). A single member is a list of one (story D5). The route only maps the request and the response; all policy lives in the service method below.
- Authorization reuses `_authorize_project_access` (`routers/projects/_common.py:46`, `Ability WRITE`): non-administrators, missing and deleted projects all get the same 404 "Project not found" (story AC5). The allowed callers are exactly those the member routes already allow, which includes the project creator; no new escalation (story D1). `Application.is_managed_by` and `is_application_admin` are not used.
- No `require_no_idp_lock`: accepted in IDP-managed mode, like the platform default route (`user_management_router.py:396`) (story D2).
- One new async method on `ProjectAssignmentService` owns the gate, the write and the count. Checks run after authorization, before any write, in this order: budget management enabled (else 403, via `ensure_budget_management_enabled`); project not personal (`Application.ProjectType.PERSONAL`, else 400); project has an active budget assignment, meaning `project_budget_assignment_repository.get_active_for_project` (async, `project_budget_repository.py:157`) returns a non-empty result (else 400; matches the story's definition). Any exception from this read rejects the request: the gate fails closed. The fail-open bridge `_run_budget_provider_coro` must not be used. No timeout is added to the read.
- Request validation (story AC7, D4): empty list or more than 100 ids -> 422 through the request model; duplicate ids -> 400 and malformed ids -> 400, as in `bulk_remove_users_from_project` (`project_assignment_service.py:585`). Then, for every listed user, `require_active_user` (404 unknown, 409 deactivated, as on the single-user path, `user_access_service.py:154`) and a membership check in the path project (404 when not a member; same message for unknown and non-member, no ids). Any failure rejects the whole request and nothing changes (story AC4, D3).
- Write: the sync write runs in a worker thread (`asyncio.to_thread`, precedent `crud.py:345`) in one session and one transaction. Validate all users first, sort `user_ids` ascending, then call the existing `UserProjectRepository.set_default` per user (it takes its own per-user lock and handles the unique-index ordering, `user_project_repository.py:141`). One commit at the end. Any failure, including a `None` result from `set_default`, rolls back everything. A unique-index violation returns 409 like the single-user path (`user_access_service.py:160-164`); stale or deleted rows map as there. No member stays changed (story AC10). No new repository method; `UserProjectRepository.set_default` and `UserAccessService.set_default_project` are not modified.
- Every listed user is handled like the single-user path, including members who already have this project as default: counted in `updated`, cache invalidated after commit, log line emitted.
- After commit only: invalidate the auth cache for each listed user (`invalidate_user_from_cache`), so the next sign-in or request sees the new default (story AC8). A cache invalidation failure behaves as on the single-user path; no new handling. Other replicas see the change within `AUTH_TOKEN_CACHE_TTL` (30 s by default, configurable).
- Response: `{ "project": <name>, "updated": <count> }`, new models next to `BulkAssignmentRequest` in `rest_api/models/project.py`.
- Audit (story AC8): one `default_project_set` log line per listed user, in the same format as the platform path (`user_access_service.py:170-171`), after commit. No activity event and no `UserManagementEvent` change.
- The project's budget allocation is not read for change or written (story AC8 first clause).

## Acceptance criteria

- AC1: administrator of a project with an assigned budget sets it as the default of one member; previous default replaced; the member has exactly one default (story AC1).
- AC2: same for 1-100 members; response states how many were updated, counting members who already had it as default (story AC2).
- AC3: the request can name only the path project (story AC3).
- AC4: any listed user who is not a member, not an existing user, or deactivated rejects the whole request; no default changes (story AC4).
- AC5: a requester who does not administer the project gets the same 404 whether the project or the member exists or not; no default changes (story AC5).
- AC6: no active budget assignment (400), budget management off (403), or personal project (400) rejects the request; also rejected when the budget read raises; no default changes (story AC6).
- AC7: 0 or more than 100 users rejects the request; no default changes (story AC7).
- AC8: budget allocation unchanged; each listed user's auth cache invalidated after commit; one `default_project_set` log line per listed user (story AC8).
- AC9: platform default endpoint and its tests (`test_user_management_router_default_project.py:74-85`) pass unchanged, project administrators still refused there (story AC9).
- AC10: concurrent requests on one member leave one default; a rejected request leaves no member changed (story AC10).

## Non-goals

- No user interface (story NG1).
- No clearing of a default by a project administrator (story NG2).
- No change, assignment or reallocation of the project's budget (story NG3).
- No change to the platform default endpoint, `UserAccessService.set_default_project`, or `UserProjectRepository.set_default` (story NG4).
- No reporting of a member's current default (story NG5).
- No schema change or migration.
- No activity event and no new `UserManagementEvent` member.
- No lock on the project row, no timeout on the budget read or lock wait, and no re-check of the budget after the write starts.

## Decisions

- D1: project administrator = whoever passes `_authorize_project_access` (includes the project creator, same set as the member routes) over `is_managed_by` / `is_application_admin`, because member routes already use it and it hides existence (story D1).
- D2: IDP-managed mode accepts the request, no `require_no_idp_lock` (story D2) - user.
- D3: whole-request rejection on any invalid member (story D3).
- D4: maximum 100 members per request (story D4).
- D5: a single member is a list of one (story D5).
- Audit = `default_project_set` log line per listed user over an activity event, same as the platform path - user, answers AR-1.
- Accepted deviation: the sibling project membership methods in `project_assignment_service` emit `UserManagementEvent` events, but this route does not. Default-project changes are log-only on the platform path and `ACTIVITY_EVENTS_ENABLED` is off by default (`False` in `config.py`), so the route follows the default-project precedent.
- Write = sorted user ids and the existing `UserProjectRepository.set_default` per user in one transaction over a new multi-user repository method or a shared helper - user, answers AR-3.
- Budget gate, personal-project check and write live in an async `ProjectAssignmentService` method over the route - user, answers AR-2.
- No timeout on the budget read or lock wait, same as the single-user path; any exception from the budget read rejects - user, answers AR-4.
- Deactivated users: `require_active_user` on every listed user (404 unknown, 409 deactivated), whole request rejected on any failure, over skipping them - user.
- Members already on this project as default are handled like the rest (counted, cache invalidated, logged) over being skipped - user.
- No active budget assignment returns 400 - user.
- Personal project returns 400, the same as no active budget assignment, over 403: both are unmet project preconditions of this endpoint. The 403 in `project_budget_service.py:338` belongs to budget creation, a different operation.
- Cache invalidation failure handled as on the single-user path, no new handling - user.
- New route `POST /projects/{projectName}/assignments/default` over a platform-style `/v1/admin/...` route, because authorization is project-scoped.
- "Assigned budget" = active assignment row (`get_active_for_project`) over also requiring a non-deleted budget, because the story defines it as the active assignment.
- Budget gate fails closed over the fail-open bridge used for share refresh, because it guards a write.
- Budget gate runs after authorization over before it, so unauthorized callers learn nothing from its errors.
- Concurrency conflicts return 409 with full rollback, over retry.

## Open risks

Accepted:

- A project whose assignment exists but whose budget row is soft-deleted passes the gate here but shows no budget in the project list.
- The budget is checked before the write transaction; a budget removed in between does not stop a request already past the gate.
- Lock wait is unbounded (no `lock_timeout`, no timeout on the budget read): a slow database or a held member lock makes the request wait, as on the single-user path.
- Deviation from the sibling project membership routes: no `UserManagementEvent` is emitted for a default-project change here (see Decisions).
