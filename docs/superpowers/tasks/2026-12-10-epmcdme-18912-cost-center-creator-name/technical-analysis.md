# Technical Research

**Task**: cost center creator name budget resolver user
**Generated**: 2026-12-10
**Research path**: codegraph

---

## 1. Original Context

"Backend: return creator name for Cost Centers (created_by_name).
Scope: Return the creator's name next to the stored creator ID for Cost Centers, so the UI can show "Created by" as a name. Repository: codemie (backend).
- Add a read-only creator name field to the cost center response and to the linked-project response (both currently carry only the creator ID).
- Resolve names for a whole page in one batched lookup (reuse or generalise the Budgets resolver from EPMCDME-15628, do not copy it).
- A creator that cannot be resolved (deleted user, unknown ID, a stored value that is not a user ID such as an email) gives no name; do not return the raw ID as a name.
- Regenerate the API baseline; check codemie-sdk for consumers of the cost center responses.
Acceptance criteria:
1. Given a cost center created by a known user, when the list, the detail or the linked projects are requested, then the response carries that user's name besides the creator ID.
2. Given a list of up to 100 cost centers, when it is requested, then names are resolved in one batched lookup, not one per row.
3. Given an unresolvable creator, when the response is built, then the request succeeds and the name is empty.
4. Given the auditor, maintainer or administrator role, when the endpoints are called, then names are returned without extra permissions.
5. Given any cost center is created or edited, then the stored creator information is unchanged.
Notes: Stored data and creator capture stay unchanged. The developer decides what the list returns if the user lookup itself fails."

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: show a creator ID as a display name, batched and shared (Budgets and Cost Centers)**
- Shared resolver `src/codemie/service/user/creator_names.py`:
  - `creator_ids_to_resolve` :35 drops None, empty and `"system"` ids, dedupes.
  - `resolve_creator_names(session, ids)` :40 is one `user_repository.aget_users_by_ids` call on the caller's session. Name is `user.name or user.username`, empty names dropped (:53-54). Any exception is logged and yields `{}` (:48-52).
  - `lookup_creator_names(ids)` :57 opens its own `get_async_session()` (:67), returns `{}` with no session opened when there is nothing to resolve, and degrades to `{}` if opening the session fails (:69-71).
- Lookup primitive `src/codemie/repository/user_repository.py:684` `aget_users_by_ids`: non-UUID ids are filtered out (:686, so emails never reach SQL), `deleted_at IS NULL` enforced (:690), chunked by `MAX_POSTGRES_QUERY_ARGUMENTS` (:688). Inactive users are not filtered here.
- Budgets consumer (pre-existing mechanism, now delegating): `src/codemie/service/budget/budget_service.py:348-354` `BudgetService.resolve_creator_names(session, budgets)` builds the id generator and calls the shared resolver through a deferred import (see Risks).
- Budgets router call sites (all use the delegate with the request's async session): `src/codemie/rest_api/routers/budget_router.py` :77, :98, :118, :150, :167. Response shaping: `_build_budget_response` :53-58 sets `created_by_name = None` for preconfigured budgets and `creator_names.get(created_by)` otherwise.
- Cost Centers consumer: `src/codemie/rest_api/routers/cost_centers.py` imports `lookup_creator_names` at :48 and uses it in `list_cost_centers` :144-146 (one call per page) and `get_cost_center_detail` :184-195 (one call covering the cost center's creator plus every linked project's creator).

**Purpose B: read cost centers and their linked projects for admin, maintainer and auditor**
- `src/codemie/rest_api/routers/cost_centers.py:125` `list_cost_centers` (now async; sync DB work in `_load_page` :132-141 via `run_in_threadpool`, :143). Guard `admin_or_maintainer_or_auditor_access` :130.
- `src/codemie/rest_api/routers/cost_centers.py:152` `get_cost_center_detail` (async; `_load_detail` :157-180 via `run_in_threadpool`, :182).
- `src/codemie/service/cost_center_service.py:63` `ensure_read_access` admits admin, maintainer and auditor (`is_admin_maintainer_or_auditor`); `:129` `list_paginated`, `:135` `get_for_read_or_404`. Feature gate `ensure_feature_enabled` :69.
- Repository: `src/codemie/repository/cost_center_repository.py` `list_paginated` (:65), `get_by_ids`/`aget_by_ids` (:90, :97), `get_active_by_id` (:35).

**Other touched code**
- `src/codemie/rest_api/models/cost_center.py`: `LinkedProjectResponse.created_by_name` :45; `CostCenterResponse.created_by_name` :58; `CostCenterDetailResponse(CostCenterResponse)` :63 adds `projects`; `PaginatedCostCenterListResponse` :67.
- `src/codemie/rest_api/routers/cost_centers.py:88` `_serialize_cost_centers` builds `CostCenterResponse` without a name (name stays None).
- Budget summary and rollup (not changed by the commit, same router): `src/codemie/service/budget/cost_center_budget_summary.py` :46, :64, :287.

### Decisions Already in the Code

- **Shared resolver, delegated from Budgets** — `budget_service.py:348-354` delegates to `creator_names.py:40`. Alternative (copy the Budgets code) rejected by the ticket. Reason recorded in docstrings only (EPMCDME-15628 / 18912).
- **Unresolvable ids are omitted, not echoed** — `creator_names.py:15-19` docstring and `:35-37`, `:53-54`. Non-UUID ids never reach SQL (`user_repository.py:686`).
- **Lookup failure degrades to no names, the response still succeeds** — `creator_names.py:50-52`, `:69-71`; tests `tests/codemie/rest_api/routers/test_cost_centers_creator_names.py` (lookup failure case). This is the developer decision the ticket leaves open; the code currently makes it.
- **Name fallback to username** — `creator_names.py:53` `user.name or user.username`. Alternative: name only, leaving the field empty when the user has no name. Reason: none recorded in code. Test `test_combines_cost_center_and_linked_project_creators_into_one_lookup` asserts the username fallback ("bob").
- **Lookup on a separate session for cost centers, request session for budgets** — `cost_centers.py:184` and `:144` call `lookup_creator_names` (new session) after the sync read finishes; `budget_router.py` passes its own `session`. Reason: none found; the cost-center reads are sync and run in a thread.
- **Read paths use read guard, write paths use admin guard** — `cost_center_service.py:58` (`ensure_admin`) vs `:63` (`ensure_read_access`); `_find_active_or_404` :142 is the no-role lookup for writes.
- **Create and update return no creator name** — `cost_centers.py:106-121` (POST) and the PATCH handler (~:246-260) both call `_serialize_cost_centers` without a name.

### Task Statements Checked Against the Code

- "Resolve names for a whole page in one batched lookup" — **holds**. `cost_centers.py:144`: one `lookup_creator_names` per list request; `:184` one per detail request. The only split is chunking inside `aget_users_by_ids` (`user_repository.py:688`), which applies only above `MAX_POSTGRES_QUERY_ARGUMENTS` ids.
- "Reuse or generalise the Budgets resolver, do not copy it" — **holds**. `budget_service.py:352` imports the shared function; no duplicate lookup body in cost-center code.
- "Unresolvable creator gives no name; never the raw ID" — **holds** for the resolver (`creator_names.py:53-54`). Note that the router falls back with `.get(...)` returning None (`cost_centers.py:146`, :189, :191).
- "Request succeeds when the lookup fails" — **holds**: `creator_names.py:48-52`, `:66-71`.
- "Names returned for auditor, maintainer, administrator without extra permissions" — **holds** for the read guard (`cost_centers.py:130`, `:155`; `cost_center_service.py:63-66`). No new permission check was added.
- "Stored creator information unchanged on create or edit" — **holds** on the code paths read: `cost_center_service.py:120-126` `_insert` and `:153-163` `update` write only the existing fields; the name lookup is only in read handlers.
- "Regenerate the API baseline" — **holds, presence only**: `tests/codemie/rest_api/router_guards/baselines/openapi.json` contains `created_by_name` (4 occurrences). Whether it matches a fresh generation was not verified in this research.
- "Check codemie-sdk consumers" — **holds, no change needed to read**: `codemie-sdk/sdk/codemie-python/src/codemie_sdk/models/cost_center.py:23-33` `CostCenterResponse` has `extra="ignore"` and no `created_by_name`, so the new field is dropped silently. Not verified: the Node SDK (`codemie-sdk/sdk/codemie-nodejs/src/models/`) has no cost-center model match in the search.
- "Three pre-existing budget-flag test failures depend on customer config" — **unverified** in this run. No shell was available to run the suite; the claim is from the caller.

### Consumers of Changed Contracts

- `CostCenterResponse` / `CostCenterDetailResponse` / `LinkedProjectResponse` / `PaginatedCostCenterListResponse` (`rest_api/models/cost_center.py`):
  - Producers: `cost_centers.py:88` (`_serialize_cost_centers`), `:145`, `:180-195`.
  - Router consumers: POST `cost_centers.py:121` and PATCH (~:260) return `created_by_name=None` (the field is present but empty on those responses).
  - Tests: `tests/codemie/rest_api/routers/test_cost_centers_router.py`, `test_cost_centers_router_http_auth.py`, `test_cost_centers_creator_names.py`.
  - Baseline: `tests/codemie/rest_api/router_guards/baselines/openapi.json`.
  - SDK: `codemie-sdk/sdk/codemie-python/src/codemie_sdk/models/cost_center.py` (ignores the new field), `src/codemie_sdk/services/cost_center.py` (service layer, not inspected in detail).
- `CostCenterService.list_paginated` / `get_for_read_or_404`: `src/codemie/service/cost_center_service.py:129`, `:135`; callers include the list/detail/rollup handlers and `src/codemie/service/provisioning_service.py` (4 callers of `CostCenterService`).
- `resolve_creator_names` (shared): callers are `creator_names.py:68` (lookup), `budget_service.py:354` (delegate), and via the delegate the 5 call sites in `budget_router.py`. Tests: `tests/codemie/service/user/test_creator_names.py`.
- `aget_users_by_ids` (`user_repository.py:684`): 3 callers in `creator_names.py`; tests in `tests/codemie/repository/test_user_repository_crud.py`.
- Not searched: other `codemie-ui` consumers (out of this repository's scope for the research).

### Architecture and Layers Affected

- REST router: `src/codemie/rest_api/routers/cost_centers.py` (list, detail; POST and PATCH serialization).
- REST models: `src/codemie/rest_api/models/cost_center.py`.
- Service: `src/codemie/service/cost_center_service.py` (read guard, unchanged logic); `src/codemie/service/budget/budget_service.py` (delegate); `src/codemie/service/user/creator_names.py` (new shared resolver, package `service/user`).
- Repository: `src/codemie/repository/user_repository.py` (`aget_users_by_ids`); `src/codemie/repository/cost_center_repository.py` (read only, unchanged by the commit).
- Persistence: `UserDB` (`src/codemie/rest_api/models/user_management.py:39`), `deleted_at` soft delete.

### Integration Points

- Internal: `codemie.clients.postgres` (`get_session` :385, `get_async_session` :440), `codemie.service.user` package `__init__` (imports `user_management_service`, per codegraph), `codemie.service.budget.cost_center_budget_summary`.
- External: none new.

### Patterns and Conventions

- Read handler pattern: sync session work in `run_in_threadpool`, async lookups awaited in the handler (`cost_centers.py:143`, :182; same shape as the rollup handler :198-214).
- Response enrichment with `model_copy(update=...)` after building the base response (`cost_centers.py:145-148`, :187-195) instead of mutating a built response.
- Budget pattern for names: `_build_budget_response` sets the name from a precomputed dict (`budget_router.py:53-58`).

---

## 3. Documentation Findings

### Guides and Architecture Docs

No guide read for this run. `.ai-run/guides/` contains `api/endpoint-conventions.md`, `api/rest-api-patterns.md`, `architecture/service-layer-patterns.md`, `integration/budget-attribution.md` and `testing/testing-service-patterns.md`, which are the relevant P0/P1 guides for this change. They were listed but not read in this run.

### Architectural Decisions

None found in code beyond the docstrings cited above (EPMCDME-15628 and EPMCDME-18912 are referenced in docstrings only).

### Derived Conventions

- Lookups for display names go through the shared `service/user/creator_names.py`, not per-feature code (inferred from the two consumers).
- Name resolution failure is logged as `creator_names_lookup_failed` and never raised (`creator_names.py:51`, :70).

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/rest_api/routers/test_cost_centers_creator_names.py`: list batched lookup, list lookup failure (nulls), system-only page opens no session, detail combines cost center and project creators in one lookup, detail lookup failure, contract default `created_by_name=None` with raw id kept.
- `tests/codemie/service/user/test_creator_names.py`: resolver batching, username fallback, degradation to empty map on exception (named in codegraph results).
- `tests/codemie/rest_api/routers/test_cost_centers_router.py`, `test_cost_centers_router_http_auth.py`: list, detail, budget rollup, project budgets (use `asyncio.run` for async handlers).
- `tests/codemie/service/budget/test_cost_center_budget_summary.py`, `test_inactive_cost_center_budget_stop_service.py`, `test_budget_service_activity.py`.
- `tests/codemie/service/test_cost_center_service.py`.

### Testing Framework and Patterns

- pytest with `unittest.mock.patch` on module-local names (`PATCH_BASE`, `NAMES_BASE`), `AsyncMock` for async repository calls, `SimpleNamespace` user rows, and `asyncio.run` to drive async handlers.
- Router tests patch `codemie.rest_api.routers.cost_centers.get_session` and `.cost_center_service`; name tests patch `codemie.service.user.creator_names.get_async_session` and `.user_repository`. Patch targets are module-local, so moving the lookup changes them.

### Coverage Gaps

- No test found that exercises the real `aget_users_by_ids` SQL with a soft-deleted user and a non-UUID value against a database (the tests mock the repository). Speculative: this is the path most sensitive to AC3.
- No test found for POST or PATCH responses carrying `created_by_name`; they are not in the acceptance criteria.
- No import-order test for the `service/user` package from the cost-center router module (see Risks).

---

## 5. Configuration and Environment

### Environment Variables

- `COST_CENTER_NAME_PATTERN` (read via `config`, `cost_center_service.py:40`) — validation only, not related to names.
- `BUDGET_STOP_ENABLED`, `INACTIVE_COST_CENTER_BUDGET_STOP_SCHEDULE` (`inactive_cost_center_budget_scheduler.py:37`, :44) — the budget scheduler, in the same area.

### Configuration Files

- `customer_config.is_feature_enabled("costCenters")` (`cost_center_service.py:70`) gates every cost-center endpoint with 403 when the customer feature is off. The three pre-existing budget-flag test failures reported by the caller depend on customer config; this is the likely shared cause (unverified here).

### Feature Flags and Deployment Concerns

- `costCenters` feature component (`cost_center_service.py:70-75`).
- Budget feature checks: `feature_gate.is_budget_management_enabled` and `is_budget_enforcement_active` (referenced in `budget_service.py:1130-1132`).
- No deployment manifest or secret touched by this change.

---

## 6. Risk Indicators

- **Import cycle**: `src/codemie/service/user/creator_names.py` is imported at module level by `cost_centers.py:48`, while `budget_service.py:350-352` imports it deferred because `codemie.service.user`'s package `__init__` imports `user_management_service`, which imports budgets. Any new module-level import of `codemie.service.user` from a budget module, or of the budget module from `service/user`, reintroduces the cycle. Verify with an import-order test.
- **Sync/async boundary**: `list_cost_centers` and `get_cost_center_detail` changed from sync to async. Any caller that invokes them directly (tests, scripts) must now await them; `test_cost_centers_router.py` uses `asyncio.run`. The sync DB read runs in `run_in_threadpool` while the lookup opens a second, async session (`creator_names.py:67`), so one list request holds two pool connections briefly.
- **Lookup fallback hides errors**: `creator_names.py:50-52` and :69-71 return an empty map on any exception. A broken user table shows as missing names with only a warning log. This is the developer's decision per the ticket; it is recorded here so the decision is visible.
- **Name is username when name is empty**: `creator_names.py:53` returns the username as the "name". AC1 says "that user's name"; a user with no display name will show the username. Flag for the spec.
- **Inactive users resolve**: `aget_users_by_ids` filters only `deleted_at` (`user_repository.py:690`). A deactivated (`is_active=False`) creator still gets a name. Not stated in the ticket; the spec should decide.
- **Write responses inconsistent**: POST (`cost_centers.py:121`) and PATCH return `created_by_name=None` while GET returns a name; the Budgets create path does set a name (`budget_router.py:77-78`). A UI that reads the create response will show no name.
- **Three pre-existing budget-flag test failures** (reported by caller, not reproduced here): they depend on customer config, so they can mask or be masked by this change in the budget area. Run them before and after.
- **SDK silently drops the field**: `codemie-sdk` `CostCenterResponse` uses `extra="ignore"` (`codemie_sdk/models/cost_center.py:26`), so the new `created_by_name` is not exposed to SDK users until the SDK model is updated.
- **Speculative**: the baseline may need regeneration after any further schema change; regenerate after the final model edit.

---

## 7. Summary for Complexity Assessment

The change touches four layers: the cost-center router (`cost_centers.py`, list, detail, serialization), the response models (`rest_api/models/cost_center.py`), a new shared service module (`service/user/creator_names.py`) that the Budgets service now delegates to (`budget_service.py:348-354`, five budget router call sites), and the user repository lookup (`user_repository.py:684`). The file surface is about six source files plus tests, one OpenAPI baseline, and one SDK model that ignores the new field. The novel part is sharing a resolver across two features and making two read handlers async; the core resolution is an existing batched lookup, so novelty is moderate.

Test posture is good for the new behaviour: the creator-names test module covers batching, degradation, permissions-neutral reads and the response contract, and the Budgets resolver has its own tests. Gaps: no database-level test of the soft-delete and non-UUID filtering, no test for POST or PATCH names, and no import-order test. The three budget-flag failures are reported as pre-existing and unrelated to this change, but they live in the same budget test area and were not reproduced in this run.

Key risk factors: the import cycle that forced a deferred import, the sync-to-async change to two handlers, the silent empty map on lookup failure, the username fallback and the inclusion of deactivated users, which the spec must settle. The create and update responses returning no name is the most visible gap for the UI.

---

## 8. External References

None named by the task. All sources are in `/home/streglo/work/codemie` and `/home/streglo/work/codemie-sdk`.
