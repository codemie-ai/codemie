# EPMCDME-18060 AI Attribution tri-state filter on GET /v1/projects Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `GET /v1/projects?cli_analytics_enabled=true|false` returns only projects with that setting value whose status the requester may see; absent means no filter.

**Architecture:** `cli_analytics_policy` owns one scope object; the response mask (`can_view`) and the SQL predicate both derive from it. The scope is passed as its own parameter router -> service -> repository, never folded into `is_admin` (which includes auditors). The predicate is built once and applied to both count and data statements.

**Tech Stack:** FastAPI, SQLModel/SQLAlchemy, pytest (SQLite helper `tests/codemie/service/project/registration_db.py` for DB-backed tests).

**Spec:** `docs/superpowers/tasks/2026-11-30-ai-attribution-list-api/spec.md`

Commit per task using the repository's existing convention, with prefix `EPMCDME-18060: `. New files carry the Apache header (copy from `cli_analytics_policy.py`). Locate code by symbol; line numbers may be stale. Run tests with `--skip-enterprise` per `.ai-run/guides/testing/testing-patterns.md`.

## Global Constraints

- Param: `cli_analytics_enabled: bool | None = Query(None)`; absent = no filter, `true` = enabled, `false` = disabled; `false` never means "no filter".
- Predicate: `cli_analytics_enabled IS <value> AND scope`; scope required when filter set; empty or missing non-global scope -> constant false (`sqlalchemy.false()`), never an empty `IN`.
- Scope is never folded into `is_admin`. No schema change, migration, index, response-model change, SDK change.

## Review Focus

- Project admin who is not a member of the project they administer: must still match (Task 4 test).
- Auditor with `true` and with `false`: empty, total 0 (Tasks 3, 4).
- `true` and `false` disjoint, union equals unfiltered in-scope set (Task 4).
- Scope missing / empty with filter set: nothing returned (Tasks 2, 4).
- Personal project (always disabled): matches `false` only inside scope, never `true` (Task 4).

### Task 1: Scope object in the policy module

**Files:** modify `src/codemie/service/project/cli_analytics_policy.py`; extend `tests/codemie/service/project/test_cli_analytics_policy.py`.

**Interfaces:**
- Produces: `CliAnalyticsScope(global_view: bool, project_names: frozenset[str])` (frozen dataclass) with `allows(project_name: str) -> bool`; `view_scope(user: User) -> CliAnalyticsScope`.

- [ ] Add the dataclass and `view_scope`: `global_view = user.is_admin_or_maintainer`, `project_names = frozenset(user.admin_project_names or [])`; `allows` = `global_view or name in project_names`.
- [ ] Rewrite `can_view` to delegate to `view_scope(user).allows(name)`; `visible_value` behavior unchanged. Update module docstring: auditors never get the scope.

Test-first: yes — unit test: `view_scope` for admin, maintainer, project admin, auditor, plain user; and for each user over several names `scope.allows(n) == (visible_value(user, n, True) is not None)`.

### Task 2: Tri-state predicate in the repository

**Files:** modify `src/codemie/repository/application_repository.py` (`list_visible_projects_paginated`, new `_apply_cli_analytics_filter` beside `_apply_cost_center_filter`); extend `tests/codemie/repository/test_application_repository_pagination.py`.

**Interfaces:**
- Consumes: `CliAnalyticsScope` (Task 1).
- Produces: `list_visible_projects_paginated(..., cli_analytics_enabled: bool | None = None, cli_analytics_scope: CliAnalyticsScope | None = None)`; `_apply_cli_analytics_filter(statement, enabled: bool | None, scope: CliAnalyticsScope | None)`.

- [ ] `_apply_cli_analytics_filter`: no-op only when `enabled is None`. Otherwise `where(Application.cli_analytics_enabled.is_(enabled))`, plus nothing more if `scope.global_view`, `Application.name.in_(scope.project_names)` if the set is non-empty, else `where(false())` (also when scope is None).
- [ ] Apply it to both the count and the data statement, built once (D5). Prefer extracting the shared filter chain (search, visibility, budget, cost center, new filter) into one private method used by both; ordering and pagination stay in the data path.

Test-first: yes — mock-session test: with `True` and with `False` the clause is on both statements; with `None` no clause is added; with scope None or empty non-global the statements carry a constant-false clause.

### Task 3: Router and service wiring

**Files:** modify `src/codemie/rest_api/routers/projects/crud.py` (`list_projects`, `_list_projects_sync`); modify `src/codemie/service/project/project_visibility_service.py` (`list_visible_projects_paginated`); update `tests/codemie/rest_api/routers/test_projects_cli_analytics.py`, `test_projects_router.py`, `test_projects_router_auditor.py`, `test_projects_spending_wiring.py`, `tests/codemie/service/project/test_project_visibility_service.py`.

**Interfaces:**
- Consumes: `view_scope`, repository signature (Tasks 1-2).

- [ ] Router: add `cli_analytics_enabled: bool | None = Query(None, description=...)` next to `has_assigned_budgets`; pass it and `cli_analytics_scope=view_scope(user)` through `_list_projects_sync`. Leave `is_admin=user.is_admin or user.is_auditor` untouched.
- [ ] Service: add both parameters, forward to the repository. `_with_visible_cli_analytics` stays the response mask.

Test-first: yes — router test: `?cli_analytics_enabled=false` reaches the service as `False` (not `None`), absent reaches as `None`, auditor gets `global_view=False` and empty names, admin `global_view=True`. Fix kwargs pinned in the other listed tests.

### Task 4: DB-backed tests (SQLite)

**Files:** create `tests/codemie/repository/test_application_repository_cli_analytics_filter.py` (Apache header); extend `tests/codemie/service/project/registration_db.py` (`add_project(..., cli_analytics_enabled: bool = False)`, and create `UserProject.__table__` alone, restoring cleared schema as `restore` does).

**Interfaces:**
- Consumes: repository and `view_scope`; session pattern of `test_project_registration_lifecycle.py` (`create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})`).

- [ ] First check the helper can execute the paginated statement (search ordering uses `case`/`coalesce`). If it cannot, stop and return to the caller: fallback is a real Postgres (+1 size point).
- [ ] Seed enabled A, enabled B, disabled C, a personal project (disabled), `UserProject` membership rows. Role matrix (global admin, maintainer, project admin of A, auditor with `is_admin=True`, member) x {`True`, `False`, `None`}: assert the exact returned names. Walk all pages with a small `per_page` and assert `total` equals collected rows. Assert `True` and `False` results are disjoint and their union equals the unfiltered result within scope.
- [ ] Cases: project admin of A who is not a member of A still gets A; filter set with empty non-global scope and with `None` scope returns nothing, total 0; combination with `search`, `cost_center_ids`, and assigned-budget filter; flip a project's setting and re-query (AC5); personal project matches `False` only for global scope.
- [ ] AC12: for the same matrix, a project gets a status key via `visible_value` exactly when it appears in the filtered result for some value of the filter.

Test-first: yes — tests fail until Tasks 1-3 land (run last, written against the final signatures).
