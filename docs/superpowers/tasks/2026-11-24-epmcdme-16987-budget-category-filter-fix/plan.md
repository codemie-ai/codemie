# EPMCDME-16987 Budget category filter must not trim budget rows - Implementation Plan

**Goal:** On the projects list, `budget_category` only selects which projects are listed; every listed project returns all its assigned budget rows.

**Approach:** Remove the category from the row path (router -> service seam -> repository). Project selection in `application_repository.py:126-143` is untouched. Other `assigned_budget_rows` callers (`project_spending_service.py:404,491`) already pass no category, so they keep working.

Commit per task using the repository's existing convention. Follow `.ai-run/guides/testing/testing-patterns.md`. Whole-suite gates run in the calling flow, not here.

## Task 1: Repository returns all rows

**Files:** `src/codemie/repository/project_budget_repository.py:210-292`, `tests/codemie/repository/test_project_budget_repository.py:~180`

- [ ] Test-first: yes - a repository test asserting the compiled statement from `get_assigned_budget_summaries_for_projects(["p"])` has no `budget_category` predicate on `ProjectBudgetAssignment` (the old `budget_category=` kwarg is rejected). It fails while the param and WHERE exist.
- [ ] Remove the `budget_category` parameter and its WHERE at `:277-278`, and the docstring mention. Rewrite the existing test at `:~180` that calls it with `budget_category="cli"` to call it without.

## Task 2: Service seam drops the category

**Files:** `src/codemie/service/project/project_spending_service.py:264-283`

- [ ] Test-first: yes - a seam test (near `test_projects_router.py:~4077-4091`) asserting the repository mock is awaited with only the project names, in both the first read and the re-read after `refresh_overdue`. It fails while `budget_category=` is forwarded.
- [ ] Remove the `budget_category` parameter from `assigned_budget_rows` and from both repository calls. Leave callers at `:404,491` unchanged; confirm they still pass.

## Task 3: Router stops passing the category into the budgets path, and D4 description

**Files:** `src/codemie/rest_api/routers/projects/crud.py:141-149,260-263,275-285,309`, `tests/codemie/rest_api/routers/test_projects_router.py` (`:849,982-1180,4077,4091,4113-4119,4344`)

- [ ] Test-first: yes - a `list_projects` test with `budget_category=cli` and `include_budgets=true` where the seam returns Platform+CLI+Premium rows: asserts all rows and values are present (AC1-AC4), that `assigned_budget_rows` is awaited with `(["proj-a"],)` only, and that the project query still receives `budget_category="cli"` (AC5). It fails while the category is forwarded.
- [ ] Change `_attach_assigned_budget_summaries(items)` to drop the second parameter, and call `assigned_budget_rows(project_names)` at `:149`. Update the call at `:309`. Keep `_budget_category_value` (still used at `:299`).
- [ ] D4: reword the Query description at `:260-263` and the docstring at `:275-285` to say the parameter selects which projects are listed (those with an active budget in that category) and does not affect the budget rows returned for each project.
- [ ] Update the existing tests listed above that pin the pass-through (`:4077,4091` kwargs `{"budget_category": "cli"}`; `:4119` `assert_awaited_once_with(["proj-a"], "cli")`) and every `_attach_assigned_budget_summaries(..., budget_category)` call or patch signature. Add a case that a project with no budgets keeps its empty list and a project lacks no phantom rows (AC6).

## Self-review

- negative-constraints: "must not drop other categories' rows" honored by Tasks 1-3. "Which projects the filter returns unchanged" (NG3): no task touches `application_repository.py`, and Task 3's test asserts the project query still gets the category. "No web UI change", "details page / Cost Center out of scope": untouched.
- AC7 is UI-only and not verifiable here.
- Total is computed by the frontend from the rows (unverified here); the backend now returns all rows, so Total follows.
