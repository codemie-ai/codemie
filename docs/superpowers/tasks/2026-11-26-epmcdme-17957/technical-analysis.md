# Technical Research

**Task**: scheduler PATCH router not-found
**Generated**: 2026-11-26
**Research path**: codegraph

---

## 1. Original Context

Review issue EPMCDME-17957 and implement the fix. Make sure all acceptance criteria are met.

Ticket EPMCDME-17957 "Scheduler PATCH returns 404 for an unknown id" (verbatim from Jira):

Context
* The scheduler toggle endpoint (PATCH /v1/schedulers/{id}) is meant to answer 404 "Scheduler not found" when the id matches no scheduler; that response already exists and is used for rows that are not schedulers.
* For an id that matches no row at all, the lookup fails with an unhandled error instead, and the app's catch-all turns it into HTTP 500 "An internal error occurred".
* The existing not-found test simulates a lookup that returns nothing, which the real lookup never does, so it passes while the endpoint fails.
* The same Task family (EPMCDME-17681, EPMCDME-17688) already changed this endpoint's access rules; this defect predates them.

Story: As a client of the scheduler API, I want a PATCH for a scheduler id that does not exist to return 404, so that I can tell a wrong id from a server failure.

Background: Before the Access Control System takes over this endpoint, its current behavior is recorded as parity checks. A wrong id answering 500 would be recorded as expected behavior by mistake. It also writes an error with a stack trace to the logs for every wrong id.

Acceptance Criteria
* AC1: Given no scheduler or other row has the requested id, when an authenticated caller sends PATCH to that id, then the response is 404 with the standard "Scheduler not found" body, not 500 and with no internal-error text.
* AC2: Given the id matches a scheduler the caller may change, when the caller sends PATCH, then the response and the stored change are the same as today.
* AC3: Given the id matches a row that is not a scheduler, or a scheduler the caller may not change, when the caller sends PATCH, then the response is the same as today (404 and 403 respectively).
* AC4: Given the automated tests, when they run against the code before this fix, then the unknown-id test fails, and it passes after the fix; the test simulates a missing row the way the real lookup behaves (it fails with an error rather than returning nothing) or goes through the HTTP layer.

Out of Scope: NG1 other endpoints/services with the same missing-row behavior; NG2 any change to who may use the endpoint; NG3 a global rule that turns unhandled lookup errors into 404.
Decisions: D1 scope is only the unknown-id response of this one endpoint; D2 automated regression test required; D3 the regression test simulates a missing row as the real lookup behaves, or goes through the HTTP layer, so it fails before the fix.

(feature_area: scheduler PATCH router not-found; run_dir: docs/superpowers/tasks/2026-11-26-epmcdme-17957)

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: answer 404 "Scheduler not found" for PATCH /v1/schedulers/{id} when no scheduler matches.
- Route: `src/codemie/rest_api/routers/schedulers.py:83-85` `patch_scheduler` (router prefix `/v1`, deps `require_core`, `authenticate`) delegates straight to `SchedulerSettingsService.patch_is_enabled(scheduler_id, body.isEnabled, user)`. No try/except in the router. Body model `PatchSchedulerRequest{isEnabled: bool}` at `src/codemie/rest_api/models/scheduler_run.py:102`.
- Service: `src/codemie/service/settings/scheduler_settings_service.py:719-742` `patch_is_enabled`:
  - L723 `setting = Settings.get_by_id(scheduler_id)`; L724-725 `if setting is None: raise_not_found(scheduler_id, "Scheduler")` (dead branch for the real lookup).
  - L727-729 non-SCHEDULER credential_type (enum or string, case-insensitive) -> `raise_not_found(scheduler_id, "Scheduler")` (404, same body as unknown id).
  - L731 `_ensure_can_write(setting, user)` (L707-716): admin/maintainer pass; else `Ability(user).can(Action.WRITE, ProjectSetting|UserSetting wrapper)`; denial -> `raise_forbidden("update")` (403).
  - L733-742 toggles `is_enabled` credential value (appends one if absent), `flag_modified`, `setting.update()`, returns `_build_scheduler_item(setting)`.
- 404 helper: `src/codemie/rest_api/routers/utils.py:96-102` `raise_not_found(resource_id, resource_type)` -> `ExtendedHTTPException(code=404, message="Scheduler not found", details="The Scheduler with ID [<id>] could not be found in the system.", help="Please ensure the specified ID is correct")`. 403 helper `raise_forbidden` at utils.py:68.
- The real lookup: `Settings` is `class Settings(BaseModelWithSQLSupport, SettingsBase, table=True)` (`src/codemie/rest_api/models/settings.py:466`); it does not override `get_by_id`. `BaseModelWithSQLSupport.get_by_id` (`src/codemie/rest_api/models/base.py:410-415`) does `session.get(cls, id_)` and, when falsy, `raise KeyError(f"No {cls.__tablename__} found with id {id_}")`. It never returns None. This is the unhandled error behind the 500.
- Sibling lookup that already converts the miss: `BaseModelWithSQLSupport.find_by_id` (`base.py:418-422`) catches `KeyError` and returns `None`. (The ES-side `BaseModelWithElasticSupport.find_by_id`, base.py:130-134, catches KeyError/IndexError/NotFoundError; not relevant to Settings.) `find_by_id` is the convention used for "may be missing" lookups on Settings: `kb_google.py:71`, `token_manager.py` (gitlab/google/jira/confluence), `oauth/authorization.py:67`, `settings_base.py:82`, `datasource_health_check_service.py:169`, `settings_request_validator.py:347`.
- Consumers of the 500 path: the app catch-all in `src/codemie/rest_api/main.py` (`INTERNAL_ERROR_MESSAGE = "An internal error occurred. Please contact support."`, main.py:1686) converts the KeyError to 500 and logs a stack trace (per ticket; handler body not read).

Other touched code
- `src/codemie/service/scheduler_run_service.py:202` and `src/codemie/triggers/bindings/cron_project_guard.py:33` also call `Settings.get_by_id(<scheduler id>)` (same missing-row behavior; NG1 out of scope). Other `Settings.get_by_id` callers (project_settings.py:159/220, user_settings.py:241/320, settings.py:295/481/576/1874, bedrock services, etc.) share the same KeyError behavior and are NG1/NG3.

### Decisions Already in the Code
- Not-found is signalled by `ExtendedHTTPException` via `raise_not_found` (utils.py:96), not by `HTTPException`; tests register a handler mapping `exc.code` -> JSON `{"error": exc.message}` (test_schedulers.py:578-580).
- Non-scheduler rows are deliberately reported as "Scheduler not found" (service L727-729), i.e. existence of other row types is hidden; the unknown-id response is meant to be identical to it.
- Ordering: lookup -> type check -> write permission -> mutate (L723-740). 403 only reached for existing scheduler rows.
- `get_by_id` raising KeyError (vs. returning None) is the documented contract of the SQL base (base.py:410-415), with `find_by_id` as the None-returning variant; the `is None` check at L724 was written against the opposite contract (read against the grain). No recorded reason found.
- Tests mock the `Settings` symbol in the service module namespace (`patch("codemie.service.settings.scheduler_settings_service.Settings")`) and configure `mock_settings.get_by_id.return_value`; a MagicMock `Settings` makes `find_by_id` return a MagicMock unless configured.

### Task Statements Checked Against the Code
- "lookup fails with an unhandled error ... 500": holds. `base.py:414` raises KeyError; the router/service do not catch it.
- "that 404 response already exists and is used for rows that are not schedulers": holds (service L727-729, `raise_not_found`).
- "existing not-found test simulates a lookup that returns nothing, which the real lookup never does": holds. `test_patch_is_enabled_raises_not_found` (test_schedulers.py:274-281) sets `mock_settings.get_by_id.return_value = None`.
- "EPMCDME-17681/17688 already changed access rules; defect predates them": consistent with code (403 path in `_ensure_can_write`); git history not checked.
- NG3 (no global rule turning lookup errors into 404): no existing global KeyError->404 handler was found in the searched areas; the behavior is per-call-site.
- AC4 "fails before the fix": the existing mocked-None test would still pass pre-fix; a test must raise `KeyError` from `mock_settings.get_by_id` (side_effect) or use the real SQL path / HTTP layer via `_make_patch_client(...)` (test_schedulers.py:566, `raise_server_exceptions=False`, so an unhandled KeyError surfaces as 500).
- Keeps an existing mechanism in place: the `if setting is None` branch at service L724 and the `Settings.get_by_id` contract; consumers listed under Consumers.

### Consumers of Changed Contracts
Searched `Settings.get_by_id` / `Settings.find_by_id` across `src/`. The task changes only the lookup in `patch_is_enabled`; no shared contract (`get_by_id`, `find_by_id`, `raise_not_found`) is required to change by the task statements.
- `patch_is_enabled` callers: `patch_scheduler` (schedulers.py:85) only; tests `_patch_enabled` (test_schedulers.py:246), `_patch_through_service` (:585), `test_patch_is_enabled_raises_not_found` (:274), `test_patch_scheduler_forwards_authenticated_user_to_service` (:608).
- If `Settings.get_by_id` itself were changed, ~35 callers listed above depend on the KeyError (NG1/NG3 mark this out of scope).

### Architecture and Layers Affected
- Router (`rest_api/routers/schedulers.py`) -> Service (`service/settings/scheduler_settings_service.py`, `SchedulerSettingsService(BaseSettingsService)`) -> Model/ORM (`rest_api/models/settings.py` `Settings`, `rest_api/models/base.py` SQL base) -> PostgreSQL. Error helpers in `rest_api/routers/utils.py`; global handler in `rest_api/main.py`.

### Integration Points
- Authorization via `codemie.core.ability.Ability`/`Action.WRITE` with `ProjectSetting`/`UserSetting` wrappers; `authenticate` dependency; `require_core` dependency on the router.

### Patterns and Conventions
- Router thin, service raises `ExtendedHTTPException` through `raise_not_found`/`raise_forbidden` (lazy imports inside method).
- Service uses staticmethods; model layer offers `get_by_id` (raises) and `find_by_id` (None).
- Per project guides, API and error handling follow `.ai-run/guides/api/rest-api-patterns.md`, `.ai-run/guides/development/error-handling.md` (not read in detail).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/` exists (api, architecture, development/error-handling, testing/testing-api-patterns.md, testing-service-patterns.md). Not read in depth for this narrow defect; conventions derived from code.

### Architectural Decisions
- None found specific to scheduler not-found handling.

### Derived Conventions
- Settings lookups that may miss use `find_by_id`; typed 404s via `raise_not_found(id, "<Type>")`.

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie/rest_api/routers/test_schedulers.py`:
- Helpers: `_scheduler_row` (:216, MagicMock row), `_caller` (:237), `_patch_enabled` (:246, service-level, patches `Settings` + `flag_modified` + `_build_scheduler_item`), `_make_patch_client` (:566, FastAPI app with the schedulers router, `authenticate` override, ExtendedHTTPException handler, `TestClient(raise_server_exceptions=False)`), `_patch_through_service` (:585, HTTP-level, `mock_settings.get_by_id.return_value = row`), `_SCHEDULER_ITEM` (:598).
- `test_patch_is_enabled_raises_not_found` (:274): `get_by_id.return_value = None` (the unrealistic one named by the ticket).
- HTTP-level: 403 non-owner (:619), 404 non-scheduler row (:630), 200 owner (:642). Service-level: 403/403-missing-type/hides non-scheduler rows (enum and string types)/admin/maintainer/project-admin cases (:284 onward; mentioned in the call graph).
- Also `tests/codemie/service/settings/test_scheduler_settings_service_class.py` for other service methods.

### Testing Framework and Patterns
- pytest, `unittest.mock.patch`/`MagicMock`, FastAPI `TestClient`; mock-based like neighbours (no real Postgres in this area).

### Coverage Gaps
- No test exercises the real contract (`get_by_id` raising `KeyError`) for PATCH; no HTTP-level unknown-id test.

---

## 5. Configuration and Environment

### Environment Variables
- None relevant found for this endpoint.

### Configuration Files
- None relevant found. `SCHEDULERS` declaration in `src/codemie/service/customer_config_declarations.py:213` is unrelated to this endpoint's error path (not inspected).

### Feature Flags and Deployment Concerns
- Router is gated by `require_core` dependency only.

---

## 6. Risk Indicators

- Existing mechanism kept in place: the `if setting is None` branch (scheduler_settings_service.py:724-725) and `Settings.get_by_id` KeyError contract (base.py:410-415); see Existing Implementations.
- The existing test (test_schedulers.py:274) passes on the unrealistic `None` mock; any fix must be validated by a test that raises `KeyError` or goes through HTTP, otherwise AC4 is not satisfied.
- 35+ other callers of `Settings.get_by_id` share the defect (two on scheduler ids: scheduler_run_service.py:202, cron_project_guard.py:33); NG1/NG3 exclude them, so changing the shared `get_by_id`/`find_by_id` contract would affect them.
- Speculative: a fix that swaps to `find_by_id` must keep test mocks aligned (MagicMock `Settings` returns a MagicMock from an unconfigured `find_by_id`), so existing tests that configure only `get_by_id` would need updating.
- Speculative: catching a broad exception instead of the miss would risk masking real DB errors as 404.
- Handler body of the catch-all in main.py was not read; the 500 and stack-trace logging are taken from the ticket.

---

## 7. Summary for Complexity Assessment

The defect is confined to one router function and one service method: `SchedulerSettingsService.patch_is_enabled` (scheduler_settings_service.py:723) calls `Settings.get_by_id`, which on the SQL base raises `KeyError` for a missing row (base.py:414) rather than returning None, so the existing `is None` -> `raise_not_found` branch is unreachable and the app catch-all returns 500. The 404 response, helper and 403 path already exist; a None-returning `find_by_id` sibling exists in the same model base. Layers touched: router, service, with the model base as a reference only. File change surface from the existing code: one service file plus one test file.

Testing is mock-based with ready helpers for both service-level and HTTP-level PATCH tests (`_patch_enabled`, `_make_patch_client`, `_patch_through_service`). The one existing not-found test uses an unrealistic `None` return and will pass pre-fix, so AC4 needs a new or rewritten test that raises KeyError (or an HTTP-level test). No config, schema, or migration facts were found for this endpoint.

Key risks: shared `Settings.get_by_id` contract used by many callers (out of scope), test mocks tied to `get_by_id`, and ensuring AC2/AC3 behavior remains unchanged (existing 200/403/404 tests cover those paths).

---

## 8. External References

None named by the task (Jira ticket text was supplied verbatim).
