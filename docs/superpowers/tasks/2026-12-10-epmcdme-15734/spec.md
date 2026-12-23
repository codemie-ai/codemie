# EPMCDME-15734: Bulk add to a project reports every failing user

## Problem

`ProjectAssignmentService.bulk_assign_users_to_project` (`src/codemie/service/project/project_assignment_service.py:499-516`) rejects a call with one problem class only. If any user is deactivated, a 409 names those by label and silently drops the missing ids. Otherwise a 404 names the missing ids with a fixed message. The administrator in the "Add User to Project" dialog (sibling UI story) cannot see the whole problem and retries one class at a time.

## Behavior

When the existence check at `:499-516` finds at least one user that is not active, the service collects both classes in one pass and rejects with a single `ExtendedHTTPException`:

- Code and `message` follow today's precedence: if any user is deactivated, 409 with the current "Users are deactivated: <labels>" message built exactly as now (deactivated labels only); otherwise 404 "One or more users not found". `help` is unchanged. (D1, story AC4)
- `details` carries the full list as a dict: `{"failures": [{"user_id", "reason", "label"}]}`. This is the dict-details shape already used at `csv_import_service.py:99-103`; the handler (`rest_api/main.py:1770-1798`) passes it through unchanged.
  - `user_id`: the id the caller sent.
  - `reason`: `"not_found"` or `"deactivated"`.
  - `label`: present only for deactivated users (they exist); omitted/null for not_found.
  - Entries are sorted by `user_id`; every failing user appears exactly once. (story AC1, AC2)
- The list contains only ids from the request, plus labels of users that exist (D2). It is built after the authorization, IdP-lock, personal-project, duplicate, count and id-format checks, which stay untouched and ahead of it. (story AC6, AC7)
- The check precedes all writes, so a rejected call adds no user and changes no role (existing structure, `:520-595`). (story AC3)
- The success path and its effects are not touched. (story AC5)

The label rule for the list is one rule for every entry: user name if set, else email, else null. This differs from the email-or-id label inside the 409 message, which must not change.

## Implementation surface (constraints only)

- `src/codemie/repository/user_repository.py`: the existing `get_deactivated_labels` (`:489`) returns labels without ids, so the list cannot be built from it. Add or reshape a bulk lookup that returns, per non-active existing id, its name and email, in one query. `get_deactivated_labels` keeps its output for the message text (single consumer, `:503`).
- `ProjectAssignmentService.bulk_assign_users_to_project`: build the failure list from `missing_ids` and that lookup; ids not returned by the lookup are `not_found`.
- No router, CSV import, provisioning, schema, config or handler change. All three callers propagate the exception as today.

## Acceptance criteria

1. Mixed missing and deactivated users: one 409 response whose `details.failures` lists every affected user with reason, id and label where known. (story AC1)
2. Only missing: 404, all listed as `not_found`. Only deactivated: 409, all listed as `deactivated`. (story AC2)
3. Rejected call leaves membership and roles unchanged. (story AC3)
4. Error code and `message` text are identical to today for the same inputs; `details` now carries the failure list. (story AC4)
5. Success response and effects (roles, budget allocations, activity records) unchanged. (story AC5)
6. Duplicates, more than 1000 users and malformed ids are rejected exactly as today, without a failure list. (story AC6)
7. No write access (404), IdP-managed membership and personal project are refused exactly as today; no failure list is produced. (story AC7)
8. New tests: mixed case, each single class, label rule, ordering, and a repository test for the new lookup. Existing assertions on `details` strings (`tests/codemie/service/project/test_project_assignment_service.py:541-590,763-774` and router tests) are updated to the dict.

## Non-goals

- Partial success; the call stays all-or-nothing. (story NG1)
- Any change to single-user add (`service/user/active_user.py`). (story NG2)
- Any web UI change. (story NG3)
- Changing who may search for users. (story NG4)
- Changing `bulk_remove_users_from_project`, error codes, or message text.

## Decisions

- Failure list lives in `details` as a dict over a new top-level response field or a string, because D1 places it in details, the handler already passes dicts through, and no handler change is needed.
- Deactivated-first code precedence kept over a new code for mixed failures, so current callers behave as before (D1).
- Failure list reveals only request ids plus labels of existing users (D2).
- One label rule (name, else email, else null) in the list over reusing the message's email-or-id label, since AC1 says "name or email" and ids are already separate fields.
- `reason` values `not_found` and `deactivated` as stable machine-readable strings over free text, so the UI can group by reason.
- Failures sorted by id over request order, matching the sorted ids used today.
- Repository lookup reshaped by adding a helper, keeping `get_deactivated_labels` output, over changing it, so the message text stays byte-identical.

## Risks

- `details` changes from a string to a dict for the 404/409 of bulk add. Code and message are unchanged (AC4), but any external client parsing the `details` string, outside this repo and unverified, would break. In-repo callers do not parse it.
- Concurrent deactivation between check and write is not addressed, as today.
