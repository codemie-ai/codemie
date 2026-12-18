# EPMCDME-8754: User-friendly errors for failed integration tests

Branch: EPMCDME-8754_sanitize-integration-test-errors (backend repo only)

## Problem

An admin runs Integration Settings > Test on a partly filled integration. Three shapes reach the modal today, all through `test_setting` (`src/codemie/rest_api/routers/user_settings.py:304-362`):

1. **Default-less required fields** (for example SQL `host` and `port`, Zephyr `token`). The constructor raises a pydantic `ValidationError`. `SettingsTester` has no try around it, so the generic catch (`user_settings.py:346-352`) puts `str(e)` in the 422 `details`. That text includes the rejected input, which is the full decrypted credential dict, so it can carry secrets.
2. **Lazy required fields** (`RequiredField`, default `""`). Construction succeeds with nothing set. Report Portal `api_key` and `project` are `RequiredField` with no value (`report_portal/models.py:41-51`), so `BaseReportPortalTool` leaves `client` as None (`report_portal/tools.py:63-64`) and `healthcheck` raises `AttributeError`. `humanize_error` returns that text and the 400 `details` carry it (`codemie_tool.py:259-264`). No field is named. The ticket's example `type=missing` fits shape 1, not Report Portal.
3. **Other exceptions and driver text.** The generic catch returns `str(e)`. Provider and driver text on the healthcheck path (for example SQL `Cannot connect to database: ...`) reaches the 400 `details` unchanged.

## Intent

An admin who tests a partly filled integration sees which fields to fill in and what to do next. Nothing else reaches the modal: no types, input values, traces, validator links or credentials. Driver and provider text on the healthcheck path is a known gap (K1).

## Acceptance criteria

- **AC1.** Validation failures read "Required fields missing: <labels>" or "Invalid value for <labels>", with form labels (D4). Unexpected failures get a plain sentence (D7).
- **AC2.** Met for constructor validation, the required-field check, and unexpected exceptions in the router catch. **Not met** for SQL and InfluxDB driver text on the healthcheck path. That conflicts with the ticket's "no internal exception details to end users" for those integrations, until K1 is closed.
- **AC3.** Only fields that failed are named, by label. Help text is the neutral sentence (D8).
- **AC4.** Verified with partial, invalid and valid configs (test plan). Valid configs keep their current results.
- **AC5.** Report Portal with URL, API key and project empty shows "Required fields missing" naming the empty fields, with no `AttributeError` or `NoneType` text.

## Non-goals

- **NG1.** The update path (`user_settings.py:253-264`) is out of scope. The helper is written so it can be reused there later.
- **NG2.** MS Exchange keeps its fixed sentence (`settings_tester.py:150-165`).
- **NG3.** No UI change (`TestIntegration.tsx`, `api.ts`).
- **NG4.** Driver and provider text on the healthcheck path is unchanged (K1, D11).
- **NG5.** `humanize_error` (`src/codemie_tools/base/utils.py:184`) is not modified. It has 34 healthcheck callers.
- **NG6.** HTTP status codes are unchanged. Validation failures stay 422; the 400 path is unchanged.
- **NG7.** `SettingsTester` keeps its credential merge and decrypt.
- **NG8.** `RequiredField` stays lazy. Stored partial settings still load (`settings.py:1007`, `1028`). The check runs on the test path only.
- **NG9.** Tool-level `_validate_config` overrides (GitLab, SharePoint) are not run on the test path. Their extra rules still apply only at run time, as today.

## Decisions

- **D1. Keep the 422 status and the message "Cannot test specified setting", and put the sanitised text in `details`, over changing the status to 400 or a new message.** The status and message are a contract the UI already handles. — user
- **D2. Build the new helper by sharing `humanize_error`'s loc and msg extraction approach, over changing `humanize_error` itself.** The 34 healthcheck callers keep their current output. — user
- **D3. Add one shared `_validated_config(config_cls, values)` helper that wraps the 15 constructor calls, over a try block in each handler.** It raises a service-level error carrying the user-facing message, over returning a tuple. — user
- **D4. Map each error to a label from an explicit per-class map keyed by the post-remap field name, with a humanised fallback (snake_case to words, first letter capitalised), over deriving labels from `json_schema_extra`.** The map covers the legacy-key remapping in Kubernetes, AWS, Azure and GCP, so a missing legacy key is reported under its current name. — user
- **D5. Build messages from each error's `loc` and `msg` only, never `input` or `ctx`.** — user
- **D6. Missing fields read "Required fields missing: <labels>"; other errors read "Invalid value for <labels>"; an error with an empty `loc` shows its msg alone, with no leading ": ".** The helper does not use `humanize_error`'s `.capitalize()`, which would lowercase labels. — user
- **D7. The generic catch returns the fixed sentence "An unexpected error occurred while testing this integration. Try again; if the problem persists, contact support.", logs the full traceback server-side, and logs only the setting type and no credential values.** — user
  - *Amendment (EPMCDME-8754 review fix, user decision):* the server log keeps only the setting type, the exception type and the frame locations (file, line, function). The raw exception text and the full traceback text are not logged, because tool-raised exception text can carry credentials such as a token in a URL. Replaces "logs the full traceback server-side" above; R1 is resolved by this amendment.
- **D8. The help text for the validation path and the generic catch is a neutral sentence that names no alias: "Fill in the fields named above, then test again. If the problem persists, contact support." `INVALID_SETTING_DATA_MSG` stays on the alias pre-check only.** Reusing it on the 422 sent the admin to the name field first (AR-5). — my call
- **D9. Validation failures are logged at WARNING with the config class name and the loc and type of each error only.** Expected validation failures are not error logs under `logging-patterns.md`. — my call
- **D10. `SettingsTesterHandlerNotFound` falls into the generic catch.** The type name is already known to the caller, so the message stays generic. — my call
- **D11. Non-validation driver and provider text on the healthcheck path is left unchanged for this ticket.** — user, answers AR-2
- **D12. On the test path, check the fields marked `required_at_runtime` before `healthcheck`, using the D4 label map, over making `RequiredField` strict.** Strict defaults would reach stored partial settings and other owners (NG8). — user, answers AR-1
- **D13. Wording comes from each error's `loc` and its pydantic error `type`, never from `msg`.** `missing` gives "Required fields missing"; any other per-field type gives "Invalid value for"; an empty `loc` gives "The integration settings are invalid. Check the fields for this integration." A validator's `msg` can repeat a rejected value (AR-3). This amends D5 and D6. — my call
  - *Amendment (EPMCDME-8754 review fix, user decision):* an empty `loc` with blank SQL fields keeps the named-field wording, "Required fields missing: <labels>" (for example "Required fields missing: Host, Port"), instead of the fixed sentence above. The fixed sentence applies only when no field can be named.
- **D14. The helper builds every config through `build_config(config_cls, values)`, over calling the constructor directly.** This keeps Jira's customer defaults (`settings_tester.py:186`, `config_builder.py:52-55`). It amends D3. — my call
- **D15. `IntegrationConfigError` stands beside `humanize_error` and `ExtendedHTTPException` by decision.** It is a service-level error with no HTTP status, so the update path (NG1) can reuse the helper without an HTTP dependency. The router maps it to 422 once. — my call

## Approach

1. In `settings_tester.py`, add `_validated_config(config_cls, values)`. It calls `build_config` (D14). On `ValidationError` it raises `IntegrationConfigError` with the D13 wording and D4 labels. Then it reads each `required_at_runtime` field, the marker `_get_missing_required_fields` reads (`codemie_tool.py:302-312`), and raises "Required fields missing" for empty ones (D12). Constructor errors win when both occur.
2. Replace each of the 15 `Config(**self.credential_values)` and `build_config` calls with `_validated_config`. MS Exchange and Git are unchanged.
3. Per-class label map next to the helper, keyed by the post-remap field name, with the D4 fallback.
4. `test_setting`: add `except IntegrationConfigError as e` before the generic catch. Return 422, "Cannot test specified setting", `details=e.user_message`, and the D8 help. Log per D9.
5. Generic catch: `logger.exception` with the setting type (D7). Return the fixed sentence and the D8 help.

**Coverage by handler (AR-1).** Every one of the 15 handlers is covered by one of two checks. Shape 1 (default-less field, verified for SQL `host` and `port` and Zephyr `token` in the review) is caught by the constructor. Shape 2 (`RequiredField` with empty default, verified for Report Portal) is caught by the D12 check before the tool is built. The other classes are lazy by default, per the review's reading, so the test plan lists each class's marked fields. Git has no config class and goes through `humanize_error` as today.

## Test plan

- **Parametrised over the 15 handlers, three cases.** (a) All marked fields empty: 422 names each marked field's label. (b) A default-less field missing: the constructor path names that label. (c) An invalid value: "Invalid value for <label>". Each asserts no `input_value`, `type=`, `input_type`, `errors.pydantic.dev`, `AttributeError`, `NoneType`, or supplied secret.
- **Empty-loc model validator:** fixed sentence, no leading ": ".
- **SQL invalid dialect:** details show the label only. This confirms `SQLConfig.validate_dialect` is active (AR-3).
- **Label-map test:** every `required_at_runtime` field of the 15 classes has a map entry. A rename fails it.
- **Valid config per handler:** a fully valid dict passes the check and reaches `healthcheck` (mocked). Existing success tests pass unchanged.
- **Jira:** a valid config with the customer default URL absent from the dict raises no URL error. `test_jira_customer_defaults_call_sites.py` passes unchanged (AR-4).
- **Router:** validation failure gives 422, the message, the D8 help, and labels-only details. Unexpected exception gives the fixed sentence, and details contain no exception text.
- **Caplog:** the validation WARNING holds loc and type, with no input value or secret. The unexpected-exception ERROR has `exc_info` and the setting type, with no credential value (fixture without a secret).
- **Stored secret on the `setting_id` path:** the secret is absent from details and from caplog (AR-7).
- **Regression:** `tests/codemie_tools/utils/test_common.py` and `test_bitbucket_errors.py` pass unchanged. MS Exchange test `test_settings_tester.py:686-697` passes unchanged.

## Open risks

- **K1 (known gap, AR-2, D11).** SQL and InfluxDB driver text on the healthcheck path (for example `sql/handlers/relational/__init__.py:56-66`) still reaches the 400 `details` and the WARNING log. This conflicts with the ticket's "no internal exception details" criterion for those integrations. Owner and ticket: none assigned yet. Follow-up: map driver errors to fixed categories at the source in `codemie_tools`. The update path (NG1) has the same text.
- **R1 (AR-7, D7).** The full traceback logged at ERROR can include exception text, for example decrypt failures (`base_settings.py:81`) or other constructor exceptions. Not shown to carry a secret. The requester may choose traceback frames only. Not changed here.
- **R2 (AR-3).** Response text no longer uses validator `msg` (D13). A custom validator's message can still appear in the R1 traceback. Its class is covered only by the fixtures written.
- **R3.** A `required_at_runtime` field that is legitimately empty in a valid configuration (conditional on auth type, or optional at healthcheck) would block a test that works today. Check each marked field per class, and run the valid-config case per auth type.
- **R4.** A field the healthcheck needs but does not mark still reaches it as an attribute error. The all-empty case in the test plan measures this.
- **R5 (AR-4).** `build_config` applies `CUSTOMER_DEFAULTS` for any class that declares them. Only Jira is verified. Others change test-path inputs.
- **R6 (AR-6).** `IntegrationConfigError` is a second carrier beside `ExtendedHTTPException`. The requester may prefer raising `ExtendedHTTPException` from the helper. Not applied.
- **R7 (NG3).** `TestIntegration.tsx` and `api.ts` were not read. Whether the modal renders `details` as text or HTML is unverified (`codemie-ui/src/pages/integrations/utils/getErrorMessage.ts:28-30` joins with a break tag).
- **R8.** The analysis's task statement 10 is wrong. The ticket's `type=missing` example fits SQL, not Report Portal.
