# EPMCDME-16078 — Backend spec: scope the users list to the caller's projects

Part of EPMCDME-16078 (project managers see service accounts of their project with budgets and analytics). The full design, including the UI (Members tab categories, service-account badge, single and bulk "View analytics"), lives in the frontend repo: `codemie-ui/docs/superpowers/tasks/2026-10-20-epmcdme-16078-service-accounts-budgets/spec.md`.

## Why the backend changes at all

Almost everything the story needs already exists server-side:
- Service accounts are ordinary users (`users.user_type = 'service_account'`) with ordinary `user_projects` rows.
- `GET /v1/admin/users` already filters by `{"projects":[P],"user_type":"service_account"}` and returns `user_type`.
- `GET /v1/analytics/project-member-spending`, the project-budget endpoints and the Elasticsearch analytics are already scoped to projects the caller administers.

One gap breaks AC4 ("a project manager cannot view service accounts of a project they do not manage") and AC5:
- `GET /v1/admin/users` (`src/codemie/rest_api/routers/user_management_router.py:121`) depends only on `authenticate`. Its docstring says "SuperAdmin, ProjectAdmin, or Auditor access", but any signed-in user can call it with `filters={"projects":["<any project>"]}` and get that project's members, service accounts included. Only the per-row project names are hidden (`filter_visible_projects_from_map`).

## Requirement

When the caller is **not** admin, maintainer or auditor and `filters.projects` names a project the caller is **not a member of**, respond **403**.

- Member (not project admin) is the bar because the Members tab is visible to every project member and calls this endpoint with `projects=[P]` — must not regress.
- When the caller is not admin/maintainer/auditor and `filters.user_type == "service_account"` with **no** `projects` filter, respond **403** (otherwise any signed-in user could enumerate every service account's name and email).
- Requests **without** a `projects` filter (and without `user_type=service_account`) stay allowed: the "Add user" email autocomplete (`UserEmailAutocomplete` → `GET /v1/admin/users?search=`) relies on it. Per-row project visibility stays as today.
- Admin, maintainer and auditor: unchanged (any project).
- No new roles, no response-shape changes.

## Out of scope
- Restricting unfiltered search further (separate decision; affects user pickers).
- `user_type` re-sync on later logins, Keycloak `applications` → membership after first login.

## Optional tidy
- `_validate_user_type` (`src/codemie/service/user/user_management_service.py:1031-1054`) accepts `service_account` (it checks `VALID_USER_TYPES`) but its error says "must be either 'regular' or 'external'". Align the message with the actual rule.

## Acceptance
| Case | Expected |
|---|---|
| Regular user, `projects=[own project]` | 200 (members listed) |
| Regular user, `projects=[foreign project]` | 403 |
| Regular user, `projects=[own, foreign]` | 403 |
| Project admin of P, `projects=[P]`, `user_type=service_account` | 200, only P's service accounts |
| Admin / maintainer / auditor, any project | 200 |
| Any user, no `projects` filter (search) | 200 (unchanged) |
| Regular user, `user_type=service_account`, no `projects` | 403 |
| Admin / maintainer / auditor, `user_type=service_account`, no `projects` | 200 |
