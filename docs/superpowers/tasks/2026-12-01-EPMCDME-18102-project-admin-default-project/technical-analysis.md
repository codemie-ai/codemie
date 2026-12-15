# Technical Research

**Task**: project default-project membership admin (EPMCDME-18102)
**Generated**: 2026-12-01
**Research path**: codegraph

---

## 1. Original Context

Task statement (verbatim pointer): EPMCDME-18102 "Backend: project administrators set a project as the default of one or several members". Approved story, read in full: `C:\Users\Anton_Tomashevskyi\source\epam\docs\EPMCDME-18068\EPMCDME-18102 sdlc-story-story.md`. Only `codemie` changes; no schema change.

Story essentials (AC/NG/D):
- Story: a project administrator sets the project they administer as the default project of one member or several selected members, without User Management access.
- AC1 one member, previous default replaced, max one default. AC2 several members (1-100), each previous default replaced, response states how many were updated. AC3 request can only name the administered project. AC4 any listed user not a member -> whole request rejected, nothing changes. AC5 requester not administering -> rejected without confirming project/member existence. AC6 project without assigned budget, or budget management off, or personal project -> rejected. AC7 0 or more than 100 users -> rejected. AC8 budget allocation unchanged, next sign-in/request sees new default, each change audit-logged. AC9 platform default endpoint unchanged (admin/maintainer, free project choice, project admins refused). AC10 concurrent requests on the same member: exactly one default, rejected request leaves no member changed.
- NG1 no UI. NG2 no clearing by project admin. NG3 no budget change. NG4 platform endpoint unchanged. NG5 no reporting of current default.
- D1 project administrator = same people who can already manage members of that project. D2 IDP-managed mode: request accepted, as on the platform endpoint. D3 whole-request rejection on any invalid member. D4 max 100. D5 single member = list of one.
- Context claims: default stored per membership, one per user; platform endpoint admin/maintainer only; project-scoped member routes authorize project admins and hide existence; bulk member routes validate all then apply atomically; "assigned budget" = active project budget assignment only when budget management enabled; no default write checks it today.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: record a member's default project (one per user)**
- Storage `user_projects.is_default` (model `src/codemie/rest_api/models/user_management.py`, partial unique index `uix_user_projects_one_default`, name referenced as `_ONE_DEFAULT_INDEX` in `user_access_service.py`). No schema change needed for storage.
- `UserProjectRepository.set_default` `src/codemie/repository/user_project_repository.py:141`: `_lock_default_changes` (`:208`, `SELECT user.id ... FOR UPDATE` on the user row) -> `get_by_user_and_project` -> returns None if no membership -> unsets previous default and `flush()` first (index checked per statement) -> sets target; idempotent. Single-user only. `clear_default` `:179` takes the same lock.
- `UserAccessService.set_default_project(user_id, project_name, actor)` `src/codemie/service/user/user_access_service.py:129` -> `_change_default_project` `:150`: own `get_session()`, `require_active_user`, non-member -> 404 (`NO_PROJECT_ACCESS`), `IntegrityError` on the one-default index -> 409 "Default project changed concurrently", `StaleDataError/ObjectDeletedError` -> 404; commit per user; then `_invalidate_auth_cache` (-> `invalidate_user_from_cache`, `authentication_service.py:72`) and a `logger.info("default_project_set: actor_user_id..., target_user_id..., project_name=..., domain=user_management")`. No role check. No multi-user variant. Personal project membership qualifies (docstring).
- Platform route `PUT /v1/admin/users/{user_id}/projects/{project_name}/default` `src/codemie/rest_api/routers/user_management_router.py:396`; guard `admin_or_maintainer_access_only`; no `require_no_idp_lock` (other mutations in that router carry it, e.g. `:208,284...`). Sole caller of `set_default_project` service method; tests `tests/codemie/rest_api/routers/test_user_management_router_default_project.py` (`:74-85` pin admin/maintainer-only), `tests/codemie/service/user/test_user_access_service_default_project.py`, `tests/codemie/repository/test_user_project_repository_default.py`.
- Readers of stored default: `resolve_membership_default` / `resolve_default_project` (`src/codemie/rest_api/security/user.py`, ~`:52,:100`), budget attribution `src/codemie/service/budget/attribution_resolver.py:135-194` (`FallbackKind.DEFAULT_PROJECT`), `llm_factory.py:635`, `user_access_service.get_user_projects_list`. A new write path is read identically.
- Audit: the existing default change is a log line only; no activity event exists for it. `UserManagementEvent` (`src/codemie/service/activity/activity_models.py:98`) has no default-project member; `activity_event_repository.insert(ActivityEventCreate(domain=USER_MANAGEMENT, ...), session)` is the structured audit used by bulk membership (see B).

**Purpose B: let a project administrator act on a project's members**
- `_authorize_project_access` `src/codemie/rest_api/routers/projects/_common.py:46`: loads project (`application_repository.get_by_name`), deleted/missing -> 404, `Ability(user).can(Action.WRITE, project)` else 404 "Project not found" (existence hidden, logs `project_authorization_failed`). It has NO feature-flag check.
- `Application.is_managed_by(user)` `src/codemie/core/models.py:478`: `user.is_admin_or_maintainer or name in user.admin_project_names`. `Application.ProjectType.PERSONAL` `:408`.
- Bulk precedent `DELETE /projects/{projectName}/assignments` `src/codemie/rest_api/routers/projects/membership.py:252` (user_id query list 1-100, `Depends(_authorize_project_access)`, `Depends(require_no_idp_lock)`, sync `def`, one `get_session()`, service call then `session.commit()`, then `refresh_member_shares`). Service `ProjectAssignmentService.bulk_remove_users_from_project` `src/codemie/service/project/project_assignment_service.py:585`: reject personal project (`_reject_if_personal_project`), duplicate ids -> 400, UUID format check, `user_repository.get_existing_user_ids` -> 404 for unknown, `user_project_repository.get_by_users_and_project` (`user_project_repository.py:489`) -> 404 for non-members, then per-record change + `activity_event_repository.insert(...USER_PROJECT_REMOVED...)`, one flush. Result models `BulkAssignmentRequest/ResultItem/Response` `src/codemie/rest_api/models/project.py` (~`:326-367`); result `action` literal has no default-project value (per prior analysis, not re-opened).
- Alternate project-admin test `user.is_application_admin(project_name)` (`security/user.py`, ~`:202`), used by `project_budget_router._can_manage_project_budget_members`.

**Purpose C: know whether a project has an assigned budget**
- `project_budget_assignment_repository.get_active_for_project(session: AsyncSession, project_name)` `src/codemie/repository/project_budget_repository.py:157` (soft-delete `deleted_at IS NULL`; callers only in `project_budget_service.py`); `get_assigned_budget_summaries_for_projects` `:210` (also joins `Budget.deleted_at IS NULL`; used by `project_spending_service.py`); `get_active_for_projects` `:195`.
- Gate: `is_budget_management_enabled()` `src/codemie/service/budget/feature_gate.py:33` (`customer_config.is_feature_enabled("budgetManagement")`), `ensure_budget_management_enabled` (403), `budget_management_guard` dependency list. List/detail project responses use `is_budget_management_enabled()` (`routers/projects/crud.py`, `list_projects`, `get_project_detail:355`) and the list exposes `budgets` (`models/project.py:162`).
- Sync/async bridge precedent in the membership path: `ProjectAssignmentService._run_budget_provider_coro` (`project_assignment_service.py:68`) runs a coroutine from a sync route thread via `asyncio.run_coroutine_threadsafe` on `get_main_event_loop()` (30 s timeout, fail-open) and `refresh_member_shares` `:96` uses `get_async_session()`. Async routers (e.g. `get_project_detail`, `crud.py:317`) call sync code through `asyncio.to_thread`. No existing default-project write checks the assigned budget.

**Other touched code**: `src/codemie/service/activity/activity_models.py` (event constants), `src/codemie/rest_api/routers/projects/__init__`/router registration (not opened).

### Decisions Already in the Code
- Authorization lives in router dependencies; service layer trusts the caller (`_change_default_project` has no role check).
- Project-scoped writes: `/projects/{projectName}/...` + `_authorize_project_access` -> 404 on denial. Platform writes: `/v1/admin/users/...` + `admin_or_maintainer_access_only`.
- Non-member -> 404 in service; concurrent default race -> 409; cache invalidation per user after commit; default writes lock the user row (`FOR UPDATE`), not the project.
- Bulk convention: validate everything first, then change in one session/transaction, one commit in the router; fail-open post-commit side effects.
- IDP lock: membership mutations carry `require_no_idp_lock`; the default route does not (D2 matches the platform default route, differs from bulk membership routes).
- Data direction: budget assignment is exposed through async repositories (AsyncSession) while membership/default code is sync (Session).

### Task Statements Checked Against the Code
- "Platform endpoint restricted to admins and maintainers; project admins refused": holds (`user_management_router.py:396-401`; test `:74-85`).
- "Project-scoped member routes authorize project admins and hide existence": holds (`_common.py:46-68`).
- "Existing bulk member routes validate every user first and apply atomically": holds for removal (`project_assignment_service.py:585`); assignment bulk (up to 1000) not re-read.
- "Assigned budget = active assignment, only when budget management enabled; no default write checks it": holds (`feature_gate.py:33`, `project_budget_repository.py:157`; `set_default` paths have no check).
- D1 "same people who can already manage members": holds for `Ability WRITE` in `_authorize_project_access`; a second predicate `is_application_admin` exists (budget members router), and `Application.is_managed_by` (admin_project_names). Keeps two predicates in play.
- D2 "IDP-managed accepted as on platform endpoint": holds (no `require_no_idp_lock` on `:396`). The other project member routes block with 403 in IDP mode.
- AC8 "recorded in the audit log": existing default change writes only a `logger.info`; structured activity events exist for membership changes but no default event constant. Not contradicted, form unspecified.
- Prior product-owner analysis said `_authorize_project_access` has an `ENABLE_USER_MANAGEMENT` check (400) and that the platform route is gated by it: contradicted. The identifier does not occur anywhere under `src` (latest commit b27bf5ece "Remove leftover ENABLE_USER_MANAGEMENT references"; `_common.py` shows no such check).
- "Personal project rejected": personal type detectable via `Application.project_type == PERSONAL` (`models.py:408`); `bulk_remove` already rejects via `_reject_if_personal_project`.

### Consumers of Changed Contracts
- `UserAccessService.set_default_project` / `_change_default_project`: callers in `user_management_router.py` only (set and clear); shared by clear route.
- `UserProjectRepository.set_default`: only `user_access_service.py`; tests `test_user_project_repository_default.py`.
- `_authorize_project_access`: shared by all `/projects/{projectName}/...` write routes (membership.py and others); unchanged if reused.
- Stored default readers (`resolve_membership_default`, `attribution_resolver`, `llm_factory`, `get_user_projects_list`) are unaffected by a new writer of the same column.
- `invalidate_user_from_cache`: 14 callers; per-user, thread-safe-by-GIL dict pop.
- New external contract for `codemie-ui` (endpoint + shape): no existing consumer.

### Architecture and Layers Affected
- Router (`routers/projects/membership.py` neighbourhood), request/response models (`rest_api/models/project.py`), service (`service/user/user_access_service.py` and/or `service/project/project_assignment_service.py`), repository (`user_project_repository.py`), budget read (`project_budget_repository.py`, `feature_gate.py`), activity/audit (`activity_models.py`, `activity_event_repository`).

### Integration Points
- Postgres sync session (`get_session`) and async session (`get_async_session`); auth cache; customer config feature flag; activity event table.

### Patterns and Conventions
- Static-method service classes with singleton instance; `ExtendedHTTPException(code, message, details, help)`; sync `def` routes with `Depends`; log format `event: actor_user_id=..., target_user_id=..., domain=user_management`; guides `.ai-run/guides/api/rest-api-patterns.md`, `endpoint-conventions.md`, `architecture/service-layer-patterns.md`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/api/rest-api-patterns.md`, `api/endpoint-conventions.md`, `architecture/service-layer-patterns.md`, `integration/budget-attribution.md` exist (not read in full); relevant to route shape, service layering and the default-project fallback semantics.

### Architectural Decisions
- Comment in `set_default_project` docstring: personal project may be default; no personal guard because default flag changes no membership. Comment in `set_default` on flush ordering for the partial unique index.

### Derived Conventions
- See Patterns above.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/rest_api/routers/test_user_management_router_default_project.py`, `tests/codemie/service/user/test_user_access_service_default_project.py`, `tests/codemie/repository/test_user_project_repository_default.py`.
- `tests/codemie/rest_api/routers/test_projects_router.py`, `test_projects_router_idp_guard.py`, `tests/codemie/service/project/test_project_assignment_service.py`, `tests/codemie/repository/test_project_budget_repository.py`.

### Testing Framework and Patterns
- pytest; router tests call endpoint functions directly with mocked services and inspect `router.routes` for guards.

### Coverage Gaps
- No test of a project-admin default path, a multi-user default write, or an assigned-budget check on a default write.

---

## 5. Configuration and Environment

### Environment Variables
- `IDP_MANAGED_ENABLED` (read by `require_no_idp_lock`, `idp_lock.py:38`). `ENABLE_USER_MANAGEMENT`: not present in `src`.

### Configuration Files
- Customer config feature `budgetManagement` via `customer_config.is_feature_enabled` (`feature_gate.py`).

### Feature Flags and Deployment Concerns
- No migration required (existing column and index).

---

## 6. Risk Indicators

- Two project-admin predicates (`Ability WRITE` via `_authorize_project_access`, `Application.is_managed_by`, `is_application_admin`); D1 depends on which is reused (`_common.py:65`, `models.py:478`).
- Speculative: all-or-nothing multi-user write across per-user `FOR UPDATE` locks needs a deterministic lock order to avoid deadlocks between concurrent bulk calls (AC10); existing single-user path commits per user in its own session (`user_access_service.py:150`), so it cannot be reused as-is for atomicity.
- Speculative: the 409 unique-index race must roll back the whole request, unlike the single-user path that rolls back only its own session.
- Assigned-budget check uses an async repository from a sync route; precedent is `_run_budget_provider_coro` (fail-open on timeout, which would be wrong for a gate) or `asyncio.to_thread` in an async route (`crud.py:345`).
- The "has an assigned budget" definition differs between `get_active_for_project` (assignment rows only) and `get_assigned_budget_summaries_for_projects` (also requires non-deleted Budget).
- Audit form for AC8 is unspecified: no default-project activity event exists; only a log line.
- Existing mechanism kept in place: platform default route + `UserAccessService.set_default_project` (NG4/AC9, see Task Statements); consumers listed under Consumers of Changed Contracts.
- Prior analysis claim about `ENABLE_USER_MANAGEMENT` is stale; do not carry it into the spec.
- IDP mode is accepted here, whereas sibling member routes block it: inconsistency to state explicitly in tests.
- Platform route tests pin admin/maintainer-only (`test_user_management_router_default_project.py:74-85`); must keep passing.

---

## 7. Summary for Complexity Assessment

The change touches the router, model, service, repository, budget-read and audit layers in the single `codemie` repo, with no schema or migration. The single-user write (lock, unset-then-set, 404/409, cache invalidation, log line) and the project-scoped bulk template (authorize dependency, validate-all-then-apply, 1-100 limit, activity events) both exist; the combination (multi-user, all-or-nothing, project-admin authorized, budget-gated) does not.

Novelty is moderate: the multi-user atomic default write and the budget gate from a sync route have no exact precedent, though a thread-to-main-loop bridge is already used in the membership service. The prior analysis's `ENABLE_USER_MANAGEMENT` claim is outdated, which simplifies the guard. Tests exist for the single-user path and bulk membership but none for project-admin default, multi-user default or the budget gate.

Key risks: authorization predicate choice, lock ordering and whole-request rollback under concurrency, the sync/async budget read, and an unspecified audit form.

---

## 8. External References

- `C:\Users\Anton_Tomashevskyi\source\epam\docs\EPMCDME-18068\EPMCDME-18102 sdlc-story-story.md`: resolved, read in full (content under Section 1).
- `...\EPMCDME-18102 sdlc-analysis-technical-analysis.md`: resolved, read; used as starting point and re-verified; one claim contradicted (`ENABLE_USER_MANAGEMENT`).
- Parent-level `18068 sdlc-analysis-technical-analysis.md` / `18068 sdlc-story-story.md`: not opened; the sliced analysis and the story carry the needed facts (parent D1/D3/D9/D10 are quoted in the story's decisions).
