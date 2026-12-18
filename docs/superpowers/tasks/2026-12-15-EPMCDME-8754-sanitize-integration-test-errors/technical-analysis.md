# Technical Research

**Task**: integration settings test validation errors
**Generated**: 2026-12-15
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-8754 — Error message for invalid Report Portal integration test displays excessive internal details.
When testing an invalid integration via Integration Settings > Test, the error modal shows internal technical details (e.g. `[type=missing, input_value= {'url': ''}, input_type=dict]`, Pydantic docs links). Expected: clear user-friendly message naming missing/invalid fields; no raw types, dicts, input values, traces or validator links shown to end users; only relevant missing fields and actionable guidance. Acceptance criteria: user-friendly language for integration test errors; no internal exception details to end users; only relevant missing fields + actionable guidance; verified with valid and invalid configs.

Implementation guidance from the team (treat as constraints to investigate, not as verified facts):
- Backend-only: scope is `src/codemie/rest_api/routers/user_settings.py` and `settings_tester.py`. UI (`TestIntegration.tsx`, `api.ts`) renders backend error details generically, no UI change.
- Reuse existing helpers: inspect how `humanize_error` (used in the 400 health-check path) is implemented; reuse or extend it rather than adding a third error-formatting mechanism.
- Cover all 15 integration handlers that build a validated config during the test step: XWiki, ServiceNow, SharePoint, Jira, Confluence, Kubernetes, AWS, GCP, Azure, Email, Zephyr, Xray, Sonar, Report Portal, SQL. Leave MS Exchange message as is (already sanitized). Keep the update path (`user_settings.py:253-264`) out of scope, but a reusable helper is good.
- Never echo `input_value` (may contain credentials). Map missing/invalid fields to readable form labels with a fallback; strip Pydantic metadata (`type=`, dicts, doc URLs).
- Generic fallback for non-validation exceptions in the shared catch block (`user_settings.py` around lines 346-352): safe generic message, full details logged server-side.
- Tests to consider: parametrized validation-failure test across the 15 handlers; router-level test that 422 details contain no internal types, `input_value`, or Pydantic doc URLs; test that full tracebacks are still logged.

feature_area: integration settings test validation errors
run_dir: /home/streglo/work/codemie/docs/superpowers/tasks/2026-12-15-EPMCDME-8754-sanitize-integration-test-errors

---

## 2. Codebase Findings

Repository: `/home/streglo/work/codemie` (backend). `codemie_tools` lives under `src/codemie_tools/` in this same repository.

### Existing Implementations

**Purpose A — Turn a failed integration test into the response the UI shows.**
- Router entry: `POST /v1/settings/test/` `test_setting` at `src/codemie/rest_api/routers/user_settings.py:304-362`. Pre-checks (lines 319-340) raise `ExtendedHTTPException` directly. The test call is at line 342-352: `SettingsTester(request).test()` inside `try`; `except ExtendedHTTPException: raise`; generic `except Exception as e` raises 422 `message="Cannot test specified setting"`, `details=f"An error occurred while trying to test the setting: {str(e)}"`, `help=INVALID_SETTING_DATA_MSG` (lines 346-352). This is the only place that turns an unexpected exception into the 422 body. It logs nothing.
- Failed test result: `if not success` raises 400 `message="Integration test failed"`, `details=message` (lines 354-360). `message` is whatever the handler returned.
- Global handler: `extended_http_exception_handler` at `src/codemie/rest_api/main.py:1954-1969` renders the body and logs only when `exc.code >= 500 and not exc.expected` (line 1968-1969). A 422 or 400 is not logged there.
- Dependents: `SettingsTester` is instantiated in `user_settings.py`; codegraph reports 5 callers of `SettingsTester.test` (`settings_tester.py:120`) in `user_settings.py`. Not individually inspected.
- Sibling test-step tests: `tests/codemie/rest_api/routers/test_user_settings_crud.py:737-815` (success, failure, and "tester raises exception" → asserts code 422 and that message contains "Cannot test specified setting"; does not assert `details`).

**Purpose B — Dispatch the test to the right integration and build its config.**
- `SettingsTester.__init__` `settings_tester.py:100-118`: merges supplied values with stored ones (`_filter_masked_values`, `_endpoint_changed`, `_ensure_secrets_resupplied` at 269-280 raises 422 with fixed text, `_overwrite_credential_values`, `_decrypt_fields`) and stores `self.credential_values` as a plain dict (`_normalize_credential_values`, 282-284). Every handler does `Config(**self.credential_values)`, so the dict holds all supplied and decrypted keys.
- `test()` `settings_tester.py:120-126` dispatches via `handlers` (129-148). Unknown type raises `SettingsTesterHandlerNotFound` (line 124), which reaches the generic catch in the router.
- Handler bodies: `settings_tester.py:150-238` (see table below).
- `build_config` `src/codemie/service/settings/config_builder.py:52-55` merges `CUSTOMER_DEFAULTS` under supplied values, then calls `config_class(**merged)`. Used only by Jira (`settings_tester.py:186`).

**Purpose C — Make a pydantic validation failure readable.**
- `humanize_error` `src/codemie_tools/base/utils.py:184-198`. For a `ValidationError`: `", ".join(f"{loc}: {msg.lower()}")` then `.capitalize()`. Non-validation errors return `str(error)` unchanged. `_format_pydantic_validation_loc` (201-203) joins the loc tuple with `"."`. Output uses raw field names; there is no label mapping in this function.
- Callers (codegraph, 2 production sites): `CodeMieTool.healthcheck` `src/codemie_tools/base/codemie_tool.py:259-264` (`except Exception as e: return False, humanize_error(e)`), and `GitToolkit.git_integration_healthcheck` `src/codemie_tools/git/toolkit.py:155`. Codegraph lists 34 callers of `healthcheck` across tools; all go through the same wrapper.
- Tests: `tests/codemie_tools/utils/test_common.py:32,40,47` (regular, pydantic, pydantic-ex) and `tests/codemie_tools/git/bitbucket/test_bitbucket_errors.py:59`.
- `humanize_error` is never called on the constructor path. `_test_*` builds the config before `.healthcheck()` is entered (see table), so a constructor `ValidationError` never reaches it.
- Sibling pattern A (fixed sentence, MS Exchange): `settings_tester.py:150-165`. `try: config = ExchangeToolConfig(**self.credential_values)` `except ValidationError:` returns the fixed sentence "The Exchange connection settings are invalid. Check the required fields for the selected authentication type." Provider exceptions map to `exc.MESSAGE` or `InternalError.MESSAGE`. This is the only handler in `settings_tester.py` that catches the constructor's `ValidationError`.
- Sibling pattern B (loc: msg join, no input): `InvalidResolveRequestError` `src/codemie/service/internal_requests/integrations.py:48-51` joins `loc: msg` pairs with `"; "` and does not include `input`. Different domain (resolve API), same technique.
- Sibling pattern C (named key, no value echo): `normalize_value` / `SettingsError` `src/codemie/service/usage_attribution/settings.py:822-828, 887-899` names the setting key and states bounds, never the supplied value. Different domain.

**Purpose D — Carry an error with a user-facing message and help text.**
- `ExtendedHTTPException(code, message, details, help, expected)` `src/codemie/core/exceptions.py:44-74`. Guide example and docstring confirm `details` is user-facing.
- `INVALID_SETTING_DATA_MSG` `user_settings.py:59-62` is the generic help text used by both the 422 pre-check (336-340) and the generic catch (351).

**Other touched code**
- `user_settings.py:253-264` (update path, out of scope per team): not read in this run.
- `ENDPOINT_CHANGED_DETAILS` / `ENDPOINT_CHANGED_HELP` `settings_tester.py:63-66` (fixed user text, existing precedent for fixed sentences in this file).

#### The 15 handlers (constructor path, by line)

| # | Handler (`settings_tester.py`) | Constructor line | Config class (file) | Constructor errors reach router? |
|---|---|---|---|---|
| 1 | XWiki `167-177` | 168 `XWikiConfig(**values)` inside `ListWikisTool(...)` | `src/codemie_tools/core/project_management/xwiki/models.py:27` | yes (not caught) |
| 2 | ServiceNow `179-180` | 180 | `src/codemie_tools/itsm/servicenow/models.py:27` | yes |
| 3 | SharePoint `182-183` | 183 | `src/codemie_tools/sharepoint/models.py:28` | yes |
| 4 | Jira `185-186` | 186 `build_config(JiraConfig, ...)` | `src/codemie_tools/core/project_management/jira/models.py` (imported at line 32) | yes; defaults merged first |
| 5 | Confluence `188-189` | 189 | `src/codemie_tools/core/project_management/confluence/models.py:27` | yes |
| 6 | Kubernetes `191-192` | 192 | `src/codemie_tools/cloud/kubernetes/models.py:27` | yes |
| 7 | AWS `194-195` | 195 | `src/codemie_tools/cloud/aws/models.py:22` | yes |
| 8 | GCP `197-198` | 198 | `src/codemie_tools/cloud/gcp/models.py:22` | yes |
| 9 | Azure `200-201` | 201 | `src/codemie_tools/cloud/azure/models.py:22` | yes |
| 10 | Email `203-204` | 204 `EmailToolConfig(**...)` | `src/codemie_tools/notification/email/models.py:44` | yes |
| 11 | Zephyr `206-207` | 207 | `src/codemie_tools/qa/zephyr/models.py:21` | yes |
| 12 | Xray `209-210` | 210 | `src/codemie_tools/qa/xray/models.py:26` | yes |
| 13 | Sonar `230-232` | 232 | `src/codemie_tools/code/models.py:27` | yes |
| 14 | Report Portal `234-235` | 235 `ReportPortalConfig(**...)` | `src/codemie_tools/report_portal/models.py:29` | yes |
| 15 | SQL `237-238` | 238 | `src/codemie_tools/data_management/sql/models.py:45` | yes |
| — | Git `212-228` | none (dict `.get`, no model) | — | healthcheck path, `humanize_error` at `toolkit.py:155` |
| — | MS Exchange `150-165` | 153 (caught) | `src/codemie_tools/ms_exchange/models.py:41` | no; fixed sentence |

Config facts read (other classes' validators not read):
- `ZephyrConfig.token: str` has no default (`zephyr/models.py:30`), so absence is a `missing` error; `url` has a customer-default (`:25-28`).
- `KubernetesConfig`: `url` and `token` are `RequiredField` (`kubernetes/models.py:34-47`); a `mode='before'` validator maps legacy `kubernetes_url`/`kubernetes_token` (`:51-60`).
- `AWSConfig`: `region`, `access_key_id`, `secret_access_key` are `RequiredField` (`aws/models.py:27-40`); `mode='before'` maps `aws_*` legacy keys (`:59-72`).
- `AzureConfig`: `subscription_id`, `tenant_id`, `client_id`, `client_secret` are `RequiredField` (`azure/models.py:27-51`); legacy-key `before` validator (`:53-66`).
- `GCPConfig`: `service_account_key` is `RequiredField` (`gcp/models.py:27-34`); legacy `gcp_api_key` `before` validator (`:36-43`).
- `ExchangeToolConfig` `model_validator(mode="after")` raises `ValueError` with field-naming text (`ms_exchange/models.py:58-67`). Such errors have an empty `loc`.
- `EmailToolConfig.url` is `RequiredField` with a customer default (`email/models.py:50-54`); `auth_type` is an enum (`:56-59`).

### Decisions Already in the Code

- **Constructor errors bypass the healthcheck wrapper.** Chosen: handlers call `Config(**values)` before `.healthcheck()` (`settings_tester.py:168-238`). Alternative: wrap construction. Reason: none found. Effect: `humanize_error` cannot cover these failures unless the handler adds a try/except or the router maps them.
- **The router catch uses `str(e)`.** `user_settings.py:350`. Alternative: fixed text plus server log. Reason: none found in code. Guide `.ai-run/guides/development/error-handling.md` ("Sanitized Failures") prefers a stable message and detailed server-side logging, which the catch does not do today.
- **Established convention in this file: fixed sentence on `ValidationError`.** Shown at `settings_tester.py:153-158` (MS Exchange, with its own test `tests/codemie/service/settings/test_settings_tester.py:686-697`).
- **Credentials are in the constructor input.** `self.credential_values` (`settings_tester.py:118`) holds all keys after `_decrypt_fields` (`:116`, decrypt at `base_settings.py:75-87`). Each `Config(**...)` therefore receives the full decrypted dict, so a pydantic error's `input_value` could include stored secrets. Verified from code path; the pydantic rendering of `input_value` is standard v2 behaviour, not reproduced here.
- **`humanize_error` lower-cases and capitalises the whole string.** `.capitalize()` at `utils.py:195`. For a model-level error with empty loc, output starts with `": "`. Both follow from the code; neither was run.
- **Data direction**: credentials are stored encrypted and decrypted for test (`base_settings.py:75-87`). The test needs the decrypted dict in a flat form keyed by credential name. Stored form is the list `CredentialValues` (`settings_tester.py:282-284` converts list to dict). Usual alternative for user-facing errors: name keys only.

### Task Statements Checked Against the Code

1. "Backend-only; UI renders backend error details generically" — **unverified**: `codemie-ui` is outside this repository; no UI code was read. What would settle it: `codemie-ui` `TestIntegration.tsx` and `api.ts`.
2. "`humanize_error` is used in the 400 health-check path" — **holds**: `codemie_tool.py:263` and `toolkit.py:155` inside `healthcheck`. It does not cover the constructor path (table above).
3. "Reuse or extend `humanize_error` rather than a third mechanism" — **holds as a fact about location**: it lives in `src/codemie_tools/base/utils.py:184` and is shared by 34 healthcheck callers across tools. Extending it changes all of them. Tests: `tests/codemie_tools/utils/test_common.py`.
4. "Cover all 15 handlers that build a validated config during the test step" — **holds**: the 15 are the table rows 1-15 above.
5. "Leave MS Exchange as is (already sanitized)" — **holds**: `settings_tester.py:150-165`; test at `test_settings_tester.py:686-697`.
6. "Keep the update path (`user_settings.py:253-264`) out of scope" — **unverified in this run**: lines not read.
7. "Generic fallback in the shared catch block (around 346-352)" — **holds** for location: `user_settings.py:346-352`. The catch currently echoes `str(e)` (line 350).
8. "Never echo `input_value`" — not a statement about existing behaviour. Current code does echo `str(e)` at line 350, which for pydantic errors contains `input_value` (see Decisions).
9. "Test that full tracebacks are still logged" — **contradicted** as a present-tense premise: the catch block at `user_settings.py:346-352` logs nothing, and `main.py:1968-1969` logs only for 5xx. Logging elsewhere not searched.
10. "Report Portal example `[type=missing, input_value= {'url': ''}, input_type=dict]`" — **holds** in shape: `ReportPortalConfig(**self.credential_values)` at `settings_tester.py:235` is a direct constructor call outside any try, matching the reported path.

### Consumers of Changed Contracts

The response body of `POST /v1/settings/test/` (422 `details` from line 350; 400 `details` from line 358) is the changed contract.
- Global handler `main.py:1954-1969` renders it.
- Tests asserting on it: `tests/codemie/rest_api/routers/test_user_settings_crud.py:797-815` (asserts code and message, not details); `tests/codemie/service/settings/test_settings_tester.py:686-697` (MS Exchange message exact match; unaffected).
- No test found asserting on `details` text for the generic catch. Searched `tests/codemie/service/settings` and `tests/codemie/rest_api/routers` for `ValidationError`, `input_value`, `errors.pydantic`, `settings/test/`.
- No test found exercising constructor-level `ValidationError` for handlers 1-15 except via Exchange (`test_settings_tester.py:686`).
- Frontend consumer (`TestIntegration.tsx`, `api.ts`): outside repository; **unverified**.
- Codegraph reports 57 callers of `SettingsTester` in `user_settings.py`; this count was not checked individually and may include test references.

### Architecture and Layers Affected

- REST layer: `src/codemie/rest_api/routers/user_settings.py` (`test_setting`, catch block).
- Service layer: `src/codemie/service/settings/settings_tester.py` (`SettingsTester`, 15 handlers), `src/codemie/service/settings/config_builder.py` (`build_config`), `src/codemie/service/settings/base_settings.py` (decrypt).
- Tools layer (separate package in this repo): `src/codemie_tools/**/models.py` (config classes), `src/codemie_tools/base/codemie_tool.py:259-264` and `src/codemie_tools/base/utils.py:184-203` (`humanize_error`), `src/codemie_tools/git/toolkit.py:155`.
- Error infrastructure: `src/codemie/core/exceptions.py:44-74`, `src/codemie/rest_api/main.py:1954-1969`.

### Integration Points

- Pydantic v2 `ValidationError` from 15 config classes (constructor path).
- Provider healthcheck calls (`healthcheck()` in each tool) → `humanize_error` for validation; raw `str(e)` otherwise (`codemie_tool.py:259-264`).
- `DialectHandler.healthcheck` (SQL) raises `ConnectionError(f"Cannot connect to database: {e}")` with raw driver text (`src/codemie_tools/data_management/sql/handlers/relational/__init__.py:56-66`); this text flows through `humanize_error` as `str(e)` into the 400 `details`.
- Encryption: `base_settings.py:75-87` decrypts stored secrets before the constructor.

### Patterns and Conventions

- Pydantic config classes subclass `CodeMieToolConfig` and use `RequiredField` (`src/codemie_integrations/config/base.py:25`) for required fields, with `json_schema_extra` for placeholder/sensitive/help.
- Legacy-key remapping through `model_validator(mode='before')` in several configs (Kubernetes, AWS, Azure, GCP).
- `ExtendedHTTPException` with `code/message/details/help`, fixed user text constants (`ENDPOINT_CHANGED_DETAILS`).
- `try/except ValidationError` with a fixed sentence (MS Exchange).
- `schema_with_defaults` (`config_builder.py:58-66`) reads `placeholder`/`default` from config classes; it touches JSON schema, not error text. No label/title mapping for fields found in the test path.

---

## 3. Documentation Findings

### Guides and Architecture Docs

- `.ai-run/guides/development/error-handling.md`: "Sanitized Failures" — return a stable message and log detailed context; "Accurate Error Details" — one message per failure mode. It cites the handler at `src/codemie/rest_api/main.py:804`; the handler found by codegraph is at `main.py:1954`. **Conflict**: trust source (1954). The guide also documents `_database_errors`, which maps `SQLAlchemyError` to a fixed 503 with no SQL or bind values (workflow router). Same pattern would apply to the generic catch.
- `.ai-run/guides/development/logging-patterns.md`: "Context In Messages" — avoid logging raw tokens or credentials; "Severity" — expected validation failures are not error logs. The handler cites `main.py:826` for 5xx logging; codegraph found `main.py:1968`. Same conflict; trust source.
- Not read: `security-patterns.md`, `configuration-patterns.md`, `integration/external-services.md`.

### Architectural Decisions

- None recorded for this area. No ADR found in the searched paths.

### Derived Conventions

- Fixed user sentence on validation failure (MS Exchange, `settings_tester.py:153-158`).
- Log server side, return a fixed message on unexpected failure (guide; not implemented in the catch today).

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/service/settings/test_settings_tester.py`: per-handler success/failure tests with mocks for Jira (`:84-138`), Confluence (`:153-168`), Email (`:183-227`), Zephyr (`:246-267`), Git (`:288-315`), Sonar (`:342-365`), SharePoint (`:403-443`), SQL all dialects (`:460-621`), MS Exchange (`:665-749`), by-id endpoint and secret rules (`:796-1235`).
- `tests/codemie/service/settings/test_settings_tester.py:686-697`: MS Exchange invalid config is sanitised (asserts the exact fixed sentence and absence of tenant id and `ValidationError`).
- `tests/codemie/rest_api/routers/test_user_settings_crud.py:737-815`: router tests for `POST /v1/settings/test/` (success, failure, tester raises `Exception("Connection timeout")` → 422 with code and message asserted).
- `tests/codemie_tools/utils/test_common.py:32-47`: `humanize_error` unit tests (regular error, two pydantic cases).
- `tests/codemie_tools/git/bitbucket/test_bitbucket_errors.py:59`: `humanize_error` via bitbucket validation.

### Testing Framework and Patterns

- pytest with `@patch` on `codemie.service.settings.settings_tester.*` symbols; `AsyncClient` with `ASGITransport(app=app)` for router tests; `pytest.raises(ExtendedHTTPException)` around direct router-function calls.
- Config construction in tests uses dict/`CredentialValues` lists.
- Framework version: not checked.

### Coverage Gaps

- No parametrized test of constructor-level `ValidationError` across handlers 1-15. Searched for `ValidationError` / `input_value` in `tests/codemie/service/settings`; only the Exchange test (`:697`) asserts sanitisation.
- No router test asserting 422 `details` contains no `input_value`, no `type=`, no `errors.pydantic.dev`. The existing crud test (`:797-815`) asserts code and message only.
- No test that a non-validation exception is logged with its traceback at the catch.
- `SettingsTesterHandlerNotFound` path (`settings_tester.py:124`, router catch at `user_settings.py:346`) not covered for the message text.
- Git handler and humanize path for SQL raw-driver text: no test found asserting sanitisation.

---

## 5. Configuration and Environment

### Environment Variables

- None read in the test path. Customer tool defaults are read via `get_tool_default` (`src/codemie_tools/base/models.py`; `config_builder.py:46`) and affect whether a field is "missing" (for example, Email `url`, Zephyr `url`, Jira fields).

### Configuration Files

- `src/codemie/service/settings/config_builder.py:35-66`: `CUSTOMER_DEFAULTS`, `CUSTOMER_PLACEHOLDERS` class attributes; `build_config` merges defaults for keys the customer did not supply.
- Config files for tool defaults: not located in this run.

### Feature Flags and Deployment Concerns

- None found in the test path.
- Secrets: decrypt through `EncryptionFactory` (`base_settings.py:50`, `:75-87`). Decrypt failures for tolerant keys are logged with type only (`base_settings.py:83-86`).

---

## 6. Risk Indicators

- **Primary symptom source is the generic catch**: `user_settings.py:346-352` puts `str(e)` in `details`. Constructor `ValidationError` from the 15 handlers reaches it because no handler catches it (`settings_tester.py:168-238`). Name: `user_settings.py`, `settings_tester.py`.
- **`humanize_error` does not cover the reported path**: it is only called inside `healthcheck()` (`codemie_tool.py:263`, `toolkit.py:155`). Reusing it as-is leaves constructor errors unhandled. Existing mechanism for the same purpose: MS Exchange try/except (`settings_tester.py:153-158`), which the task must keep.
- **Shared-function blast radius**: `humanize_error` (`src/codemie_tools/base/utils.py:184`) is used by 34 healthcheck callers; extending it changes all of them and its three unit tests (`tests/codemie_tools/utils/test_common.py`). Code location: `src/codemie_tools` is a separate package in this repository.
- **Credential exposure through pydantic input**: `Config(**self.credential_values)` receives all decrypted credentials (`settings_tester.py:118`, `base_settings.py:75-87`). Any model-level or missing-field error renders the dict. Speculative: exposure depends on pydantic rendering; not reproduced.
- **Empty loc from model validators**: `ExchangeToolConfig` `after`-validator (`ms_exchange/models.py:58-67`) and the `before` validators produce errors with empty or non-field loc; a loc-based label map must handle empty loc or output will start with `": "` (`utils.py:194` behaviour).
- **Field label map does not exist**: no label/title mapping found for config fields. Speculative: the change will need a label map per config class (14 classes plus Exchange), or derive labels from `json_schema_extra`/`description` (`ZephyrConfig` `url`, `models.py:27`). Not verified which source is authoritative.
- **Legacy-key remapping**: Kubernetes, AWS, Azure, GCP `before`-validators (`kubernetes/models.py:51-60`, `aws/models.py:59-72`, `azure/models.py:53-66`, `gcp/models.py:36-43`) rename keys. A `missing` error for a new key name may refer to a legacy name the user supplied. Speculative: a label map must use the post-remap name.
- **Non-validation text already unsanitised on the healthcheck path**: `humanize_error` returns `str(e)` for non-validation errors (`utils.py:189-190`), and SQL `healthcheck` raises raw driver text (`sql/handlers/relational/__init__.py:56-66`, `influxdb/__init__.py:57`). These reach the 400 `details` (`user_settings.py:358`). Outside the ticket's ValidationError symptom, same class of leak.
- **No logging on the 422 path**: `user_settings.py:346-352` and `main.py:1968-1969` log nothing for 422/400. Adding server-side logging of the original exception is new behaviour. Guide `logging-patterns.md` "Severity" prefers warning for expected validation failures.
- **Guide line references stale**: `error-handling.md` cites `main.py:804`, `logging-patterns.md` cites `main.py:826`; source is at `main.py:1954-1969`. Trust source.
- **Test gaps** (Section 4): no parametrized coverage across 15 handlers; no router-level assertion on `details`.
- **Outside repository, unverified**: UI rendering of `details` (`codemie-ui/TestIntegration.tsx`, `api.ts`); update path `user_settings.py:253-264` not read.

---

## 7. Summary for Complexity Assessment

The change surface is the REST test endpoint (`user_settings.py:304-362`, one catch block), the service dispatcher (`settings_tester.py`, 15 handlers at lines 150-238), and a shared formatter (`humanize_error`, `src/codemie_tools/base/utils.py:184`, used by 34 healthcheck callers across `src/codemie_tools`). The reported symptom traces to one path: constructor-level pydantic `ValidationError` from `Config(**self.credential_values)` is not caught by any handler and reaches the generic catch, which returns `str(e)`. Handlers themselves are one-line dispatchers, so the shared behaviour is a single new helper plus per-handler construction wrapping, or one catch point at the router. Existing precedent exists in the same file (MS Exchange, fixed sentence).

Technical novelty is low to medium: pydantic v2 error handling is used elsewhere (`InvalidResolveRequestError`, `humanize_error`), but no field-label mapping exists and the 15 config classes need a readable name for each missing field. Speculative: a label map per class is the main new surface.

Test coverage posture is thin for this path. Only the MS Exchange handler has a sanitisation test (`test_settings_tester.py:686-697`). The router crud test asserts code and message only (`test_user_settings_crud.py:797-815`). No test covers the generic catch's `details`, no test asserts absence of `input_value` or doc links, and no test covers logging. Key risks: credentials in the constructor input (decrypted dict), `humanize_error` shared with 34 callers, empty-loc errors from model validators, and unsanitised non-validation healthcheck text (SQL driver messages) that passes the same 400 path.

---

## 8. External References

None outside this repository named by the task. In-repository paths named by `task_context` (`user_settings.py`, `settings_tester.py`, `humanize_error`, `TestIntegration.tsx`, `api.ts`) were checked as described in Section 2; the two UI files are in `codemie-ui` and were not read.

## Facts Added by Review

Researched for the names the spec relies on, after the analysis above was written. Read like the facts layer; where a line here contradicts one above, this one was read later.

- Repo-wide `src/codemie` uses are unrelated local variables or fields: `agents/langgraph_agent.py:955,1152`, `rest_api/models/conversation.py:748`, `service/conversation/message_exporter.py:319`, and `original_user_message` fields at `core/tool_call_pending.py:34` and `rest_api/models/conversation_pause.py:61`.
- Test-only closure `user_message` at `tests/codemie/service/codeminions/sessions/test_status_emission_pg.py:75`.
- `USER_MESSAGE` at `src/codemie/service/codeminions/event_kinds.py:45` is a different identifier in the codeminions event domain.
- Path behaviour today: the path of `test_setting` (`user_settings.py:309-362`) never reads or sets an attribute named `user_message`.
- Entry point: `user_settings.py:343` (`SettingsTester(request).test()`), the only `SettingsTester(` construction in `src`.
- `build_config` (`src/codemie/service/settings/config_builder.py:52-55`) merges `_customer_values(JiraConfig, "CUSTOMER_DEFAULTS")` under the supplied values, so supplied keys win. `_customer_values` (lines 38-49) keeps only truthy `customer_config.get_tool_default("jira", key)` values. `JiraConfig.CUSTOMER_DEFAULTS` is `{"url": "url", "cloud": "cloud"}` (`src/codemie_integrations/config/jira.py:31`).
- Healthcheck: `CodeMieTool.healthcheck` (`src/codemie_tools/base/codemie_tool.py:259-264`) wraps only `self._healthcheck()` in `try`; on any `Exception` it returns `(False, humanize_error(e))`. `humanize_error` (`src/codemie_tools/base/utils.py:184-198`) returns `str(error)` for non-pydantic exceptions.
- `GenericJiraIssueTool._healthcheck` (`src/codemie_tools/core/project_management/jira/tools.py:364-380`) calls `_ensure_client()` (which may resolve credentials and call `validate_jira_creds`), then GETs the test URL. On non-200, unparseable JSON or missing `displayName` it raises `AssertionError(JIRA_ERROR_MSG)`.
- Propagation today: such an exception escapes `_test_jira` and `test()`, and is caught by the generic `except Exception as e` at `user_settings.py:346-352`. That branch returns 422 with `details=f"An error occurred while trying to test the setting: {str(e)}"`.
- `_test_ms_exchange` `except Exception:` at `settings_tester.py:163-164` returns `InternalError.MESSAGE` with no log call.
- `test_setting` generic catch `user_settings.py:346-352` has no log call.
- The only logging on these responses is in the app-level handler, `src/codemie/rest_api/main.py:1954-1982` (`extended_http_exception_handler`):
- `exc_info=True` appears in roughly 60+ `src/codemie` modules (e.g. `agents/assistant_agent.py`, `datasource/loader/*`). Consumer of record-level `exc_info`: `src/codemie/configs/logger.py:37-41` — when `record.exc_info` is set, the formatter replaces `record.msg` with `repr(formatException(record.exc_info))` and clears `record.exc_info`. Only those lines were read.
- `_test_jira` builds the config through `build_config` (customer defaults applied, supplied values win) while the other handlers construct configs directly. Location: `settings_tester.py:186`. Alternative: direct construction from `self.credential_values`. Reason: none recorded in code. Note: customer defaults are stored in `tool_defaults`, which only `build_config` consults on this path.
- Generic catch returns the raw exception text as 422 details. Location: `user_settings.py:350`. Reason: none found. Alternative in code: the `_test_ms_exchange` local-catch pattern (`settings_tester.py:153-158`).
- Logging on 4xx is at WARNING with details included. Location: `main.py:1978-1979`. Reason: none recorded in code.
- "`user_message` attribute on `IntegrationConfigError`" (spec.md:50): names a class that does not exist; the attribute is new. Unverified against any existing convention in the settings package. No verdict.
- "`_test_jira` routes its `build_config` call through the same helper" (spec.md:50): `_test_jira` currently calls `build_config` at `settings_tester.py:186` and nothing else in the file does. Holds as a description of today's call site.
- "generic catch logging ... unexpected exception logs at ERROR with exc_info" (spec.md:61): no logger exists in `user_settings.py` or `settings_tester.py` today; the generic catch emits no log line. Contradicted as a description of current behaviour; the app handler logs 4xx at WARNING without traceback (`main.py:1978-1979`). No verdict on the proposed change.
- "Logs ... no input value" (spec.md:61): the app handler logs `exc.details` (`main.py:1978`), which for the generic catch carries `str(e)` of the raised exception (`user_settings.py:350`). Holds as current behaviour: details are logged verbatim.
- `_test_jira` (`settings_tester.py:185`): consumers are the `handlers` dict (`settings_tester.py:131`) and tests `tests/codemie/service/settings/test_settings_tester.py:122-149` (`test_test_jira_success` / `test_test_jira_fail`, which patch `GenericJiraIssueTool.healthcheck` and call `_test_jira()` directly) and `tests/codemie/service/settings/test_jira_customer_defaults_call_sites.py:75-88` (patches `settings_tester.GenericJiraIssueTool` and asserts the built config has customer `url` and `cloud`).
- `build_config` (`config_builder.py:52`): 13 callers per codegraph, including `service/integration_credentials/resolver.py`, `service/settings/settings.py`, `service/tools/discovery/tool_discovery_service.py` and `settings_tester.py:186`. A change to `build_config` itself reaches all of them; a change in `_test_jira` alone does not.
- `exc_info`: consumers are the app handler (`main.py:1969`) and the formatter (`configs/logger.py:37-41`). Changing the generic catch's logging does not change these.
- `SettingsTester.test()` (`settings_tester.py:120`): single src caller `user_settings.py:343`; tests in `test_settings_tester.py`.
