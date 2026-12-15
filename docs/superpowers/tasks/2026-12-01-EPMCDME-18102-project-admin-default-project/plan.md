# EPMCDME-18102 Project admin sets default project for members - Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** `POST /v1/projects/{projectName}/assignments/default` lets a project administrator make the path project the default of 1-100 members, all-or-nothing.

**Architecture:** Thin route in `routers/projects/membership.py` calls one async `ProjectAssignmentService` method that owns the budget gate, the write (in `asyncio.to_thread`) and the count. The write reuses `UserProjectRepository.set_default` per user (sorted ids, one session, one commit). No schema change, no activity event.

**Tech Stack:** FastAPI, SQLModel (sync Session for the write, AsyncSession for the budget read), pytest.

**Spec:** `docs/superpowers/tasks/2026-12-01-EPMCDME-18102-project-admin-default-project/spec.md`

Commit per task using the repository's existing convention (`EPMCDME-18102: Capital sentence`). Do not commit unless the user asks.

## Global Constraints

- Route: `POST /projects/{projectName}/assignments/default` (the `/v1` prefix comes from the router, as for sibling routes); body `user_ids` 1-100; response `{"project": <name>, "updated": <count>}`.
- Authorization: `Depends(_authorize_project_access)` only (404 "Project not found" for everyone else). No `require_no_idp_lock`. Do not use `is_managed_by` / `is_application_admin`.
- Gate order after authorization: budget management enabled (else 403 via `ensure_budget_management_enabled`) -> project not `Application.ProjectType.PERSONAL` (else 400) -> `project_budget_assignment_repository.get_active_for_project(session, project_name)` returns a non-empty list (else 400). Any exception from the read rejects (fail closed). Never use `_run_budget_provider_coro`. No timeouts added.
- Validation: duplicate ids 400, malformed ids 400 (as `bulk_remove_users_from_project`, `project_assignment_service.py:585`); `require_active_user` per user (404 unknown, 409 deactivated); non-member 404 with the same message as unknown user and no ids in details.
- Write: validate all first, sort ids ascending, `UserProjectRepository.set_default` per user, one commit; `None` result rolls back all; unique-index `IntegrityError` (`_ONE_DEFAULT_INDEX`) -> 409; `StaleDataError/ObjectDeletedError` -> 404.
- Not modified: `UserProjectRepository.set_default`, `UserAccessService.set_default_project`, platform route, `UserManagementEvent`, no activity event.
- After commit: `invalidate_user_from_cache` per listed user and one `default_project_set: actor_user_id=..., target_user_id=..., project_name=..., domain=user_management` log line per user (same format as `user_access_service.py:169-171`). Already-default members are counted, invalidated, logged.
- The async session used for the budget read must be closed before `asyncio.to_thread` is called.

## Review Focus

- Duplicate or malformed ids: 400, nothing changes (Task 2).
- Unknown user and non-member return identical 404 body, no ids leaked (Task 2).
- Budget read raises: request rejected, no write (Task 2).
- Failure on the Nth user (None result or IntegrityError): rollback of earlier users, no cache invalidation or log lines (Task 3).
- Unauthorized caller gets the same 404 whether the project or members exist (Task 4).
- Baseline diff (Task 5) contains only the new path and its two schemas.

## Verified Test Impact

- `tests/codemie/rest_api/security/test_idp_sync_guard_routes.py` asserts `report["not_refused"] == []` from `idp_sync_guard` (`tests/codemie/rest_api/router_guards/app_probe.py:95-149`). The probe walks every `APIRoute` (outside `/v1/idp-sync/`) that statically depends on `authentication.authenticate` and requires a 403 for the IdP-sync service account. It does not look for `require_no_idp_lock`. The new route is covered automatically, with no list to edit, provided it depends on `authenticate` statically (Task 4 acceptance). A route that only calls `authenticate` inside the handler would be skipped by the probe. The absence of `require_no_idp_lock` (story D2) is unrelated to this test.
- `tests/codemie/rest_api/routers/test_assistant_mcp_secrets_wiring.py` only enumerates routes whose 2xx response schema reaches `MCPServerDetails` (`_routes_reaching_mcp_server_details` / `_unaccounted_routes`, lines 591-628). The new response `{project, updated}` does not reach it. No impact, no step.
- Both tests consume `load_guarded_app_dump()` (`router_guards/guarded_app.py`), i.e. the same app build the regenerated baseline in Task 5 is based on.

---

### Task 1: Request and response models

**Files:**
- Modify: `src/codemie/rest_api/models/project.py` (next to `BulkAssignmentRequest`, ~`:326-367`)
- Test: `tests/codemie/rest_api/models/test_project_default_models.py` (create; match the existing models test dir)

**Interfaces:**
- Produces: `BulkSetDefaultRequest(user_ids: list[str])` with `min_length=1`, `max_length=100`; `BulkSetDefaultResponse(project: str, updated: int)`.

- [ ] **Step 1: Write failing tests**: `test_request_rejects_empty_list`, `test_request_rejects_101_ids`, `test_request_accepts_1_and_100_ids`, `test_response_shape` (dump equals `{"project": "p", "updated": 2}`).
- [ ] **Step 2: Run** `pytest tests/codemie/rest_api/models/test_project_default_models.py -v`. Expected: FAIL (import error).
- [ ] **Step 3: Implement** both models in `rest_api/models/project.py`, following the `BulkAssignmentRequest` base class and style.
- [ ] **Step 4: Run** the same command. Expected: PASS.

Test-first: yes — empty and 101-item `user_ids` raise `ValidationError`; models absent before implementation.

### Task 2: Service gate and request validation

**Files:**
- Modify: `src/codemie/service/project/project_assignment_service.py` (new method near `bulk_remove_users_from_project`, `:585`)
- Test: `tests/codemie/service/project/test_project_assignment_service_default.py` (create)

**Interfaces:**
- Produces: `async ProjectAssignmentService.bulk_set_default_project(self, project: Application, user_ids: list[str], actor: User) -> int` (returns updated count). Gate and validation are in this task; the write step calls `self._write_default_project(project_name, sorted_ids, actor) -> int` (sync, defined in Task 3; stub raising `NotImplementedError` here and patch it in tests).

- [ ] **Step 1: Write failing tests** (mock `is_budget_management_enabled`, `project_budget_assignment_repository.get_active_for_project` returning a **list**, `get_async_session`, `_write_default_project`):
  - `test_budget_management_off_403`, `test_personal_project_400`, `test_empty_assignment_list_400`, `test_budget_read_raises_rejects_and_no_write`, `test_duplicate_ids_400`, `test_malformed_id_400`, `test_gate_order` (budget off wins over personal; personal wins over read; read not called in those cases), `test_unknown_and_non_member_same_404_no_ids`, `test_deactivated_user_409`, `test_async_session_closed_before_to_thread` (patch `asyncio.to_thread` to assert the session context manager has exited), `test_validation_failure_never_calls_write`.
- [ ] **Step 2: Run** `pytest tests/codemie/service/project/test_project_assignment_service_default.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the method: gate in the order from Global Constraints (use `async with get_async_session()` only around the read, exit it before continuing); id checks as in `bulk_remove_users_from_project`; per-user `require_active_user` and `user_project_repository.get_by_users_and_project` (`user_project_repository.py:489`) run in a short sync session via `asyncio.to_thread` or inside Task 3's thread function, whichever keeps the async session closed first (validation may live inside `_write_default_project` before any write, as long as the tests above hold).
- [ ] **Step 4: Run** the same command. Expected: PASS.

Test-first: yes — each rejection test fails because the method does not exist.

### Task 3: Transactional write, cache invalidation and logging

**Files:**
- Modify: `src/codemie/service/project/project_assignment_service.py` (`_write_default_project`)
- Test: `tests/codemie/service/project/test_project_assignment_service_default.py` (extend)

**Interfaces:**
- Consumes: Task 2 `bulk_set_default_project`.
- Produces: `ProjectAssignmentService._write_default_project(self, project_name: str, user_ids: list[str], actor: User) -> int` — opens one `get_session()`, validates all users (Task 2 checks), calls `user_project_repository.set_default(session, user_id, project_name)` per sorted id, single `session.commit()`, then invalidates cache and logs per user, returns `len(user_ids)`.

- [ ] **Step 1: Write failing tests**: `test_set_default_called_in_ascending_id_order`, `test_single_commit_after_all_users`, `test_none_result_rolls_back_all_and_raises_404`, `test_one_default_index_integrity_error_409_rollback_no_side_effects`, `test_other_integrity_error_reraised`, `test_stale_data_error_404`, `test_cache_invalidated_and_logged_per_user_only_after_commit`, `test_already_default_member_counted_and_logged`, `test_returns_updated_count`.
- [ ] **Step 2: Run** `pytest tests/codemie/service/project/test_project_assignment_service_default.py -v`. Expected: new tests FAIL.
- [ ] **Step 3: Implement** `_write_default_project`, mirroring exception mapping from `UserAccessService._change_default_project` (`user_access_service.py:156-171`); reuse `_ONE_DEFAULT_INDEX`, `invalidate_user_from_cache` and the log format. Cache invalidation and logging happen after the `with` block exits.
- [ ] **Step 4: Run** the same command. Expected: PASS.

Test-first: yes — failure mid-list leaves no commit, no invalidation, no log lines.

### Task 4: Route

**Files:**
- Modify: `src/codemie/rest_api/routers/projects/membership.py` (new async route after `bulk_remove_users_from_project`, `:290`)
- Test: `tests/codemie/rest_api/routers/test_projects_router_default_members.py` (create; follow `test_projects_router.py` style: call endpoint functions with mocked service, inspect `router.routes` for dependencies)

**Interfaces:**
- Consumes: Task 1 models, Task 2 `project_assignment_service.bulk_set_default_project`.
- Produces: `async def bulk_set_default_project(request: Request, body: BulkSetDefaultRequest, project_name: str = Path(alias="projectName"), authorized_project: Application = Depends(_authorize_project_access)) -> BulkSetDefaultResponse`, registered as `POST /projects/{projectName}/assignments/default`, `response_model=BulkSetDefaultResponse`.

- [ ] **Step 1: Write failing tests**: `test_route_registered_post_with_authorize_dependency`, `test_route_has_no_idp_lock_dependency`, `test_returns_project_and_updated` (service mocked, awaited with `authorized_project`, `body.user_ids`, `request.state.user`), `test_unauthorized_caller_gets_404_project_not_found_and_service_not_called` (via `_authorize_project_access` with a non-admin user, for both existing and missing project, identical response), `test_platform_default_route_still_admin_maintainer_only` (re-run `tests/codemie/rest_api/routers/test_user_management_router_default_project.py` unchanged).
- [ ] **Step 2: Run** `pytest tests/codemie/rest_api/routers/test_projects_router_default_members.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the route as a thin mapper; no policy in the route.
- [ ] **Step 4: Run** both router test files plus `tests/codemie/service/user/test_user_access_service_default_project.py` and `tests/codemie/repository/test_user_project_repository_default.py`. Expected: PASS.

Acceptance: the route takes `authenticate` as a static dependency (directly or through `_authorize_project_access`'s dependency chain, as the sibling member routes do), not by calling it inside the handler. This is what lets the IdP-sync guard probe cover it (see Verified Test Impact). No `require_no_idp_lock` (story D2).

Test-first: yes — route absent, POST returns 404/405 before implementation.

### Task 5: Regenerate the OpenAPI baseline

**Files:**
- Modify: `tests/codemie/rest_api/router_guards/baselines/openapi.json` (regenerated, not hand-edited)
- Must stay unchanged: `tests/codemie/rest_api/router_guards/baselines/route_precedence.json`

- [ ] **Step 1: Confirm failure.** Run `pytest tests/codemie/rest_api/router_guards -k test_openapi_matches_baseline` after Tasks 1-4. Expected: FAIL (new path missing from baseline). The test is marked `enterprise` (needs the real `codemie_enterprise` package), so run it where that package is installed.
- [ ] **Step 2: Regenerate in the Linux container, NOT natively on the Windows dev machine** (it fails there with WinError 10106): `poetry run python -m tests.codemie.rest_api.router_guards.regenerate_baselines` (documented at `.ai-run/guides/testing/testing-api-patterns.md:40`; defined at `tests/codemie/rest_api/router_guards/regenerate_baselines.py:20`).
- [ ] **Step 3: Review the diff** (`git diff tests/codemie/rest_api/router_guards/baselines/`). Expected: only the new path `/v1/projects/{projectName}/assignments/default` (POST) and its two new schemas (`BulkSetDefaultRequest`, `BulkSetDefaultResponse`); nothing else. `route_precedence.json` must NOT change (the new path has one more segment than `POST /v1/projects/{projectName}/assignments`; a new overlapping pair would only warn, never fail). If `route_precedence.json` changes or the `openapi.json` diff has anything else, stop and report.
- [ ] **Step 4: Re-run** the Step 1 command in the container. Expected: PASS. Also run `tests/codemie/rest_api/security/test_idp_sync_guard_routes.py` and `tests/codemie/rest_api/routers/test_assistant_mcp_secrets_wiring.py`. Expected: PASS, unchanged.

The baseline diff goes into the MR for review (guide: review the baseline diff in the MR). This task is regeneration and verification only, not a whole-suite quality gate.

Test-first: no — the existing `test_openapi_matches_baseline` fails before regeneration and passes after.

---

Negative-constraint pass: NG1 (no UI), NG2 (no clear route, Tasks 1-4 add none), NG3 (budget only read in Task 2), NG4 (platform route, `set_default`, `set_default_project` untouched; Task 4 test re-runs their tests), no schema, no activity event or `UserManagementEvent` change (Task 3 logs only), no project-row lock, no timeouts, no use of `_run_budget_provider_coro`, no `require_no_idp_lock` (Task 4 test). No task violates these.
