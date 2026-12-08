# EPMCDME-15624 Backend: Per-Project Cost Center Budget View Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a read-only endpoint returning one reset-free budget/spend entry per project linked to a cost center, with unassigned projects kept in an explicit state.

**Architecture:** A new async route in `cost_centers.py` mirrors the existing `budget-rollup` route: sync access check, then an async session, resolve linked project names, call the shared helper once per project with `[name]`. The existing sync detail route is left untouched.

**Tech Stack:** Python, FastAPI, Pydantic, SQLModel/SQLAlchemy async session, pytest with `unittest.mock.patch`.

**Spec:** none (sdlc-light, inline requirements). Source: EPMCDME-15624 story text in `technical-analysis.md` section 1.

Commit per task using the repository's existing convention.

## Acceptance criteria

- Each project linked to a cost center with an assigned budget appears as its own entry with total budget and spend breakdown.
- Entries carry no `budget_duration`, `budget_reset_at`, or next-reset field, and no cross-project reset value is returned.
- A linked project with no assigned budget is returned with `budget_state: "unassigned"`, not omitted.
- A cost center with no linked projects returns an empty list with HTTP 200.
- Per-project figures come from the existing `get_cost_center_budget_summary` helper, unmodified.
- No change to creating, editing, resetting, or deleting project budgets.

## Global Constraints

- Do not modify `src/codemie/service/budget/cost_center_budget_summary.py` (EPMCDME-15623 owns it).
- Do not write a new summation helper.
- Response models must not reuse `ProjectAssignedBudgetSummary` or `ProjectAssignedBudgetSummaryRow` (they carry reset fields).

## Review Focus

- Project with budget rows that are all skipped (inactive provider sync or mismatched duration) -> shows as unassigned; test pins it.
- Cost center with no linked projects -> `[]`, not 404 or 500; test pins it.
- Reset fields absent from serialized JSON keys; test pins it.
- Helper invoked with a single-name list per project, not the full list; test pins it.
- Access check (`get_or_404`, admin, feature gate) runs before any project lookup; test pins it.

---

### Task 1: Per-project budget route and reset-free response model

**Files:**
- Modify: `src/codemie/rest_api/routers/cost_centers.py` (add model after `CostCenterDetailResponse`, L81-82; add route after `get_cost_center_budget_rollup`, L187-199)
- Test: `tests/codemie/rest_api/routers/test_cost_centers_router.py` (add a class beside `TestCostCenterBudgetRollup`, L145+)

**Interfaces:**
- Consumes: `application_repository.aget_project_names_by_cost_center_id(async_session, cost_center_id) -> list[str]`; `get_cost_center_budget_summary(async_session, project_names: list[str]) -> CostCenterBudgetSummary` (helper, unmodified); `cost_center_service.get_or_404(session, user=, cost_center_id=)`.
- Produces: `GET /v1/admin/cost-centers/{costCenterId}/project-budgets` -> `list[LinkedProjectBudgetSummary]`, where `LinkedProjectBudgetSummary(CostCenterBudgetSummary)` adds `project_name: str` and `budget_state: Literal["assigned", "unassigned"]`. Inherits `current_spending: float`, `budget_limit: float | None`, `total_percent: float`, `budgets: list[CostCenterAssignedBudgetSummary]`. No reset fields.

- [ ] **Step 1: Write the failing test**

In the new test class, patch `cost_center_service.get_or_404`, `application_repository.aget_project_names_by_cost_center_id` (returning `["alpha", "beta", "gamma"]`), and `codemie.rest_api.routers.cost_centers.get_cost_center_budget_summary` with a side effect returning a summary with budgets for `alpha`/`beta` and `budgets=[]` for `gamma`. Assert:
- response has three entries, in order, with `project_name` set;
- helper awaited three times, each call's second argument equal to a single-element list `[name]`;
- `gamma` has `budget_state == "unassigned"`, `budget_limit is None`, `total_percent == 0.0`, and is present;
- `alpha` has `budget_state == "assigned"`;
- no key among `budget_duration`, `budget_reset_at`, `next_reset_at` in any entry, or in any nested `budgets` item;
- a second test: `aget_project_names_by_cost_center_id` returns `[]` -> response `200` with body `[]` and the helper not called.

Use the same `TestClient`/auth override fixture as `TestCostCenterBudgetRollup`.

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/codemie/rest_api/routers/test_cost_centers_router.py -k project_budgets -v`
Expected: FAIL with 404 (route not defined).

- [ ] **Step 3: Write minimal implementation**

In `cost_centers.py`:
- Add `Literal` to the typing import (L18).
- Add `LinkedProjectBudgetSummary(CostCenterBudgetSummary)` with `project_name: str` and `budget_state: Literal["assigned", "unassigned"]`, placed after `CostCenterDetailResponse`.
- Add the route, copying the shape of `get_cost_center_budget_rollup` (L187-199): `_ensure_user_management_enabled()`; sync `get_session()` block calling `cost_center_service.get_or_404`; then `async with get_async_session()` resolving names once. Loop over names, `summary = await get_cost_center_budget_summary(async_session, [name])`, and append `LinkedProjectBudgetSummary(project_name=name, budget_state="assigned" if summary.budgets else "unassigned", **summary.model_dump())`. Return the list.
- Do not touch the sync detail route (L155-184) or the rollup route.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/codemie/rest_api/routers/test_cost_centers_router.py -v`
Expected: PASS for the new tests; existing `test_get_cost_center_detail` and `TestCostCenterBudgetRollup` still PASS.

## Known differences (for the reviewer, not a task)

- Duration-mismatch skipping in the helper is per call. A per-project call never sees another project's duration, so per-project totals can disagree with the aggregate rollup for the same cost center. This is the expected consequence of the required per-project scoping.
- Each project costs two repository queries (rows and member counts). This is N+1 by design; acceptable for a per-cost-center detail page with a small project count.
- `unassigned` is derived from an empty `budgets` list. A project whose only rows were skipped (inactive sync or mismatched duration) also reports `unassigned`.
- The frontend (`CostCenterDetailsPage.tsx`, `ProjectBudgetCard`) is not in this repository. The endpoint is the data contract; design input from Igor is pending.

## Negative-constraint pass

- Must not modify the helper -> Task 1 touches only `cost_centers.py` and the router test file.
- Must not write a summation helper -> Task 1 reuses `get_cost_center_budget_summary` only.
- Must not expose reset fields -> the model inherits `CostCenterBudgetSummary`, which has none; asserted in Step 1.
- Must not imply a cross-project reset schedule -> no reset or period field is added to any response level.
- Must not omit unassigned projects -> every name from the repo is emitted; asserted in Step 1.
- Read-only -> no write route, repository, or budget-mutation code is changed.
- Out of scope (rollup card, EPMCDME-15623) -> `budget-rollup` route is not modified.
