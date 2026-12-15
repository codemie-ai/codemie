# EPMCDME-18912 Cost Center Creator Name Implementation Plan

> **For agentic workers:** This is a verify-and-record plan. The implementation is committed in `c19f238d9a`, with one uncommitted change in `src/codemie/service/user/creator_names.py` and its tests. Stage 5 verifies each task against the code. Commit per task using the repository's existing convention.

**Goal:** Return a read-only `created_by_name` beside `created_by` on Cost Center list, detail and linked-project responses, resolved in one batched lookup and shared with Budgets.

**Architecture:** One shared resolver in `service/user/creator_names.py` (errors propagate) and a degrading wrapper (`lookup_creator_names`, own session, returns `{}` on failure). Budgets delegates to the resolver on its request session. Cost Center read handlers are async with sync DB work in `run_in_threadpool`.

**Tech Stack:** Python, FastAPI, SQLModel/SQLAlchemy (sync and async sessions), pytest.

**Spec:** `docs/superpowers/tasks/2026-12-10-epmcdme-18912-cost-center-creator-name/spec.md`

## Global Constraints

- Name rule: `user.name or user.username`; empty result gives no name. Raw `created_by` is never returned as a name.
- Lookup excludes soft-deleted users only (`deleted_at IS NULL`). Deactivated and external users resolve.
- Read access stays admin, maintainer or auditor. No new permission.
- Create and update responses carry `created_by_name=None`. Stored creator capture is unchanged.
- Out of scope: codemie-sdk model, frontend, create/update names.

## Review Focus

- Non-UUID `created_by` (legacy email) gives no name; test in Task 1 (DB-backed `aget_users_by_ids`).
- Lookup failure on a Cost Center read returns 200 with null names; test in Task 4.
- Budgets lookup failure propagates, not swallowed; test in Task 2.

---

### Task 1: Shared creator-name resolver

**Files:**
- Modify: `src/codemie/service/user/creator_names.py` (`creator_ids_to_resolve` :35, `resolve_creator_names` :40, `lookup_creator_names` :57; module docstring lines 17-19 must say "not soft-deleted", not "active user")
- Read only: `src/codemie/repository/user_repository.py:684-693`
- Test: `tests/codemie/service/user/test_creator_names.py`, `tests/codemie/repository/test_user_repository_crud.py`

**Interfaces:**
- Produces: `creator_ids_to_resolve(ids) -> set[str]` (drops None, empty, `"system"`); `resolve_creator_names(session, ids) -> dict[str, str]` (propagates errors); `lookup_creator_names(ids) -> dict[str, str]` (own async session, `{}` when no ids, `{}` and warning `creator_names_lookup_failed` on any failure).

- [ ] **Step 1: Write the failing tests**

Test-first: yes — `tests/codemie/service/user/test_creator_names.py`: `resolve_creator_names` raises when `aget_users_by_ids` raises; `lookup_creator_names` returns `{}` and logs `creator_names_lookup_failed` when `get_async_session` raises; name falls back to username when `name` is empty, including an email-form username; a deactivated user resolves; a non-UUID id is absent from the map.
Test-first: yes — `tests/codemie/repository/test_user_repository_crud.py` (PostgreSQL): `aget_users_by_ids` returns only the valid non-deleted row when the input holds a soft-deleted user, an email value and a valid UUID.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/codemie/service/user/test_creator_names.py tests/codemie/repository/test_user_repository_crud.py -k creator -v`
Expected: FAIL on the cases above before the change is in place (the uncommitted error-handling change is the one under test).

- [ ] **Step 3: Implement the resolver per the Interfaces block**

Keep the display rule at `creator_names.py:53-54` and the module docstring wording as specified in Files.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/codemie/service/user/test_creator_names.py tests/codemie/repository/test_user_repository_crud.py -v`
Expected: PASS

---

### Task 2: Budgets delegates to the shared resolver

**Files:**
- Modify: `src/codemie/service/budget/budget_service.py:348-354` (`BudgetService.resolve_creator_names`, deferred import of the shared resolver)
- Test: `tests/codemie/service/budget/test_budget_service.py`

**Interfaces:**
- Consumes: `resolve_creator_names(session, ids)` from Task 1.
- Produces: `BudgetService.resolve_creator_names(session, budgets) -> dict[str, str]`, same signature as before.

- [ ] **Step 1: Write the failing tests**

Test-first: yes — `test_budget_service.py`: `BudgetService.resolve_creator_names` passes the request session and the budgets' `created_by` ids to the shared resolver and returns its map; an exception from the resolver propagates to the caller (spec AC7).
Test-first: yes — a fresh-subprocess import test (in `test_budget_service.py`): importing `codemie.service.budget.budget_service` then `codemie.rest_api.routers.cost_centers` raises no circular-import error.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/codemie/service/budget/test_budget_service.py -k "creator or import" -v`
Expected: FAIL where the delegate or import order is not yet as specified.

- [ ] **Step 3: Implement the delegate**

Keep the deferred import inside the method body. Its comment must match what is measured: run `python -X importtime` with the deferral removed and record the result in the commit message body or ticket file, not in code.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/codemie/service/budget/test_budget_service.py -v`
Expected: PASS

---

### Task 3: Response models carry `created_by_name`

**Files:**
- Modify: `src/codemie/rest_api/models/cost_center.py:45` (`LinkedProjectResponse.created_by_name`), `:58` (`CostCenterResponse.created_by_name`). `CostCenterDetailResponse` (:63) inherits it.

**Interfaces:**
- Produces: `created_by_name: str | None = None` on `LinkedProjectResponse` and `CostCenterResponse`; `created_by` unchanged.

- [ ] **Step 1: Write the failing test**

Test-first: yes — `tests/codemie/rest_api/routers/test_cost_centers_creator_names.py`: a response built without a name has `created_by_name is None` and still carries the raw `created_by`.

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/codemie/rest_api/routers/test_cost_centers_creator_names.py -k contract -v`
Expected: FAIL with AttributeError or missing field before the field exists.

- [ ] **Step 3: Add the two fields as specified in Interfaces**

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/codemie/rest_api/routers/test_cost_centers_creator_names.py -k contract -v`
Expected: PASS

---

### Task 4: Cost Center router resolves names on list and detail

**Files:**
- Modify: `src/codemie/rest_api/routers/cost_centers.py`: `list_cost_centers` :125 and `get_cost_center_detail` :152 become async; `_load_page` :132-141 and `_load_detail` :157-180 run via `run_in_threadpool` (:143, :182); one `lookup_creator_names` per list (:144-146) and one per detail covering the cost center and all linked projects (:184-195, `model_copy(update=...)`). POST (:106-121) and PATCH (~:246-260) call no lookup. Guards at :130 and :155 unchanged.
- Test: `tests/codemie/rest_api/routers/test_cost_centers_creator_names.py` (new); `tests/codemie/rest_api/routers/test_cost_centers_router.py` (drive async handlers with `asyncio.run`); `tests/codemie/rest_api/routers/test_cost_centers_router_http_auth.py` (role guards unchanged).

**Interfaces:**
- Consumes: `lookup_creator_names(ids) -> dict[str, str]` (Task 1); `CostCenterResponse`/`LinkedProjectResponse.created_by_name` (Task 3).

- [ ] **Step 1: Write the failing tests**

Test-first: yes — list of 100 cost centers issues one `lookup_creator_names` call with the distinct creator ids (spec AC2).
Test-first: yes — detail issues one lookup covering the cost center creator and every linked project creator, and each linked project carries its own name (AC1).
Test-first: yes — a list where all rows are `"system"` opens no session (`creator_ids_to_resolve` empty).
Test-first: yes — a lookup that fails returns 200 with null `created_by_name` on list and detail (AC6).
Test-first: yes — POST and PATCH responses carry `created_by_name is None` and make no lookup call (non-goal).

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/codemie/rest_api/routers/test_cost_centers_creator_names.py tests/codemie/rest_api/routers/test_cost_centers_router.py tests/codemie/rest_api/routers/test_cost_centers_router_http_auth.py -v`
Expected: FAIL for the name, lookup-count and async-call cases before the wiring is complete.

- [ ] **Step 3: Wire the handlers as listed in Files**

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/codemie/rest_api/routers/test_cost_centers_creator_names.py tests/codemie/rest_api/routers/test_cost_centers_router.py tests/codemie/rest_api/routers/test_cost_centers_router_http_auth.py -v`
Expected: PASS

---

### Task 5: Regenerate the OpenAPI baseline

**Files:**
- Modify: `tests/codemie/rest_api/router_guards/baselines/openapi.json`

- [ ] **Step 1: Write the failing check**

Test-first: yes — the router guard baseline comparison fails while the committed baseline lacks `created_by_name` on the cost-center models after Task 3.

- [ ] **Step 2: Run the check to verify it fails**

Run: `pytest tests/codemie/rest_api/router_guards -v`
Expected: FAIL on the baseline diff before regeneration.

- [ ] **Step 3: Regenerate the baseline with the project's existing generation command**

Diff must be limited to `created_by_name` additions on the cost-center models. Any other drift is a defect to report, not to commit.

- [ ] **Step 4: Run the check to verify it passes**

Run: `pytest tests/codemie/rest_api/router_guards -v`
Expected: PASS

---

### Task 6: Ticket file

**Files:**
- Create: `docs/tickets/EPMCDME-18912.md` in `/home/streglo/work/codemie`

Test-first: no — documentation only; no runtime behaviour changes. Content is a concise summary of the change, changed files, how to verify, and the open follow-ups (codemie-sdk model, create/update names, analytics resolver rules).

- [ ] **Step 1: Write the ticket file** (single step; no tests)
