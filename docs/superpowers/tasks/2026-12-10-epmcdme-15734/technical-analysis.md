# Technical Research

**Task**: project bulk add users error details
**Generated**: 2026-12-10
**Research path**: filesystem

---

## 1. Original Context

https://jiraeu.epam.com/browse/EPMCDME-15734

EPMCDME-15734 (sub-task of EPMCDME-18496 / parent story "Allow bulk adding users to a project through a multi-select user picker") — [Backend] Bulk add to a project: report every failing user. Labels: Horizon1 sdlc-factory-est-S sdlc-po-approved

Context
The project bulk-add action adds up to 1000 users to a project in one call with one role, all-or-nothing, and updates the role of users who are already members.
When it rejects a call, it reports one problem class only: a deactivated user is named by label in the message and wins over a missing user; a missing user is named only by id in the error details, with a fixed message. Mixed problems are never reported together.
Callers today: the Users-list bulk assignment, CSV import and provisioning. The new "Add User to Project" dialog (sibling story ui-bulk-add-dialog) needs every affected user and the reason to tell the administrator which selections to remove.
Permission (write access to the project, otherwise the project looks nonexistent), the identity-provider lock and the personal-project rule are already enforced and are not changed.

Story
As a client of the project bulk-add action (the project members dialog), I want a rejected bulk add to list every user that could not be added and why, so that the administrator can fix the whole selection in one pass.

Background
The members dialog lets an administrator add many users at once. When some were deleted or deactivated, the administrator today learns about one class of problem at a time, and deleted users are not named at all. Reporting all affected users with a reason in one response removes the retry loop.

Acceptance Criteria
AC1: Given a bulk add where some selected users do not exist and some are deactivated, when the action is rejected, then one response lists every affected user with its reason (does not exist, or deactivated), including each user's id and, where known, its name or email label.
AC2: Given a bulk add where all failures are of one kind (only missing, or only deactivated), when it is rejected, then the response lists all of them with that reason.
AC3: Given a rejected bulk add, then no user was added and no member's role was changed.
AC4: Given a rejected bulk add, when current callers read the response, then the error code and the message text they receive today are unchanged (the failure list is added alongside), so the Users-list assignment, CSV import and provisioning behave as before.
AC5: Given a bulk add where every selected user can be added, the success response and effects (roles, budget allocations, activity records) are unchanged.
AC6: Given duplicate users, more than 1000 users, or a malformed user id, it is rejected exactly as today and the new failure list is not required.
AC7: Given a caller without write access to the project, or membership managed by an identity provider, or a personal project, it is refused exactly as today and no failure list reveals which users exist.
Out of Scope: NG1 partial success (stays all-or-nothing); NG2 any change to single-user add; NG3 any web UI change; NG4 changing who may search for users.
Decisions: D1 When both missing and deactivated are present, return the code of the current precedence (deactivated first) with the full list in the details (keeps current callers unchanged, AC4). D2 The failure list only reveals the ids the caller sent, plus a label for users that exist (AC7).

---

## 2. Codebase Findings

### Existing Implementations

Purpose: tell the caller every user that blocks a bulk add, with reason.
- `src/codemie/service/project/project_assignment_service.py:443-516` `ProjectAssignmentService.bulk_assign_users_to_project` (static). Order of checks: personal-project rejection (`_reject_if_personal_project`, :247) -> duplicates 400 (:483-493) -> UUID format via `_validate_user_id_format` (:278, 400/422 per helper) -> existence check (:500) -> labels -> write phase. No DB writes occur before the existence check (validation phase only), so rejection leaves nothing changed (AC3 holds structurally).
  - Rules at :499-516: `get_existing_user_ids(active_only=True)`; `missing_ids = sorted(set(user_ids) - existing)`; if any, `get_deactivated_labels(session, missing_ids)`; if non-empty -> `ExtendedHTTPException(409, message="Users are deactivated: <labels joined by ', '>", details=f"Deactivated users: {list}" (str), help="Remove deactivated users ...")` and the missing ids in the same call are silently dropped; else `404, message="One or more users not found", details=f"Users not found: {missing_ids}" (str), help="Verify all user IDs and try again"`.
- `src/codemie/repository/user_repository.py:457` `get_existing_user_ids(session, ids, *, active_only)` returns a set of ids (single IN query).
- `user_repository.py:489` `get_deactivated_labels` returns sorted list of `email or id` strings only (no ids, no names); only caller is the bulk assign (:503). Query filters `not_(_ACTIVE)` on ids that exist.
- `user_repository.py:480` `get_display_labels` returns `{id: name or username or id}` for existing users (active or not); used at :518 after the check passes. Different label rule (name/username) from the deactivated one (email) - two label rules exist.
- `src/codemie/core/exceptions.py:44-74` `ExtendedHTTPException(code, message, details: str | dict, help, expected)`; the handler in `src/codemie/rest_api/main.py:1770-1798` serialises `{"error": {"message", "details", "help"}}` with `details` passed through as-is, so a dict is supported. Precedent for a dict details: `csv_import_service.py:99-103` (`details={"validation_errors": [...]}`, 422).
- Route: `src/codemie/rest_api/routers/projects/membership.py:154-199` `POST /projects/{projectName}/assignments` (`BulkAssignmentRequest`, 1..1000 users enforced by `max_length=1000` in `src/codemie/rest_api/models/project.py:326-333`). Auth via `_authorize_project_access` (404 for no write access) and `require_no_idp_lock`; wrapped in `_member_assignment_errors` (:51, only maps SQLAlchemyError to 500). Commits after the service returns.
- Write phase (:520-595), including `assign_users_as_default` (`service/project/default_project_assignment.py:47`) for `set_as_default`, and `_sync_project_budget_member_added`, runs only after the check passes.

Callers of `bulk_assign_users_to_project` (found by name):
- `membership.py:175` (Users-list/members dialog route).
- `src/codemie/service/project/csv_import_service.py:106` - passes through ExtendedHTTPException from the service; not caught.
- `src/codemie/service/provisioning_service.py:203` - promotes resolved admins; its ids come from a user lookup by email, so missing/deactivated paths are unlikely but not excluded (service accounts are filtered earlier, :189).

Other touched code: none beyond the above. `bulk_remove_users_from_project` (:598, uses `get_existing_user_ids` at :653) and `active_user.require_active_user` (`service/user/active_user.py:38`, single user 404/409) are siblings, outside scope (NG2).

### Decisions Already in the Code
- Precedence deactivated (409) over missing (404): `project_assignment_service.py:503-516`; no recorded reason found. `active_user.py:15-24` records the platform rule: deactivated = 409 "User is deactivated", unknown = 404 (EPMCDME-13928).
- Error body shape: `details` is a free-text string in the current bulk-add errors, dict elsewhere (csv 422). Convention for structured details: dict keyed by name (`validation_errors`).
- All-or-nothing: validation before writes, commit by router (`membership.py:184`).
- Data direction: deactivated lookup is run on `missing_ids` (users not active) and returns labels only; the task needs per-id reason plus label for each of deactivated and missing, in id-keyed form. Stored: `UserDB` has id, name, username, email, and an active flag (`_ACTIVE`).

### Task Statements Checked Against the Code
- "Deactivated wins over missing; missing named only by id with fixed message": holds (:503-516).
- "Deactivated named by label in the message": holds (message joins email-or-id labels).
- "up to 1000 users": holds (`models/project.py:332`).
- "updates role of existing members": holds (:540-547).
- "Callers: Users-list, CSV import, provisioning": holds (three callers above).
- AC4/D1 keep the current code and message: keeps the string `message` built at :506 and `details` str at :507/:513 in place; consumers: all three callers plus `tests/.../test_project_assignment_service.py` (:541-590, :763-774) and router tests. "Failure list added alongside" - the `details` field is currently a str that holds the same ids/labels; whether it stays a str is not specified (see Risks).
- AC7/D2: existence-revealing only for ids the caller sent: holds as the check runs after `_authorize_project_access`/idp lock/personal-project check (:480 precedes :500).
- AC6 "rejected exactly as today" for duplicates/malformed: holds, those checks precede the existence check.
- "Deleted users are not named at all": holds for the label (only ids in details).

### Consumers of Changed Contracts
- `details` str of 404/409 from bulk add: read by `tests/codemie/service/project/test_project_assignment_service.py:541-590,763-774`; router tests in `tests/codemie/rest_api/routers/test_projects_router.py` (32 matches on bulk/assignments/not found/deactivated/details; individual assertions not read). Web UI/other clients not in this repo (unverified).
- CSV import (`csv_import_service.py:106`) and provisioning (`provisioning_service.py:203`) propagate the exception unchanged to the HTTP handler; no code parses `details` there (none found).
- `get_deactivated_labels` has a single consumer (:503).
- Guides: no `.ai-run/guides` hit for the error strings.

### Architecture and Layers Affected
- Repository (`user_repository`), service (`ProjectAssignmentService`), exception serialisation (core/handler, unchanged API). Router needs no changes unless response docs.

### Integration Points
- `ProjectAssignmentService` <- router, `csv_import_service`, `provisioning_service`. Repo -> `UserDB`.

### Patterns and Conventions
- Static service methods, `ExtendedHTTPException` with message/details/help; repository bulk IN queries; tests mock `user_repository` in the service module (`mock_user_repo`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/api/provisioning-api.md` (all-or-nothing contract), `.ai-run/guides/api/endpoint-conventions.md`, `.ai-run/guides/development/error-handling.md`, `.ai-run/guides/data/repository-patterns.md` apply; not read in depth.

### Architectural Decisions
- EPMCDME-13928 comment in `service/user/active_user.py:15-24`.

### Derived Conventions
- Typed exceptions with dict `details` where structured.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/project/test_project_assignment_service.py`: success new users (:420), upsert (:467), duplicates (:514), not found (:541), deactivated message (:572), a 404 case in an env fixture (:763).
- `tests/codemie/rest_api/routers/test_projects_router.py`; `tests/codemie/rest_api/models/test_project_bulk_models.py`.

### Testing Framework and Patterns
- pytest, `unittest.mock` patching of `user_repository`, `activity_event_repository`.

### Coverage Gaps
- No test for mixed missing + deactivated; no repository test for `get_deactivated_labels` found by name; CSV/provisioning propagation of 404/409 not covered (not searched exhaustively).

---

## 5. Configuration and Environment

### Environment Variables
- None found related to this feature.

### Configuration Files
- None.

### Feature Flags and Deployment Concerns
- `set_as_default` request flag changes only the write phase, after validation.

---

## 6. Risk Indicators

- Existing mechanism kept in place: the str `message`/`details` of the 409/404 (AC4, D1) - see Task Statements; three callers and the unit tests depend on it.
- Speculative: `details` is a str today; adding a failure list alongside while leaving `details` text unchanged versus turning it into a dict is a contract choice - spec must settle where the list lives (AC4 says code and message only).
- Two label rules (email for deactivated, name/username in `get_display_labels`) - AC1 says "name or email label"; which one is a spec decision.
- `get_deactivated_labels` returns no ids; mapping labels back to ids is not possible with current return.
- Speculative: AC7 - lists must only include ids from the request; existing flow already orders checks after authz.
- Tests asserting `details` equality will be affected if its type changes.
- Concurrent deactivation between check and write is not addressed by current code (no lock before the check in the flag-off path).

---

## 7. Summary for Complexity Assessment

Single layer cluster: one service method (`bulk_assign_users_to_project`, :499-516) and one repository helper (`user_repository.py:489`) carry the whole rejection logic; the router, CSV import and provisioning pass the exception through. The change surface is about two source files plus tests, no schema, config or flag.

Technical novelty is low: dict `details` already has a precedent (`csv_import_service.py:99`) and the handler passes it through. The one design point is how to keep the current 404/409 code, message and (possibly) str details while adding the list (AC4, D1).

Test posture: good unit coverage for each single-class failure; mixed-class and label-with-id behaviours are untested. Key risks: contract compatibility for three callers and unseen external clients, and label rule choice.

---

## 8. External References

None named by the task (the Jira URL is the ticket itself; not fetched).
