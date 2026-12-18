# EPMCDME-8754 Sanitise Integration Test Errors Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** On Integration Settings > Test, a failed test shows the admin the fields to fill in, and nothing internal: no pydantic types, input values, traces, doc links or credentials.

**Architecture:** One helper `_validated_config` in `settings_tester.py` builds every config for the 15 handlers through `build_config`, turns constructor errors and missing marked fields into an `IntegrationConfigError` with a user message, and the router maps that to the existing 422. The generic catch returns a fixed sentence and logs the traceback server-side.

**Tech Stack:** Python, Pydantic v2, FastAPI, pytest (`caplog`, `AsyncClient`/`ASGITransport`).

**Spec:** `docs/superpowers/tasks/2026-12-15-EPMCDME-8754-sanitize-integration-test-errors/spec.md` (decisions D1-D15, non-goals NG1-NG9). Analysis: `technical-analysis.md` in the same folder.

Commit per task using the repository's existing convention.

## Global Constraints

- Status 422 and message "Cannot test specified setting" stay (D1, NG6).
- Validation details: "Required fields missing: <labels>" or "Invalid value for <labels>", labels joined with ", " (D6, D13).
- Empty-loc error: "The integration settings are invalid. Check the fields for this integration." (D13).
- Help on validation and generic paths: "Fill in the fields named above, then test again. If the problem persists, contact support." (D8). `INVALID_SETTING_DATA_MSG` stays on the alias pre-check only.
- Generic details: "An unexpected error occurred while testing this integration. Try again; if the problem persists, contact support." (D7).
- Messages use `loc` and error `type` only, never `msg`, `input` or `ctx` (D5, D13).
- Do not change `humanize_error`, MS Exchange, Git, the update path, UI, or driver text (NG1-NG5).

## Review Focus

1. Report Portal with URL, API key and project empty names all three labels, with no `AttributeError`/`NoneType` text. Owner: Task 2.
2. SQL with `host`/`port` absent names their labels. The model-level error comes from the `mode="before"` validator, so the conditional check names them. Owner: Task 1.
3. Invalid SQL dialect shows its label only, with no dialect value. Owner: Task 1.
4. SharePoint delegated config (`auth_type="oauth"`, no app fields) is not blocked by the test-path check. Owner: Task 1.
5. Jira config without `url` in the dict receives the customer default and raises no URL error. Owner: Task 2.

Every test in the new file asserts absence of: `input_value`, `type=`, `input_type`, `errors.pydantic.dev`, `AttributeError`, `NoneType`, and the supplied secret `sek-TEST-7781`.

---

### Task 1: Error carrier, label map and `_validated_config`

**Files:**
- Modify: `src/codemie/service/settings/settings_tester.py`
- Create: `tests/codemie/service/settings/test_settings_tester_validation.py`

**Interfaces:**
- Produces: `class IntegrationConfigError(Exception)` with attribute `user_message: str`.
- Produces: `_validated_config(config_cls: type[T], values: Mapping[str, Any]) -> T`. It calls `build_config(config_cls, values)`. On `ValidationError` it raises `IntegrationConfigError`. After a successful build it checks marked fields (see rules below).
- Produces: `_FIELD_LABELS: dict[type, dict[str, str]]` keyed by class, with post-remap field names. Fallback: `field_name.replace("_", " ").capitalize()`.
- Consumes: `build_config` from `codemie.service.settings.config_builder`.

Test-first: yes — `test_missing_field_named_by_label` fails: Zephyr without `token` does not yet raise `IntegrationConfigError` with "Required fields missing: Token".

Rules inside `_validated_config`:
- Field-level pydantic error (non-empty loc): `type == "missing"` gives "Required fields missing: <labels>"; any other type gives "Invalid value for <labels>". Labels are unique, in error order.
- Model-level error (empty loc): if the class has a conditional rule (SQL only), compute missing names from the raw `values` and emit "Required fields missing: <labels>" when any. Otherwise emit the D13 empty-loc sentence.
- After a successful build: for each field with `required_at_runtime` (the marker `_get_missing_required_fields` reads), raise "Required fields missing" for blank values. Exception: SharePoint's `tenant_id`, `client_id`, `client_secret` are checked only when `auth_type == "app"`.
- SQL conditional rule (plan decision, not in the spec): `host` or `url`, `port`, `dialect` always; `username`, `password`, `database_name` when dialect is not `influxdb`; `token`, `org`, `bucket` when dialect is `influxdb`.

- [ ] **Step 1: Write the failing tests**

In `test_settings_tester_validation.py`, with `SettingsTester` patched as the existing suites do:
- `test_missing_field_named_by_label`: Zephyr with no `token` gives `details == "Required fields missing: Token"`.
- `test_invalid_value_named_by_label`: an int where a bool is expected gives `"Invalid value for <label>"`.
- `test_empty_loc_uses_fixed_sentence`: a `ValueError` from a model validator without a conditional rule gives the D13 sentence, with no leading ": ".
- `test_sql_missing_host_port_named`: SQL `dialect="postgres"`, username/password/database set, no host or port gives "Required fields missing: Host, Port".
- `test_sql_invalid_dialect_label_only`: `dialect="oracle"` gives "Invalid value for Dialect" and does not contain "oracle".
- `test_sharepoint_oauth_skips_app_fields`: `auth_type="oauth"`, `access_token` set, no tenant/client/secret, no exception.
- `test_sharepoint_app_requires_fields`: `auth_type="app"`, nothing else gives "Required fields missing: Tenant ID, Client ID, Client secret".
- `test_label_map_covers_marked_fields`: iterate the 15 classes and assert every `required_at_runtime` field has a `_FIELD_LABELS` entry.
- `test_jira_customer_default_applied`: the Jira dict has no `url`, the customer default supplies it, and no error is raised.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/codemie/service/settings/test_settings_tester_validation.py -v`
Expected: FAIL with `ImportError` for `IntegrationConfigError` or `_validated_config`.

- [ ] **Step 3: Implement `IntegrationConfigError`, `_FIELD_LABELS`, the SQL conditional rule and `_validated_config` in `settings_tester.py`**

`IntegrationConfigError` is a plain `Exception` subclass beside `SettingsTesterHandlerNotFound` (D15). Labels for the marked fields follow the per-class table below.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/codemie/service/settings/test_settings_tester_validation.py -v`
Expected: PASS for all nine tests.

- [ ] **Step 5: Commit**

---

### Task 2: Route the 15 handlers through `_validated_config`

**Files:**
- Modify: `src/codemie/service/settings/settings_tester.py` (handlers at lines 167-238, except `_test_ms_exchange` and `_test_git`)
- Modify: `tests/codemie/service/settings/test_settings_tester_validation.py`

**Interfaces:**
- Consumes: `_validated_config` from Task 1.
- Produces: each `_test_<type>` builds its config with `_validated_config(<Config>, self.credential_values)`.

Test-first: yes — `test_partial_names_fields` (parametrised over the 15 handlers) fails: the constructor path currently raises raw pydantic or `AttributeError` text instead of "Required fields missing: <labels>".

- [ ] **Step 1: Write the failing tests**

Add one `@pytest.mark.parametrize` over the 15 handlers. Each row is `(credential_type, config_cls, partial_values, invalid_values, valid_values)`:
- `test_partial_names_fields`: `partial_values` (marked fields empty, or default-less fields absent) gives `IntegrationConfigError` whose `user_message` starts with "Required fields missing:" for every row that has a marked or default-less field. Jira and Confluence have none, so for them the case asserts only the absence of forbidden text.
- `test_invalid_names_label`: `invalid_values` gives "Invalid value for" and no forbidden text.
- `test_valid_reaches_healthcheck`: `valid_values` passes the check and calls `healthcheck` (mocked).
- `test_no_internal_text`: every failing row asserts the forbidden-substring list from Review Focus.
- `test_report_portal_all_empty`: url, api_key and project all `""` gives "Required fields missing: URL, API key, Project" (AC5).

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/codemie/service/settings/test_settings_tester_validation.py -v -k "partial or invalid or valid or no_internal or report_portal"`
Expected: FAIL, with `AttributeError` or raw pydantic text in `details`.

- [ ] **Step 3: Replace the 15 constructor calls with `_validated_config`**

Each handler body becomes one line, for example `_validated_config(XWikiConfig, self.credential_values)` passed into the existing tool constructor. Jira's call already uses `build_config`, so it moves to the helper with unchanged behaviour (D14).

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/codemie/service/settings/test_settings_tester_validation.py tests/codemie/service/settings/test_settings_tester.py tests/codemie/service/settings/test_jira_customer_defaults_call_sites.py -v`
Expected: PASS. The existing success and failure tests are unchanged, and `test_settings_tester.py:686-697` (MS Exchange) passes.

- [ ] **Step 5: Commit**

---

### Task 3: Router mapping and logging

**Files:**
- Modify: `src/codemie/rest_api/routers/user_settings.py` (`test_setting`, lines 304-362; generic catch, lines 346-352)
- Modify: `tests/codemie/rest_api/routers/test_user_settings_crud.py`

**Interfaces:**
- Consumes: `IntegrationConfigError.user_message` from Task 1.

Test-first: yes — `test_validation_failure_returns_labels_only` fails: the router's generic catch returns `str(e)` in 422 details and does not map `IntegrationConfigError`.

Router steps:
- `except IntegrationConfigError as e`, placed before the generic catch: log WARNING with the config class name and each error's `loc` and `type` only. Return `ExtendedHTTPException(code=422, message="Cannot test specified setting", details=e.user_message, help=<D8 text>)`.
- Generic `except Exception`: `logger.exception` with the setting type. Return 422 with the D7 sentence as details and the D8 help. `SettingsTesterHandlerNotFound` falls here (D10).

- [ ] **Step 1: Write the failing router tests**

In `test_user_settings_crud.py`, add:
- `test_validation_failure_returns_labels_only`: 422, message, D8 help, `details` labels only.
- `test_validation_warning_has_no_value_or_secret`: `caplog` on the codemie logger shows one WARNING record with no `input_value` and no `sek-TEST-7781`, and it contains the loc and type.
- `test_unexpected_exception_fixed_sentence`: a patched tester raising `Exception("boom-internal")` gives the D7 sentence, `"boom-internal"` is absent from the response, and caplog has an ERROR record with `exc_info` and the setting type.
- `test_stored_secret_on_setting_id_path`: a stored secret, the endpoint unchanged, and a validation failure gives no `sek-TEST-7781` in details or caplog.
- `test_handler_not_found_generic`: `SettingsTesterHandlerNotFound` gives the D7 sentence.

Keep the existing test at lines 797-815 unchanged; it asserts code and message only.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/codemie/rest_api/routers/test_user_settings_crud.py -v -k "validation or unexpected or stored_secret or handler_not_found"`
Expected: FAIL, because the catch returns `str(e)` and logs nothing.

- [ ] **Step 3: Implement the router branches**

Use the module logger pattern of the sibling routers in `rest_api/routers/`. No new formatter.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/codemie/rest_api/routers/test_user_settings_crud.py tests/codemie/rest_api/routers/test_user_settings.py -v`
Expected: PASS. Regression, run once in this task: `pytest tests/codemie_tools/utils/test_common.py tests/codemie_tools/git/bitbucket/test_bitbucket_errors.py -v` passes unchanged.

- [ ] **Step 5: Commit**

---

## Per-class verification (R3 and R5)

Verified by reading each config class, not by assumption.

| Class (file) | Marked fields (`RequiredField`) | Alternative auth | R3 decision |
|---|---|---|---|
| XWiki | none (`token` default `""`) | Basic vs Bearer, `use_bearer` | No marked fields; no check |
| ServiceNow | url, api_key | none | keep |
| SharePoint | tenant_id, client_id, client_secret | `auth_type` `app` vs delegated (`oauth`, `oauth_codemie`, `oauth_custom`) | Keep markers (tools.py:154 `super()` relies on them). Test-path check only when `auth_type == "app"` |
| Jira | none | `auth_type` pat/oauth | No marked fields; no check |
| Confluence | none | `auth_type` pat/oauth | No marked fields; no check |
| Kubernetes | url, token | none | keep |
| AWS | region, access_key_id, secret_access_key | no IAM-role field in the class | keep |
| GCP | service_account_key | no IAM-role field in the class | keep |
| Azure | subscription_id, tenant_id, client_id, client_secret | no managed-identity field | keep |
| Email | url | `basic` vs `oauth_azure` fields are plain `Optional` | keep (url only) |
| Zephyr | none (`token: str` is default-less) | none | constructor `missing` error names `Token` |
| Xray | base_url, client_id, client_secret | none | keep |
| Sonar | url, token, sonar_project_name | none | keep |
| Report Portal | url, api_key, project | none | keep |
| SQL | dialect (`RequiredField`) | `influxdb` vs SQL | Conditional rule in Task 1, not marked. host/port come from a `mode="before"` validator that raises a model-level error |

R5: `CUSTOMER_DEFAULTS` and `CUSTOMER_PLACEHOLDERS` are declared only by `JiraConfig` (`codemie_integrations/config/jira.py:31-32`). `_customer_values` returns `{}` for the other 14, so `build_config` equals the constructor for them. Behaviour is unchanged for valid configs. Jira's `url` and `cloud` still come from the customer defaults.

Plan-level decisions added beyond the spec: (a) the SQL conditional rule on raw values for model-level errors; (b) the SharePoint auth-aware test-path check with markers kept. SQL's `validate_dialect` is decorated `@classmethod` above `@field_validator`, so it may be inactive. Task 1's invalid-dialect test records which it is.

## Negative-constraint pass

- NG1 (update path): no task edits `user_settings.py:253-264`.
- NG2/NG5 (MS Exchange, `humanize_error`): Task 2 excludes Exchange and Git; no task touches `codemie_tools/base/utils.py`.
- NG3 (no UI): no UI file in any task.
- NG4 (driver text): no task changes SQL/InfluxDB driver or `healthcheck` text.
- NG6 (status codes): Task 3 keeps 422.
- NG7 (credential merge and decrypt): `SettingsTester.__init__` is not edited.
- NG8 (`RequiredField` stays lazy): no field default changes.
- NG9 (tool-level `_validate_config` overrides not run on the test path): no task calls them.

negative-constraints: checked, none violated.
