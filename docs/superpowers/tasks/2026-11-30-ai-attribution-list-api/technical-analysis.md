# Technical Research (slice: codemie)

**Task**: AI Attribution filter in the projects list API (child of EPMCDME-17826)
**Sliced from**: ../../technical-analysis.md (generated 2026-11-25, filesystem research)
**Repository**: codemie (origin/main df28aa9551, verified 2026-11-27)

---

## 2. Codebase Findings

### Repository impact

- `codemie` (backend, Python/FastAPI, SQLModel): **affected**. Owns the setting, the list endpoint and the list query. Evidence: `codemie:src/codemie/core/models.py`, `codemie:src/codemie/rest_api/routers/projects/crud.py`.
- Consumed externally: `codemie-ui` calls `GET /v1/projects` (reference only, no write scope here). `codemie-sdk` `list_projects` mirrors the query params and would not send a new one (out of scope, NG4).

### Existing Implementations

- Naming: the only per-project switch is `cli_analytics_enabled`; no `ai_attribution*` field exists. The UI calls the analytics tab "AI Attribution" and the project screens "CLI Analytics". The mapping is recorded as decision D1 of the parent story (user).
- Storage: `Application.cli_analytics_enabled: bool = False, not null` (`core/models.py`). Migration `a9c4e7b2d1f3_add_cli_analytics_enabled_to_applications.py`. No index. Personal projects forced false (`personal_project_service.py`; `project_service.py` rejects enabling on personal).
- List API: `GET /v1/projects` (`crud.py`) -> `_list_projects_sync` -> `ProjectVisibilityService.list_visible_projects_paginated` (`project_visibility_service.py`), which puts `cli_analytics_enabled` into each row dict -> router masks it per viewer with `_with_visible_cli_analytics` (`crud.py`) -> `ProjectListItem(_CliAnalyticsViewMixin)` (`rest_api/models/project.py`) drops the key from JSON when it is `None`.
- Visibility rule (`service/project/cli_analytics_policy.py`): `can_view` = `user.is_admin_or_maintainer or user.is_application_admin(project_name)`. A viewer who fails it gets the key omitted, not `false`. Write is global admin/maintainer only.
- Server-side list filters: `search`, `has_assigned_budgets`, `budget_category`, `cost_center_ids`, plus `sort_by` (`name`, `created_at`) and `page`/`per_page` (`crud.py`). Applied in `ApplicationRepository.list_visible_projects_paginated` (`application_repository.py`) through `_apply_search_filters`, `_apply_assigned_budget_filter` and `_apply_cost_center_filter`, on both the count and the data statement, in SQL before pagination.
- No filter on `cli_analytics_enabled` exists in router, service or repository.

### Decisions Already in the Code

- Visibility-masked field (`cli_analytics_policy.py`, `_CliAnalyticsViewMixin`, `crud.py`): omitted for viewers without access. Reason recorded in the 16025 UI plan: "key never serialized for non-writers".
- Convention for list filters: server-side query param, applied identically to count and data statements. Booleans are plain `Query(False)` flags (`has_assigned_budgets`); multi-values use `Annotated[list[...]]` plus `_drop_blank_query_values`.
- Stored as a not-null boolean on `applications`, no index. A row predicate is the usual form, as `_apply_cost_center_filter` does for `cost_center_id`.

### Task Statements Checked Against the Code

- "Each project has a status available to that view": contradicted in part. Rows carry the value only for global admin/maintainer and for a project admin of that project (`test_projects_cli_analytics.py`).
- "Applying the filter shows only enabled projects": no existing mechanism; needs a query param and a repository predicate.
- Keeping an existing mechanism: the masking rule stays; its consumers are the list, detail, create and patch responses.

### Consumers of Changed Contracts

- `GET /v1/projects` query signature and `ProjectListItem` / `PaginatedProjectListResponse`: UI `store/projects.ts` (only list caller, reference only); SDK `list_projects` (out of scope); backend tests `tests/codemie/rest_api/routers/test_projects_router.py`, `test_projects_cli_analytics.py`, `test_projects_spending_wiring.py`, `test_projects_router_auditor.py`; `tests/codemie/service/project/test_project_visibility_service.py`, `tests/codemie/repository/test_application_repository_pagination.py`.
- `ApplicationRepository.list_visible_projects_paginated` / `ProjectVisibilityService.list_visible_projects_paginated` signatures: only caller chain is `crud.py:_list_projects_sync`.
- `cli_analytics_enabled` masking rule: detail, create and patch consumers unchanged by a list-only addition.

### Architecture and Layers Affected

Router (`routers/projects/crud.py`) -> service (`project_visibility_service.py`) -> repository (`application_repository.py`) -> model (`core/models.py` `Application`). DB: no schema change; an index would be a new Alembic migration.

### Patterns and Conventions

Mirror the cost-center and assigned-budgets filters: query param -> `_apply_*_filter` on both statements. Every new source and test file needs the Apache copyright header. Commit prefix `EPMCDME-<n>: <Capital sentence>`.

---

## 4. Testing Landscape

Existing: `tests/codemie/rest_api/routers/test_projects_cli_analytics.py` (list/detail/patch exposure by viewer role), `test_projects_router.py`, `tests/codemie/repository/test_application_repository_pagination.py` (mock-session, cannot prove SQL), `tests/codemie/service/project/test_project_visibility_service.py`. Framework: pytest, mock-session style. Gap: no test of a filter on `cli_analytics_enabled`, no DB-backed list test.

---

## 6. Risk Indicators

- Viewer-masked filter: a predicate that ignores the visibility rule lets a viewer infer hidden statuses from results (AC2). The predicate must match enabled only where the requester may see the status.
- Mock-session repository tests cannot prove the SQL predicate or the count/data agreement.
- Personal projects always false: never match the filter.
- Naming: "AI Attribution" is mapped to `cli_analytics_enabled` by user decision D1; `Usage Attribution` is a different feature.

---

## 7. Summary for Complexity Assessment

One repository, a router -> service -> repository chain with an established filter pattern. The setting is already returned to permitted viewers; the new part is a filter whose predicate must follow the per-viewer visibility rule, with no schema change. Test posture: field exposure covered, filter and SQL not. About 4 source files (router, service, repository and the policy module) and 4-5 test files.

---

## 8. Visibility scope (decision from the architecture review)

- `list_projects` in `routers/projects/crud.py` passes `is_admin=user.is_admin or user.is_auditor` into `_list_projects_sync`, then `ProjectVisibilityService.list_visible_projects_paginated`, then `ApplicationRepository.list_visible_projects_paginated(session, user_id, is_admin, ...)`. That flag decides which projects the viewer may see in the list, and it includes auditors.
- `cli_analytics_policy.can_view` grants the status only to `user.is_admin_or_maintainer` or `user.is_application_admin(project_name)`. Auditors are not allowed. The filter must not reuse `is_admin`, or an auditor could find hidden statuses through it.
- The router passes a separate scope parameter, defined only in `cli_analytics_policy.py`: a global flag (`is_admin_or_maintainer`) plus the viewer's `admin_project_names`. The predicate is `cli_analytics_enabled IS TRUE AND (global OR name IN admin_project_names)`. A missing or empty non-global scope matches nothing.
- The repository builds the count and the data statements separately, so the predicate is built once and applied to both.
- Query parameter: `cli_analytics_enabled` (boolean flag, default false), decision D6 of the story.

