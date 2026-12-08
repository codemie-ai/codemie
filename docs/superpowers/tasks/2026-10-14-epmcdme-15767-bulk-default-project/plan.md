# Bulk Assignment Set-As-Default Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `POST /v1/projects/{projectName}/assignments` accepts optional `set_as_default`, which atomically persists the target project as each user's default (admin/maintainer only).

**Architecture:** Router (403 gate, commit wrapper, post-commit cache invalidation) -> `ProjectAssignmentService.bulk_assign_users_to_project` (pre-lock users, membership writes, then `user_project_repository.set_default` per user in sorted order) -> one shared 409 mapping helper in a neutral module, also used by `_change_default_project`.

**Tech Stack:** FastAPI, SQLModel (sync `Session`), pytest with `MagicMock`/`@patch` (existing style in `tests/codemie/service/project/test_project_assignment_service.py` and `tests/codemie/rest_api/routers/test_projects_router.py`).

**Spec:** `docs/superpowers/tasks/2026-10-14-epmcdme-15767-bulk-default-project/spec.md`

## Global Constraints

- Strict TDD: in every `Test-first: yes` task, run the new tests and show them RED (expected failure text given) BEFORE writing implementation, then GREEN.
- Tests assert persisted `UserProject.is_default` on the row objects (and `set_default` call args), never `resolve_default_project`.
- No migration, no new dependency, backend only. No whole-suite gates, manual or browser verification tasks (owned by the pipeline).
- Reuse `UserProjectRepository.set_default` (flush only, never commits); do not call `UserAccessService.set_default_project` (owns its own session and commit).
- `set_as_default` defaults to `False` at every layer so `csv_import_service` and other callers are unchanged. No new `action` literal, no new activity event type.
- Commit per task using the repository's existing convention (ticket prefix `EPMCDME-15767:`).
- Known gap: all existing repository default tests (`tests/codemie/repository/test_user_project_repository_default.py`) are MagicMock-based; there is no DB-backed repository test harness for `user_projects`, and the index itself was verified against live Postgres in 15110. Criteria 4, 5, 7 are therefore covered at service level with row objects and a swap-mimicking fake `set_default`; real-DB enforcement of the swap/idempotency stays a documented gap (not added here to avoid introducing a new harness).
- Negative-constraint pass: project admin/owner never writes with the flag (Task 5); `is_default` not written when flag off (Task 3); existing-member role not mutated when flag on (Task 3); no commit inside service/repository (Tasks 3-4); personal project still rejected (Task 3); no change to `_change_default_project` behavior (Task 2); no CSV/removal/single-add changes (Task 1 default value).

---

### Task 1: Models - request flag and result field

**Files:**
- Modify: `src/codemie/rest_api/models/project.py` (`BulkAssignmentRequest`, `BulkAssignmentResultItem`)
- Test: `tests/codemie/rest_api/models/test_project_bulk_models.py` (new)

**Interfaces:**
- Produces: `BulkAssignmentRequest.set_as_default: bool = False`; `BulkAssignmentResultItem.is_default: bool = False`.

**Test-first: yes - `BulkAssignmentRequest(users=[...]).set_as_default is False`, `set_as_default=True` parses, and `BulkAssignmentResultItem(user_id=..., action="assigned").is_default is False` fail with AttributeError/validation error because the fields do not exist.**

- [ ] **Step 1:** Write the three model tests (default false, explicit true, result item default false).
- [ ] **Step 2:** Run `poetry run pytest tests/codemie/rest_api/models/test_project_bulk_models.py -v`. Expected RED: `AttributeError: 'BulkAssignmentRequest' object has no attribute 'set_as_default'`.
- [ ] **Step 3:** Add both optional fields with the defaults above.
- [ ] **Step 4:** Re-run; expected GREEN. Commit.

---

### Task 2: Shared 409 mapping helper (neutral module)

**Files:**
- Create: `src/codemie/core/default_project_conflict.py` (imports only `codemie.core.exceptions`; importing from `user_access_service` would load the `codemie.service.user` package `__init__` and its many imports, and `project_assignment_service`/`membership.py` should not depend on that package for this)
- Modify: `src/codemie/service/user/user_access_service.py:165-188` (`_change_default_project`, `_ONE_DEFAULT_INDEX`) to call the helper
- Test: `tests/codemie/core/test_default_project_conflict.py` (new); the existing `tests/codemie/service/user/test_user_access_service_default_project.py` must pass unchanged

**Interfaces:**
- Produces: `map_default_conflict(session, exc: DBAPIError) -> None`. It does `session.rollback()` and raises `ExtendedHTTPException(409, "Default project changed concurrently — please retry")` when (a) `str(exc)` contains `uix_user_projects_one_default`, or (b) deadlock: `getattr(exc.orig, "pgcode", None) == "40P01"` (psycopg2) or `getattr(exc.orig, "sqlstate", None) == "40P01"` (psycopg3). Both are supported because `pyproject.toml` ships `psycopg2-binary` (L66) and `psycopg` 3.x (L131), and the sync driver is chosen by DSN (only `asyncpg` is rewritten in `clients/postgres.py:99`). Never match message text for deadlocks. Otherwise returns without raising (caller re-raises the original).
- `_change_default_project` calls it in its IntegrityError branch with unchanged behavior.

**Test-first: yes - `map_default_conflict` raises 409 for an IntegrityError mentioning `uix_user_projects_one_default`; raises 409 for a `DBAPIError` whose `orig` is an object carrying `pgcode="40P01"`, and for another carrying `sqlstate="40P01"` (attribute-bearing fakes, message text deliberately unrelated); rolls back; returns without raising for an unrelated IntegrityError and for `orig.pgcode="23505"` on another constraint; fails with ModuleNotFoundError because the module does not exist.**

- [ ] **Step 1:** Add `TestMapDefaultConflict` with the cases above (assert `session.rollback` called for 409 cases, not otherwise).
- [ ] **Step 2:** Run the file; expected RED: `ModuleNotFoundError: No module named 'codemie.core.default_project_conflict'`.
- [ ] **Step 3:** Create the module, moving the index-name constant and message out of `_change_default_project`; call it from the old path. Verify no import cycle: in fresh interpreters, `import codemie.core.default_project_conflict`, then import `user_access_service`, `project_assignment_service` and `routers.projects.membership` each succeed.
- [ ] **Step 4:** Run the new file plus the existing default-project service tests; expected GREEN. Commit.

---

### Task 3: Service - flag-on flow, request-order results, flag-off parity

**Files:**
- Modify: `src/codemie/service/project/project_assignment_service.py:519` (`bulk_assign_users_to_project`, execution phase only)
- Modify: `src/codemie/repository/user_project_repository.py` (add `lock_users_for_update`, near `_lock_default_changes`)
- Test: `tests/codemie/service/project/test_project_assignment_service.py` (extend, new class `TestBulkAssignSetAsDefault`); `tests/codemie/repository/test_user_project_repository_default.py` (extend)

**Interfaces:**
- Consumes: `user_project_repository.set_default` (existing); Task 1 models.
- Produces: `bulk_assign_users_to_project(..., set_as_default: bool = False)`; result dicts gain `"is_default"`. New `user_project_repository.lock_users_for_update(session, user_ids: list[str]) -> list[str]`: one `SELECT users.id ... ORDER BY users.id FOR UPDATE` (ids sorted ascending), returns the locked ids.

Flag-on algorithm (after the unchanged validation phase): call `lock_users_for_update` first; loop users in request order -> existing member: skip role/`update_date` mutation and ROLE_UPDATED event, result `action="updated"`, `is_project_admin` = stored role, `is_default=True`; new member: `UserProject` + ASSIGNED event + budget sync as today, result `action="assigned"`, requested role, `is_default=True`; then one `session.flush()`, then `set_default` for `sorted(user_ids)`. Results stay in request order. Flag off: loop untouched, `is_default=False`, neither lock nor `set_default` called. Failure handling for this branch is Task 4.

**Test-first: yes - with unsorted ids ["u-3","u-1","u-2"] and flag on, results are in request order while `lock_users_for_update` is called before any `session.add` and `set_default` is called in order u-1,u-2,u-3; fails with TypeError (unexpected kwarg `set_as_default`).**

- [ ] **Step 1:** Write failing service tests using real `UserProject` objects (persisted-flag assertions on row objects, with `set_default` mocked via side_effect to flip `is_default` on them):
  - new users flag on: rows created with requested role and `is_default` True; result `assigned`/`is_default=True`.
  - existing member flag on: stored `is_project_admin` unchanged (requested differs), no ROLE_UPDATED event, result reports stored role, `is_default=True`, no new row added.
  - user with another default: previous row (separate object) ends `is_default=False`, still present, exactly one True per user (fake `set_default` mimics swap).
  - idempotent repeat: second call with all members existing/default yields same row states, no new rows added, results `updated`/`is_default=True`.
  - mixed batch (new, existing, already default): each item has its own action/role/is_default.
  - request-order results with unsorted ids; lock-before-write ordering (shared `MagicMock` manager, assert `mock_calls` order); `set_default` sorted order.
  - flag off: `is_default` False in results, no `lock_users_for_update`, no `set_default`, existing member role updated (parity), new row `is_default` False.
  - validation failure (duplicate ids, user not found) and personal project (with and without flag): no lock, no `set_default`, no `session.add`.
- [ ] **Step 2:** Add repository tests for `lock_users_for_update`: with unsorted input ids, compile the executed statement (`postgresql.dialect()`) and assert the SQL contains `ORDER BY` and `FOR UPDATE`; returns the ids the session yields.
- [ ] **Step 3:** Run both files. Expected RED: `TypeError: bulk_assign_users_to_project() got an unexpected keyword argument 'set_as_default'` and `AttributeError ... 'lock_users_for_update'`.
- [ ] **Step 4:** Implement the repository lock method and the service flag-on branch (private helper for the flag-on loop rather than growing the existing one).
- [ ] **Step 5:** Run both files plus the pre-existing bulk assign tests; expected GREEN. Commit.

---

### Task 4: Service - conflict, deadlock, stale membership and atomic rollback

**Files:**
- Modify: `src/codemie/service/project/project_assignment_service.py` (flag-on branch: wrap lock, flush and `set_default` calls)
- Test: `tests/codemie/service/project/test_project_assignment_service.py` (extend, class `TestBulkAssignSetAsDefaultFailures`)

**Interfaces:**
- Consumes: `map_default_conflict` (Task 2, from `codemie.core.default_project_conflict`); `lock_users_for_update` return value (Task 3).
- Produces, in the flag-on branch only:
  - `IntegrityError`/`DBAPIError` from lock, flush or `set_default` goes to `map_default_conflict(session, exc)` (409 on index violation or SQLSTATE 40P01); otherwise re-raised unchanged.
  - `set_default` returning `None` (membership vanished: the `existing_assignments` snapshot can be stale and the removal path does not lock user rows) -> `session.rollback()` and `ExtendedHTTPException(409, "Project membership changed concurrently - please retry")`; the user is never reported `is_default=True`. (Spec acceptance criterion: set_default None -> 409.)
  - If `lock_users_for_update` returns fewer ids than requested (user deleted after validation) -> `session.rollback()` and `ExtendedHTTPException(404, "One or more users not found")` (same text as the existing validation 404). (Spec acceptance criterion: fewer locked users -> 404.)
  - The service never calls `session.commit()`.

**Test-first: yes - `set_default` raising IntegrityError("... uix_user_projects_one_default ...") on the 2nd user yields ExtendedHTTPException code 409 and `session.rollback` called; fails because the raw IntegrityError propagates.**

- [ ] **Step 1:** Write failing tests:
  - unique-index IntegrityError from `set_default` on 2nd user -> 409 + rollback + `session.commit` never called.
  - deadlock `DBAPIError` whose `orig` carries `pgcode="40P01"` (message unrelated) raised from `lock_users_for_update` -> 409 retry, no `session.add` happened.
  - unrelated IntegrityError from the flush -> original IntegrityError re-raised, not 409.
  - `set_default` returns `None` for one user -> rollback + 409 "membership changed concurrently"; no result list returned (nothing reports `is_default=True`).
  - `lock_users_for_update` returns fewer ids than requested -> rollback + 404, no `session.add`, no `set_default`.
  - atomic rollback: failure mid-batch (2nd `set_default` raises) -> `session.commit` not called, rollback called; a fake session recording added rows shows the service never commits them.
- [ ] **Step 2:** Run the class. Expected RED: `sqlalchemy.exc.IntegrityError` raised instead of `ExtendedHTTPException`; `None` case returns normally instead of raising.
- [ ] **Step 3:** Add the try/except and the two guards around the flag-on lock/flush/`set_default` section only (flag-off path untouched).
- [ ] **Step 4:** Re-run the class and the whole file; expected GREEN. Commit.

---

### Task 5: Router - 403 gate, commit wrapper, post-commit cache invalidation

**Files:**
- Modify: `src/codemie/rest_api/security/authentication.py` (add public `require_admin_or_maintainer(user) -> None`, refactoring `admin_or_maintainer_access_only` at L217 to call it; the private `_ADMIN_OR_MAINTAINER_REQUIRED` / `_ELEVATED_ACCESS_HELP` constants stay private)
- Modify: `src/codemie/rest_api/routers/projects/membership.py:116` (`bulk_assign_users_to_project` handler)
- Test: `tests/codemie/rest_api/routers/test_projects_router.py` (extend, class `TestBulkAssignSetAsDefaultRouter`); `require_admin_or_maintainer` cases added to the existing authentication tests (403 for non-privileged, no raise for admin and maintainer, existing `admin_or_maintainer_access_only` tests unchanged)

**Interfaces:**
- Consumes: service flag (Task 3), `map_default_conflict` (Task 2), `authentication_service.invalidate_user_from_cache`.
- Produces: handler order (after the `_authorize_project_access` dependency): if `payload.set_as_default`, call `require_admin_or_maintainer(request.state.user)` before `get_session()` is opened. Then pass `set_as_default` to the service; wrap `session.commit()` so `IntegrityError`/`DBAPIError` goes through `map_default_conflict`; after a successful commit, call `invalidate_user_from_cache(user_id)` for each result with `is_default=True`, catching and logging (not raising) invalidation errors. Response items include `is_default`.

**Test-first: yes - project admin (is_admin_or_maintainer False) posting `set_as_default=true` gets 403 and the service mock and `get_session` are never called; fails because the handler currently ignores the flag and returns 200.**

- [ ] **Step 1:** Write failing tests:
  - project admin/owner with flag true -> 403, zero service calls, zero `session.add`/commit; same user without the flag -> success (service called with `set_as_default=False`).
  - platform admin and maintainer with flag true -> service called with `set_as_default=True`.
  - commit raising unique-index IntegrityError -> 409 and no cache invalidation; commit raising a `DBAPIError` with `orig.pgcode="40P01"` -> 409.
  - success -> `invalidate_user_from_cache` called once per `is_default=True` item and only after `commit`; not called when flag off or on service failure; invalidation raising does not fail the response.
  - response compatibility: flag absent -> same fields plus `is_default=False` per item.
  - `require_admin_or_maintainer` unit cases (see Files).
- [ ] **Step 2:** Run the new tests. Expected RED: `assert 200 == 403` and `ImportError: cannot import name 'require_admin_or_maintainer'`.
- [ ] **Step 3:** Implement the helper and handler changes above.
- [ ] **Step 4:** Run the class, the authentication tests for `admin_or_maintainer_access_only`, and existing bulk assignment router tests (`-k bulk_assign`); expected GREEN. Commit.
