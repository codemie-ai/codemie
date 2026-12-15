# Technical Research

**Task**: projects management budget category filter
**Generated**: 2026-11-24
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-16987 (verbatim from Jira):

Summary: Projects management list: Budget category filter hides budget numbers of other assigned categories

Context:
- Settings → Administration → Projects management lists projects with a Budgets column. One row per assigned budget category (Platform, CLI, Premium models), each with current spend and hard limit, plus a Total row.
- The list has a Budget category filter. Today it narrows the list to projects that have a budget in the chosen category (intended), and ALSO drops every other category from each listed project's Budgets cell (the bug).
- The row trimming happens server side, in the projects list response. The page shows exactly the rows it receives and computes Total from them, so Total also loses hidden categories' spend/limits (mtlx-adm shows Total $0.00 / $360.00 instead of including CLI $91.15 / $640.00).
- Project details page (Overview → Active budgets) loads budgets via a separate path and is not affected.
- Ticket is labelled Frontend, but no web UI change is needed; the fix belongs to the backend repository (codemie).

Story: As a platform admin reviewing projects on Projects management, I want the Budget category filter to only choose which projects are listed, so each listed project still shows all its budgets and a correct Total.

Acceptance Criteria:
- AC1: Project with Platform and CLI budgets, filter = Platform → project listed and its Budgets cell shows both Platform and CLI rows, each with current spend and hard limit.
- AC2: Project with Premium models budget and at least one other category, filter = any of the project's other categories → Premium models row still shown.
- AC3: With a filter applied, Total row (spend and limit) equals the sum of all the project's category rows, not only the filtered category.
- AC4: Given any filter, each listed project's Budgets cell shows the same rows and values as in the unfiltered list.
- AC5: Filter = category, project has no budget in it → project not listed (project filtering unchanged).
- AC6 (negative): No row for a category the project has no budget in; project with no budgets at all (unfiltered) keeps its existing empty presentation.
- AC7 (regression): Projects with three category rows → list layout unchanged, values stay inside the Budgets column (EPMCDME-15155).

Out of scope: NG1 list-vs-details spend parity; NG2 web UI changes; NG3 changes to which projects the filter returns; NG4 project details page and Cost Center list.

Decisions: D2 backend (codemie) owns the fix. D4 the budget category parameter of the projects list API selects which projects are listed and nothing else; its published API description (OpenAPI/Query description) must be updated to say so.

Constraints: change-owning repo is codemie only.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: the filter chooses which projects are listed.
- `src/codemie/repository/application_repository.py:126-143` `_apply_assigned_budget_filter`: adds an EXISTS on active `ProjectBudgetAssignment` (deleted_at null), plus `budget_category ==` when given. Used for both count and data statements in `list_visible_projects_paginated` (`:372`, `:413`, `:433`). Reached via `project_visibility_service.list_visible_projects_paginated` (`src/codemie/service/project/project_visibility_service.py:59,83`) and `_list_projects_sync` (`rest_api/routers/projects/crud.py:80-107`). Project filtering only; does not touch budget rows.

Purpose B: the Budgets cell shows all of a listed project's budgets.
- `src/codemie/rest_api/routers/projects/crud.py:141-185` `_attach_assigned_budget_summaries(items, budget_category)`: called from `list_projects` at `:309` when `include_budgets` and budget management and enforcement are active. Passes `_budget_category_value(budget_category)` into `assigned_budget_rows` (`:149`), builds `item.budgets` per project, then fills spend through the spend port per period.
- `src/codemie/service/project/project_spending_service.py:264-283` `assigned_budget_rows(project_names, budget_category=None)`: forwards the category to the repository in both the first read and the re-read after `refresh_overdue`.
- `src/codemie/repository/project_budget_repository.py:210-292` `get_assigned_budget_summaries_for_projects(..., budget_category=None)`: SQL for active assignments joined to Budget; `:277-278` appends `ProjectBudgetAssignment.budget_category == budget_category`. This is the row-trimming cause. Orders by project_name, Budget.budget_category.
- Other callers of `assigned_budget_rows` pass no category: `project_spending_service.py:404` (list spending summaries, via `attach_project_spending_summaries`), `:491` (single project). Both are unfiltered today.
- Response model: `ProjectListItem.budgets` (`rest_api/models/project.py`; summary type `ProjectAssignedBudgetSummary`).
- Total is computed by the web page from the received rows (per task); no total is computed in the backend for the list (not verified in the frontend, outside this repository).

Other touched code: `list_projects` Query declaration `crud.py:260-263` (description "Filter assigned project budgets by category") and docstring `:275-285`.

### Decisions Already in the Code
- The one `budget_category` value is threaded through two roles: project selection (`application_repository.py:140`) and row selection (`crud.py:149` → `project_budget_repository.py:277`). No comment or recorded reason found.
- The repository parameter `budget_category` is optional with default None everywhere; unfiltered behaviour already exists and is what `include_budgets` without a filter uses.
- Convention: repository does budget policy only; spend is filled via the spend port (`project_budget_repository.py` docstring `:216-221`); all screens read rows through the reconciled seam `assigned_budget_rows` (test class `TestEveryProjectScreenReadsItsRowsThroughTheReconciledSeam`, `tests/codemie/rest_api/routers/test_projects_router.py:~4104`).
- `budget_category` query param is validated as `BudgetCategory` enum; filter/`has_assigned_budgets` params require budget enforcement (`crud.py:288-289`, `_ensure_project_budget_list_supported`, 400 otherwise).

### Task Statements Checked Against the Code
- "Row trimming happens server side in the projects list response": holds (`project_budget_repository.py:277-278`, fed from `crud.py:149`).
- "Filter narrows the list to projects with a budget in the category": holds (`application_repository.py:140-143`).
- "Details page loads budgets via a separate path": holds in part; `project_spending_service.py:491` calls `assigned_budget_rows([project_name])` with no category. The details route itself was not traced.
- "Total computed by the page": unverified (frontend outside this repo; would be settled by the UI source).
- "No row for a category with no budget; empty presentation for no budgets": holds for rows (query returns only existing assignments; a project with none gets `.get(item.name, [])` → empty list, `crud.py:~161`).
- D4 keeps nothing existing in place; the OpenAPI description at `crud.py:260-263` says "Filter assigned project budgets by category", which currently reads as filtering rows.
- "Spend per row from the same path as unfiltered": the per-row spend fill (`crud.py:~170-190`) is independent of the category; only the set of rows changes.

### Consumers of Changed Contracts
- `assigned_budget_rows(…, budget_category)` signature: callers `crud.py:149` (passes category), `project_spending_service.py:404`, `:491` (no category). Tests pinning the category pass-through: `test_projects_router.py:4077,4091` (`read.await_args.kwargs == {"budget_category": "cli"}`), `:4119` (`seam.assert_awaited_once_with(["proj-a"], "cli")`).
- `get_assigned_budget_summaries_for_projects(…, budget_category)`: only caller is `assigned_budget_rows` (two call sites); test `tests/codemie/repository/test_project_budget_repository.py:180` calls it with `budget_category="cli"` against a mocked session.
- `_attach_assigned_budget_summaries(items, budget_category)`: caller `crud.py:309`; tests at `test_projects_router.py:849` (patched), `:982-1180`, `:4113-4119`, `:4344` all pass the second argument positionally or by keyword `budget_category=`.
- `list_projects` OpenAPI schema: query param description at `crud.py:260-263`; any generated client/docs consuming it not found in this repo.
- Response consumers of `ProjectListItem.budgets`: the web UI (outside repo); `include_spending` path (`attach_project_spending_summaries`) is unfiltered already.

### Architecture and Layers Affected
- Router (`rest_api/routers/projects/crud.py`), service (`service/project/project_spending_service.py`), repository (`repository/project_budget_repository.py`); `application_repository.py` filter is the project-selection layer and holds the intended behaviour.

### Integration Points
- Spend port (`consumed_for_holders`) and `daily_budget_reset_reconciliation_service.refresh_overdue` used by the row path; no external service calls added by the filter.

### Patterns and Conventions
- Async sessions via `get_async_session()` in the service seam; repository returns `ProjectAssignedBudgetSummaryRow` dataclass-like rows grouped by project; Query descriptions are the published OpenAPI text.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/api/rest-api-patterns.md` and `endpoint-conventions.md` (route/Query conventions), `data/repository-patterns.md`, `testing/testing-patterns.md` apply. No guide mentions the budget category filter on the projects list (grep of `.ai-run/guides/api` returned nothing).

### Architectural Decisions
- None found for the filter's dual role. Prior task docs under `docs/superpowers/tasks/` mention budget categories but not this filter.

### Derived Conventions
- Optional filter args default to None; routers convert enums to `.value` strings before the service/repo (`_budget_category_value`).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/rest_api/routers/test_projects_router.py` (large): list endpoint with `budget_category` param (`:756`, `:771` invalid value), `_attach_assigned_budget_summaries` (`:982-1180`, `:4344`), seam pins (`:4056-4119`).
- `tests/codemie/repository/test_project_budget_repository.py:142-200`: summaries query with mocked session; asserts selected columns and mapping, does not assert the WHERE clause.
- `tests/codemie/repository/test_application_repository_pagination.py`: project filter by category.
- `tests/codemie/rest_api/routers/test_projects_spending_wiring.py`, `test_projects_router_auditor.py:190,222`: stub the repository method.

### Testing Framework and Patterns
- pytest with `pytest.mark.anyio`/`asyncio`, `AsyncMock`, `patch` of module-level seams, `SimpleNamespace` items.

### Coverage Gaps
- No test asserts that filter + `include_budgets` returns rows of non-filtered categories or a combined set; existing tests encode the category pass-through (`:4077`, `:4091`, `:4119`, repo `:180`).

---

## 5. Configuration and Environment

### Environment Variables
- None specific; behaviour gated by `is_budget_management_enabled()` and `is_budget_enforcement_active()` (`crud.py:~306-309`).

### Configuration Files
- None found governing the filter.

### Feature Flags and Deployment Concerns
- Filter params return 400 when enforcement provider is not configured (`crud.py:_ensure_project_budget_list_supported`). No migrations or deployment artefacts involved found.

---

## 6. Risk Indicators

- Speculative: existing tests pin the category pass-through at three layers (`test_projects_router.py:4077,4091,4119`; `test_project_budget_repository.py:180`); changing the contract touches these.
- Speculative: `_attach_assigned_budget_summaries` and `assigned_budget_rows` signatures are consumed by tests and patched seams by name; changing them affects those call sites.
- The category value serves two purposes (project selection and row selection) through separate paths; only the row path is in the bug (`project_budget_repository.py:277-278`).
- Pagination/count unaffected by row path (project query is separate in `application_repository.py`).
- Total computation lives in the frontend (unverified here); the backend returns only rows.
- OpenAPI description at `crud.py:260-263` is published text that D4 requires to change.
- AC7 (EPMCDME-15155) is a UI layout regression; not verifiable in this repo.

---

## 7. Summary for Complexity Assessment

The bug sits on one path: `list_projects` (`rest_api/routers/projects/crud.py:309`) passes the category into `_attach_assigned_budget_summaries` → `assigned_budget_rows` → `get_assigned_budget_summaries_for_projects`, where it becomes a WHERE on the rows (`project_budget_repository.py:277-278`). Project selection is a separate, independent query (`application_repository.py:126-143`) and already behaves as intended. Layers touched: router, service seam, repository; no models, migrations or config.

No technical novelty: the unfiltered row path already exists and is used by other callers (`project_spending_service.py:404,491`). Existing tests encode the category pass-through at the router, service seam and repository, so test updates are expected in `test_projects_router.py` and `test_project_budget_repository.py`, and the filter-plus-budgets case has no test today. The Query description (D4) is the only published-doc change.

Key risks: tests pinned to the current signatures, the frontend-computed Total that cannot be verified here, and the single value serving two purposes.

---

## 8. External References

None named by the task.
