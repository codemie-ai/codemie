# Bulk add reports every failing user (EPMCDME-15734) Implementation Plan

**Goal:** a rejected `bulk_assign_users_to_project` lists every non-active or missing user with a reason in `details`, with code and message unchanged.

**Work item:** sub-task EPMCDME-18496 (parent story EPMCDME-15734). Commit per task using the repository's existing convention, with EPMCDME-18496 in the message.

**Inputs:** spec.md, technical-analysis.md, arch-review plan notes. Decision AR-1 accepted: `details` stays a dict `{"failures": [...]}`.

**Commands (no `make`):** tests `poetry run pytest <path>`; lint `poetry run ruff check src tests` and `poetry run ruff format --check src tests`. Do not run codemie-test-harness.

**Negative-constraint pass:** NG1 partial success, NG2 single-user add, NG3 UI, NG4 user search, no `bulk_remove` change, no change to codes or message text, no list on authz/IdP/personal/duplicate/count/format rejections. Honored by Task 3 (the list is built only at the existing check, after those rejections; message strings kept) and Task 4 (log line only, response body untouched). No task touches the others.

## Task 1: Repository lookup for non-active users

**Files:** `src/codemie/repository/user_repository.py:489-497`, the existing user repository test file under `tests/codemie/repository/`.

Replace `get_deactivated_labels` (single consumer, AR-3) with `get_inactive_users(session, user_ids) -> dict[str, tuple[str | None, str | None]]`. One query selecting `UserDB.id, name, email` where id is in `user_ids` and `not_(_ACTIVE)`; maps id to `(name, email)`. Empty input returns `{}`. Ids of users that do not exist or are active are absent.

- Test-first: yes — repository test with one active user, one deactivated user and one unknown id expects only the deactivated id with its name and email; an empty list expects `{}`.

## Task 2: Shared failure-list builder

**Files:** new `src/codemie/service/user/user_failures.py`, new `tests/codemie/service/user/test_user_failures.py`.

New symbols:

```python
class UserFailureReason(StrEnum):
    NOT_FOUND = "not_found"
    DEACTIVATED = "deactivated"

def classify_unavailable_users(session, user_ids: list[str]) -> tuple[list[dict], list[str]]:
    """Return (failures, deactivated_message_labels)."""
```

One call to `user_repository.get_inactive_users`. `failures` has one entry `{"user_id", "reason", "label"}` per input id, sorted by `user_id`: ids found are `DEACTIVATED` with label = name, else email, else `None` (the single label rule; username deliberately not used, no fourth rule); ids not found are `NOT_FOUND` with label `None`. `deactivated_message_labels` is the sorted `email or id` list the 409 message uses today, derived from the same lookup so "who is deactivated" has one home. Only the ids passed in appear (D2). No HTTP concerns, so bulk remove and single-user add can reuse it later.

- Test-first: yes — mocked repository returns users with (name set), (name empty, email set), (both empty), plus one missing id; expects sorted entries with the right reasons and labels, `reason` values equal to `"deactivated"` / `"not_found"`, and message labels as sorted email-or-id.

## Task 3: Wire the builder into bulk assign and update existing tests

**Files:** `src/codemie/service/project/project_assignment_service.py:499-516`, `tests/codemie/service/project/test_project_assignment_service.py:541-590,763-774`.

In the `if missing_ids:` block call `classify_unavailable_users(session, missing_ids)` once. If `deactivated_message_labels` is non-empty raise the 409 with message `Users are deactivated: <labels joined by ", ">` as today; otherwise the 404 with its unchanged message. Both use `details={"failures": failures}` and keep `help`. Checks before `:499` and the write phase after `:517` are not edited; router, CSV import and provisioning are untouched.

Update existing tests: replace the `get_deactivated_labels` mocks (`:554,:576,:763`) with `get_inactive_users`, and string `details` assertions with the dict. Router tests in `test_projects_router.py` do not assert these `details` strings (grep found none), so they need no edit.

- Test-first: yes — mixed missing plus deactivated expects 409, the unchanged message naming only deactivated labels, and `details["failures"]` with both reasons sorted by id; only-missing expects 404 with all `not_found`; only-deactivated expects 409 with all `deactivated`; a rejected call performs no write (AC3); duplicates, malformed id and over-1000 requests still raise as before without `failures` (AC6).

## Task 4: Keep the failure list out of the warning log

**Files:** `src/codemie/rest_api/main.py:1794-1795`, and a test beside the existing handler tests (locate with `Grep extended_http_exception_handler` under `tests`).

The handler logs `exc.details` in full, which would now put up to 1000 names and emails in the log. Add a small private function that renders details for logging: a dict with a `failures` list logs as `{"failures": <count>}`; anything else renders as today. The JSON response body is unchanged.

- Test-first: yes — pass `ExtendedHTTPException(409, ..., details={"failures": [{"user_id": "u1", "reason": "deactivated", "label": "a@b.c"}]})` through the handler; assert the response body holds the full list and the captured warning does not contain `a@b.c`.
