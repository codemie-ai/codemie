# EPMCDME-16078 — Backend plan

Spec: `spec.md` (this directory). Frontend plan: `codemie-ui/docs/superpowers/tasks/2026-10-20-epmcdme-16078-service-accounts-budgets/plan.md`.
Branch: `EPMCDME-16078_service-accounts-budgets` (from `origin/main`). Commits: `EPMCDME-16078: <description>`.

Guides to load first: `.ai-run/guides/development/security-patterns.md`, `.ai-run/guides/testing/testing-patterns.md`, `.ai-run/guides/quality-gates.md`.

## Task 1 — Project-scope guard in `list_users`

Test-first: yes — non-privileged caller filtering by a project they are not a member of gets 403 (currently 200).

- `src/codemie/service/user/user_management_service.py`, `list_users` (~line 352), next to the existing `platform_role == PlatformRole.ADMIN` guard:
  - If `not is_privileged` and `resolved_filters.projects`:
    - `member_projects = user_project_repository.get_project_names_for_user(session, requesting_user_id)` (already used by the admin-role guard — reuse one lookup for both checks).
    - Any requested project not in `member_projects` → `ExtendedHTTPException(code=403, message="Access denied: you can only list members of your projects")`.
  - If `not is_privileged` and `resolved_filters.user_type == SERVICE_ACCOUNT_USER_TYPE` and no `projects` → 403 `"Access denied: service accounts can only be listed by project"`. Compare case-insensitively with the stored value only if `user_type` filter matching in `user_repository` is case-insensitive (check `_apply_filters`).
- Thread a new keyword-only `is_privileged: bool = False` parameter through `list_users_with_flow` → `list_users`. Default `False` fails closed. `is_project_admin` cannot stand in for it: the router sets it for project admins and auditors alike.
- Existing callers: only the router calls `list_users_with_flow`. About 20 service tests call `list_users` directly (`..._list_users_filter.py`, `..._projects.py`, `..._effective_default.py`). Those that pass `projects` with `is_project_admin=False` and expect success will now get 403, so update them (pass `is_privileged=True` or mock membership). Run all three files, not only the new tests.
- `src/codemie/rest_api/routers/user_management_router.py:162`: pass `is_privileged=user.is_admin_or_maintainer or getattr(user, "is_auditor", False)`; keep `is_project_admin` as is (it still drives per-row project visibility).

Tests:
- `tests/codemie/service/user/test_user_management_service_list_users_filter.py`: foreign project → 403; own project → OK; mixed own+foreign → 403; privileged + foreign → OK; no projects filter → OK; `user_type="service_account"` + own project → only service accounts.
- `tests/codemie/rest_api/routers/test_user_management_router_authorization.py`: router passes `is_privileged` correctly for admin, maintainer, auditor, project admin, regular user.

## Task 2 — (optional) align `_validate_user_type` message

Test-first: yes — invalid value error details list regular, external and service_account.

- `src/codemie/service/user/user_management_service.py:1050-1055`: build the message from `VALID_USER_TYPES` (reuse `_describe_valid_user_types` from `rest_api/security/user_type_validator.py` or equivalent).
- No existing test asserts the old text (`test_user_management_service_field_editability.py:423` only checks `"Invalid user_type"`), so add one new assertion.
- `_describe_valid_user_types` is module-private; importing it across modules is acceptable here, or build the string inline from `sorted(VALID_USER_TYPES)`.

## Verification
1. `make ruff` and targeted pytest for the two test files (exact commands in `.ai-run/guides/quality-gates.md`).
2. Manual, local mode (`IDP_PROVIDER=local`, `ENABLE_USER_MANAGEMENT=true`):
   - user not in `cost-management`: `GET /v1/admin/users?filters={"projects":["cost-management"]}` → 403; `GET /v1/admin/users?search=adm` → 200.
   - project admin of `cost-management`: same filter with `"user_type":"service_account"` → 200 with the service account only.
3. UI regression (with frontend branch): Members tab loads for a plain member and a project admin; "Add user" autocomplete works.
