# EPMCDME-18060: AI Attribution filter on GET /v1/projects — Spec

Story: `story.md` (D1–D6 settled; D3 and NG2 superseded by the user, see Decisions). Repository: codemie only.

## Intent

Let `GET /v1/projects` return only projects with AI Attribution (the `cli_analytics_enabled` setting) enabled, or only projects with it disabled, filtered in SQL before paging so totals and pages stay right. The filter matches only projects whose status the requester may see.

## Behavior

- New query param `cli_analytics_enabled: bool | None = Query(None)`, tri-state (style of `has_assigned_budgets`, `routers/projects/crud.py`). This is the contract the UI story depends on:
  - absent: no filter, result identical to today (story AC3).
  - `true`: only projects with the setting enabled that the requester may see.
  - `false`: only projects with the setting disabled that the requester may see. `false` never means "no filter".
- When set, both the count and the data statements use the same predicate, built once (story AC1, AC4; D5): `cli_analytics_enabled IS <value> AND scope`. The column is non-null, default false.
- Scope: one object built in `service/project/cli_analytics_policy.py` (global flag `is_admin_or_maintainer` plus the viewer's `admin_project_names`). `can_view` delegates to it, so the response mask (`_with_visible_cli_analytics`) and the filter share one rule (D4).
- The same scope object is passed router -> `ProjectVisibilityService.list_visible_projects_paginated` -> `ApplicationRepository.list_visible_projects_paginated` as its own parameter, never folded into `is_admin`, which includes auditors (`crud.py` `is_admin=user.is_admin or user.is_auditor`).
- `false` is limited by the same scope as `true`; otherwise `true` plus `false` together would reveal which hidden projects are enabled. Global admin and maintainer: all projects. Project admin: only projects they administer. Auditor, member, user without admin projects: empty result, total 0 (story AC2, AC8, AC6).
- Fail closed: the scope is required when the filter is set. An empty non-global scope, or a missing scope, yields a constant false predicate, not an unchanged statement and not an empty `IN`.
- Personal projects are always disabled, so they match `false` only when inside the requester's scope, and never match `true` (analysis, Existing Implementations).
- Combines with search, cost center and assigned-budget filters by AND (story AC4). The setting is read live, no caching (story AC5).
- Response shape unchanged. The status key is omitted for viewers who may not see it, filtered or not (story AC7).

## Acceptance criteria

- AC1: With `true`, only enabled projects are returned, across all pages; with `false`, only disabled ones. In a quiescent database total equals the row count over all pages (story AC1).
- AC2: Projects whose status the requester may not see (auditor, admin of another project) are excluded, for `true` and for `false` (story AC2).
- AC3: With the parameter absent, results are unchanged (story AC3).
- AC4: The filter combined with search, cost center or assigned-budget filters satisfies all of them (story AC4).
- AC5: Changing the setting is reflected on the next filtered request (story AC5).
- AC6: No match gives an empty list and total 0, not an error (story AC6).
- AC7: Projects the requester may not see still carry no status key, whether the parameter is absent, `true` or `false` (story AC7).
- AC8: Auditor and ordinary member with `true` or `false` get an empty list and total 0 (story AC8).
- AC9: Global admin and maintainer get all projects matching the value. A project admin gets only matching projects they administer.
- AC10: `false` returns only disabled projects in scope and never acts as "no filter"; `true` and `false` for the same requester are disjoint and together equal the unfiltered visible set within scope.
- AC11: A database-backed test proves the filter against real SQL, not a mock session.
- AC12: The mask and the filter agree: the same role matrix run through both gives a status key for a project exactly when the filter can match it.

## Tests

Pytest, mirroring existing files. Role matrix: global admin, maintainer, project admin, auditor, member, each x {`true`, `false`, absent}.

- DB-backed list test using the SQLite helper `tests/codemie/service/project/registration_db.py` (real `Application` table). It covers the matrix, count equals data across pages, combination with search, cost center and budget filters, personal projects, and the setting flip.
- DB-backed test of the same matrix through both the mask and the filter (AC12).
- Repository-level DB test: filter set with an empty non-global scope and with a missing scope returns nothing (constant false).
- DB test case: a project admin who is not a member of a project they administer (see Risks).
- Update router tests (`test_projects_router.py`, `test_projects_cli_analytics.py`, `test_projects_router_auditor.py`) for the param and scope wiring, the service test, and the mock-session repository pagination test for the new signature.
- New files carry the Apache copyright header.

## Decisions

- Query param named `cli_analytics_enabled` — user (D6)
- Setting "AI Attribution" is the per-project CLI Analytics setting — user (D1)
- Projects whose status the requester may not see are not matched, and their status is never returned — user (D2)
- Tri-state `bool | None` over an enabled-only flag: absent = no filter, `true` = enabled, `false` = disabled; supersedes story D3 and NG2 and the Jira line "default false / disabled filter out of scope" — user
- Disabled-only (`false`) limited by the same scope as `true` over an unrestricted disabled filter — user
- Scope is one object in `cli_analytics_policy`, `can_view` delegates to it, passed as its own parameter and never folded into `is_admin` — user, answers AR-1
- Required scope, constant false predicate for empty or missing non-global scope — user, answers AR-2
- Predicate built once and applied to both the count and data statements — D5
- Row predicate in SQL over a post-query Python filter: required for correct totals and paging
- No index on `cli_analytics_enabled` and no migration over adding one: the filter runs after the visibility restrictions on a small `applications` table (assumption, no measurement)
- SDK `list_projects` left unchanged over adding the param, as NG4 states

## Non-goals

- NG1: No screen change; the column and filter control belong to the UI story. (story NG1)
- NG3: No change to who may see or change a project's status. (story NG3)
- NG4: No change to the Python SDK or its test harness. (story NG4)
- No schema change, Alembic migration or index.
- No change to the response model or to the detail, create and patch endpoints.
- No "any" or combined filter beyond the tri-state parameter.

## Risks

- Mock-session tests cannot prove the SQL, so the DB-backed tests are mandatory. A SQLite pass does not prove Postgres SQL.
- Plan note: run the SQLite helper on the paginated statement first (search ordering uses `case`/`coalesce`). If it cannot run it, fall back to a real Postgres (+1 size point).
- Plan note: `admin_project_names` and the membership visibility condition are ANDed, so a project admin who is not a member could be dropped. Check and cover with a DB test.
- Plan note: AC1 holds in a quiescent database; the count and data statements are separate reads.
- `IN` over `admin_project_names` for a project admin with many projects: expected small, not measured.
