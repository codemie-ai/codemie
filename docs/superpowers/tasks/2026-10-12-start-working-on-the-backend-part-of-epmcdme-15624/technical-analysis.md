# Technical Research

**Task**: cost center budget project summary router
**Generated**: 2026-10-12
**Research path**: codegraph

---

## 1. Original Context

Cost Center Detail — Per-Project Spend/Budget List

Summary
Show each project linked to a cost center in its own read-only budget/spend card on the cost center detail page, without reset-period information.

Description
Story: As a platform admin reviewing a cost center, I want to see each linked project's budget and spend as its own card, in the same shape used on the project's own budget view, so that I can quickly compare how every project in the cost center is spending against its budget without opening each project individually.

Background: Today, the cost center detail page lists linked projects in a plain table without budget or spend figures. To compare spending, a platform admin must open each project individually. This Story adds a per-project drill-down on the cost center detail page using the familiar project-level budget-card presentation. Reset-period information is omitted because budgets across linked projects can have independent reset schedules; the list must not imply a shared cost-center reset schedule.

Current context:
- ProjectDetailsPage.tsx renders ProjectBudgetsSection, which uses ProjectBudgetCard for the platform, CLI, and premium-models budget categories. Assigned cards show spend and percentage of hard limit with color coding, hard and soft limits, reset period and next reset date/time, a sync-status indicator, and management actions in manage mode.
- CostCenterDetailsPage.tsx currently shows cost-center metadata (description, linked-project count, creator, creation date) and delegates linked projects to CostCenterProjectsManager. Its table shows project name, description, type, user and admin counts, creator, and creation date, with assign/unassign actions, but no budget or spend figures.
- Project budgets have their own budget_duration and budget_reset_at. Those values must not be aggregated, approximated, or presented as a cost-center-wide reset schedule.
- This is the per-project drill-down, not the separate cost-center aggregate rollup card. Reuse or adaptation of the existing card pattern is subject to design confirmation from Igor, as flagged by Nikita.

Preconditions
- A platform admin can access a cost center's detail page.
- The cost center may have linked projects with assigned budgets, linked projects without assigned budgets, or no linked projects.
- The shared cross-project budget-summation helper owned by EPMCDME-15623 is available for this Story to reuse; this Story must not implement a separate summation helper.

Scenarios of Use
- A platform admin opens a cost center with budgeted projects and compares each project's total budget and spend breakdown in its own card.
- The admin views a cost center whose linked projects have different budget reset schedules; the drill-down displays no reset-period or next-reset information.
- The admin opens a cost center with a linked project that has no assigned budget and sees that project represented in an unassigned state.
- The admin opens a cost center with no linked projects and sees an empty state.

Affected Areas
- CostCenterDetailsPage.tsx and the linked-project presentation currently provided by CostCenterProjectsManager.
- The project-level budget-card pattern in ProjectBudgetsSection and ProjectBudgetCard, reused or adapted for a read-only cost-center view.
- The shared cross-project budget-summation helper owned by EPMCDME-15623.

Dependencies and Implementation Notes
- Depends on EPMCDME-15623: Reuse its shared cross-project budget-summation helper; do not reimplement the summation logic. Create a directional Jira 'depends on' link to that issue.
- The existing project-level card pattern may be reused or adapted, pending design input from Igor before implementation. That design input is a dependency for implementation, not a blocker to drafting.
- Complexity: S (12/36). Recommended flow: sdlc-light.

Acceptance Criteria
1. Given a cost center with one or more linked projects that have assigned budgets, when a platform admin views its detail page, then each linked project appears as its own card showing that project's total budget and spend breakdown in the same card shape used on the project-level budget view.
2. Given a project-level budget/spend card displays a reset period or next reset date, when its equivalent appears in the cost center drill-down, then those fields are not displayed.
3. Given linked projects whose budgets have different reset periods, when the admin views the drill-down, then no aggregated, averaged, representative, or implied reset-period value appears anywhere in the list.
4. Given a linked project with no assigned budget, when the admin views the drill-down, then that project remains represented (e.g. by an unassigned-state card consistent with the existing project-level empty-budget card) rather than being omitted.
5. Given a cost center with no linked projects, when the admin views its detail page, then the drill-down shows an empty state rather than an error or blank section.
6. The per-project display reuses the shared cross-project budget-summation helper owned by EPMCDME-15623 rather than implementing separate summation logic.

Out of Scope
- The single aggregate cost-center rollup card, tracked in EPMCDME-15623.
- Changes to creating, editing, resetting, or deleting individual project budgets; this view is read-only.
- Aggregating, estimating, or normalizing reset periods across a cost center.
- Visual or interaction design decisions owned by Igor.

---

## 2. Codebase Findings

### Existing Implementations
- `src/codemie/rest_api/routers/cost_centers.py` — router prefix `/v1/admin/cost-centers`.
  - `get_cost_center_detail` (L155-184) is sync, uses `get_session`, and returns `CostCenterDetailResponse`. Its `projects` list is `LinkedProjectResponse` (L59-69), which has no budget or spend fields.
  - `get_cost_center_budget_rollup` (L187-199) is async, uses `get_async_session` and `aget_project_names_by_cost_center_id`, then calls the shared helper. This is the aggregate card, out of scope here.
- `src/codemie/service/budget/cost_center_budget_summary.py` — shared helper **already present at HEAD**.
  - `get_cost_center_budget_summary(async_session, project_names) -> CostCenterBudgetSummary` (L111-168). Pure async. Takes a resolved name list. An empty list short-circuits to `budget_limit=None`, `total_percent=0.0`.
  - `CostCenterAssignedBudgetSummary` (L42-50): `budget_category`, `soft_budget`, `max_budget`, `member_count`, `allocated_member_budget_total`, `current_spending`. No reset fields.
  - `CostCenterBudgetSummary` (L53-64): `current_spending`, `budget_limit`, `total_percent`, `budgets`.
  - Private `_should_skip_row` (L67-90) and `_add_row_to_totals` (L93-108).
- `src/codemie/repository/project_budget_repository.py`
  - `ProjectAssignedBudgetSummaryRow` (L45-60) dataclass. Includes `budget_duration` and `budget_reset_at`.
  - `ProjectBudgetAssignmentRepository.get_assigned_budget_summaries_for_projects(session, project_names, budget_category=None) -> dict[str, list[row]]` (L180). Keyed by project name. Projects with no assigned budget are absent from the dict.
  - `get_distinct_member_counts_by_category` (L327).
- `src/codemie/repository/application_repository.py`
  - `list_projects_by_cost_center_id` (L755), `count_active_projects_by_cost_center_id` (L765), `aget_project_names_by_cost_center_id` (L872).
  - `get_project_member_counts_bulk` (L436).
- `src/codemie/rest_api/routers/projects.py`
  - `ProjectAssignedBudgetSummary` (L77-90): the project-level card payload. Includes `budget_duration` and `budget_reset_at`.
  - `_attach_assigned_budget_summaries` (L668-710) is the existing per-project budget attach for `list_projects`.
  - `ProjectDetailResponse` (L221) has no per-category budget list.
- `src/codemie/service/cost_center_service.py` — `CostCenterService.get_or_404` runs the feature gate (`costCenters`) and admin check. No budget logic.

### Architecture and Layers Affected
- Router (`cost_centers.py`) → `CostCenterService` (access and feature gate only) → repositories (`application_repository`, `project_budget_repository`) → helper (`cost_center_budget_summary.py`).
- Two DB session types are in use. The detail endpoint is sync (`get_session`). The helper and its repository calls are async-only (`AsyncSession`).

### Integration Points
- Helper imports `project_budget_assignment_repository` and `ProjectAssignedBudgetSummaryRow` from the repository layer, and `BudgetCategory` and `SyncStatus` from `service/budget/budget_enums.py`.
- The frontend components named in the ticket (`CostCenterDetailsPage.tsx`, `ProjectDetailsPage.tsx`, `ProjectBudgetsSection`, `ProjectBudgetCard`) are **not in this repository**. Glob found no matching files. The frontend-only parts are not in this repo.

### Patterns and Conventions
- Router validates and delegates. Typed Pydantic response models. `admin_access_only` dependency, `_ensure_user_management_enabled()` at the top of each handler (per `.ai-run/guides/api/endpoint-conventions.md`).
- Service layer orchestrates; shared helpers live in the service layer (per `.ai-run/guides/architecture/service-layer-patterns.md`).
- Helper docstring states its intent: sibling callers with their own project lists reuse it without reimplementing summation.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- Read `api/endpoint-conventions.md` and `architecture/service-layer-patterns.md`. Both are generic. No budget-specific guide exists under `.ai-run/guides/`.

### Architectural Decisions
- Inline comment on `_INACTIVE_SYNC_STATUSES` (cost_center_budget_summary.py:33-38): rows with pending or failed provider sync are excluded from totals.
- Inline comment at cost_center_budget_summary.py:27-28: uses the service-layer `BudgetCategory`, not the enterprise LiteLLM enum.

### Derived Conventions
- Cost-center models deliberately omit `budget_duration` and `budget_reset_at`. The project-level models include them. This is the observed split.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/budget/test_cost_center_budget_summary.py` covers the helper: `test_sums_across_projects_and_categories` (:72), `test_empty_project_list_returns_zero_summary` (:102), `test_invalid_category_is_skipped_not_raised` (:118), `test_inactive_provider_sync_row_is_excluded_from_totals` (:136), `test_mismatched_budget_duration_row_is_skipped` (:157).
- `tests/codemie/rest_api/routers/test_cost_centers_router.py`
  - `test_get_cost_center_detail` (:106): existing detail fields.
  - `TestCostCenterBudgetRollup` (:145+): mocks the helper, asserts the rollup route.
- `tests/codemie/repository/test_project_budget_repository.py`: `test_get_assigned_budget_summaries_for_projects_groups_rows_by_project`, `..._returns_empty_for_empty_input`, `test_get_distinct_member_counts_by_category_returns_counts_by_category`.
- `tests/codemie/repository/test_application_repository.py`: `test_aget_project_names_by_cost_center_id_returns_names`.

### Testing Framework and Patterns
- pytest with `unittest.mock.patch` decorators. Async handlers tested via `asyncio.run` or `pytest.mark.anyio`. Framework version not verified.

### Coverage Gaps
- No test found for per-project budget data on the cost-center detail path.
- No test found for an unassigned linked project being represented.
- No test found for the drill-down empty state (no linked projects) beyond the existing detail test.

---

## 5. Configuration and Environment

### Environment Variables
- `config.ENABLE_USER_MANAGEMENT` gates both cost-center routers (`_ensure_user_management_enabled`).
- `config.COST_CENTER_NAME_PATTERN` validates cost-center names.

### Configuration Files
- `config.BUDGETS_CONFIG_DIR / budgets-config.yaml` (`configs/budget_config.py`) holds predefined budgets. Not read by the cost-center path.

### Feature Flags and Deployment Concerns
- `customer_config.is_feature_enabled("costCenters")` gates the cost-center service (`cost_center_service.py:62`).
- No deployment manifest was checked.

---

## 6. Risk Indicators

- Helper is aggregate-only (cost_center_budget_summary.py:111). Per-project cards need one call per project (two repo queries each) or a change to EPMCDME-15623's helper. Speculative: N+1 query cost at scale.
- Session mismatch: detail endpoint (cost_centers.py:155) is sync; helper requires `AsyncSession`. Speculative: endpoint must become async or a new route is needed.
- Reset leakage: `ProjectAssignedBudgetSummary` (projects.py:77) and `ProjectAssignedBudgetSummaryRow` (project_budget_repository.py:45) carry `budget_duration`/`budget_reset_at`. Reuse breaks AC2.
- Unassigned projects are absent from the repository result dict; emit them explicitly (AC4).
- Duration skip is per call (`_should_skip_row`); per-project calls never skip cross-project mismatches the aggregate does, so totals can disagree.
- Frontend absent from repo; Igor's design input pending.
- No test covers per-project budgets or unassigned representation.

---

## 7. Summary for Complexity Assessment

The backend surface is small: `cost_centers.py` (detail or a new read-only route), a reset-free response model, and reuse of the existing helper and `project_budget_repository` method. Frontend parts are not in this repo, so frontend effort cannot be scored from here.

Technical novelty is moderate. The helper and repository data source already exist at HEAD. The new element is per-project grouping of the helper's output under a sync/async session boundary, and keeping reset fields out of the response.

Test posture is partial: the helper and repository methods are tested, but the detail path has no per-project or unassigned-project coverage. Key risks are the N+1 call pattern or a helper change, the session mismatch, reset-field leakage, and duration-skip divergence from the rollup.

---

## 8. External References

- Named by task, unresolvable here: `CostCenterDetailsPage.tsx`, `ProjectDetailsPage.tsx`, `ProjectBudgetsSection`, `ProjectBudgetCard` (frontend; no files found). Helper owner EPMCDME-15623; helper present at `src/codemie/service/budget/cost_center_budget_summary.py`. Required facts: Section 1 acceptance criteria.
