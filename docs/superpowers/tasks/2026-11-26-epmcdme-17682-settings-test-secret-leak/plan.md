# EPMCDME-17682 Settings Test Secret Leak Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `POST /v1/settings/test/` with a `setting_id` never sends a stored secret to a caller-supplied address.

**Architecture:** In `SettingsTester.__init__`, when `setting_id` is set, compare the caller's non-masked endpoint values with the stored row's before anything is decrypted. Unchanged or absent endpoint: merge stored values as today. Changed endpoint: use caller values only, or refuse with a fixed `ExtendedHTTPException` (the router already re-raises it unchanged).

**Tech Stack:** Python, pydantic `CredentialValues`, pytest with `unittest.mock`.

**Spec:** requirements inline in the dispatch; research in `technical-analysis.md` (same directory). Commit per task using the repository's existing convention.

## Acceptance criteria

- By id with a changed `url`/`ews_url` and a masked secret: refused, no handler or network call, stored secret never reaches a handler.
- By id with a changed endpoint and fresh secrets: test runs on caller values only.
- By id with stored or unchanged endpoint: works as today.
- Same three outcomes for MS_EXCHANGE `auth_type=ntlm` with `ews_url`.
- Refusal message is fixed and does not echo the URL (router test). Regression tests are mock-based and pass in CI.

## Global Constraints

- Backend only. No changes to UI, models, storage, config, or `SettingsService.update_settings`. No new docs pages. No code comments.
- Inline tests (no `setting_id`) behave exactly as today.
- Never mutate the stored `Settings` row's objects (deepcopy before overlay or decrypt).
- Refusal text, exactly: `The endpoint was changed. Re-enter the credentials to test the new endpoint.` No provider text, no URL.

## Review Focus

- Caller sends `host` for SQL where the row stores `url` (alias): treated as changed.
- Caller sends a blank endpoint: changed.
- Port-only change for SQL, or int vs str port: compare as `str`.
- Caller sends the masked placeholder for an endpoint: ignored, not a change.
- Changed endpoint with a fresh secret but a masked second stored secret (Email `smtp_password` and `oauth_client_secret`): refused.

---

### Task 1: Endpoint guard in `SettingsTester.__init__` (URL-bearing types)

**Files:**
- Modify: `src/codemie/service/settings/settings_tester.py:64-79`
- Test: `tests/codemie/service/settings/test_settings_tester.py`

**Interfaces:**
- Produces: module constant `ENDPOINT_KEYS: dict[CredentialTypes, tuple[str, ...]]`; `SettingsTester._endpoint_changed(stored: list[CredentialValues], supplied: list[CredentialValues]) -> bool`; `SettingsTester._ensure_secrets_resupplied(stored, supplied) -> None`, which raises `ExtendedHTTPException(422, "Cannot test specified setting", details=<refusal text>, help=INVALID_SETTING_DATA_MSG's equivalent text from the router)`.
- Initial `ENDPOINT_KEYS` entries are `("url",)` for JIRA, CONFLUENCE, KUBERNETES, ZEPHYR_SCALE, XWIKI, SONAR, SERVICENOW, REPORT_PORTAL. Task 2 completes it.

- [ ] **Step 1: Write failing tests** (JIRA, stored `url`, `username`, `token`; patch `codemie.service.settings.settings_tester.Settings`, and `SettingsTester._decrypt_fields` with an identity side effect, as at `test_settings_tester.py:746-755`). Test names and assertions:
  - `test_by_id_changed_url_masked_secret_is_refused`: `pytest.raises(ExtendedHTTPException)`, `code == 422`, `details` equals the fixed text, attacker URL not in `str(details)` / `message` / `help`; `_decrypt_fields` not called.
  - `test_by_id_changed_url_fresh_secret_uses_caller_values_only`: `instance.credential_values` equals exactly the caller's dict (stored `username` absent, stored token absent).
  - `test_by_id_unchanged_url_merges_stored_secret`: `token` resolves to the stored value when the caller sends the masked token.
  - `test_by_id_trailing_slash_only_difference_is_unchanged` (also surrounding whitespace).
  - `test_by_id_caller_added_endpoint_absent_from_stored_is_changed`: stored row has no `url`; caller sends one with a masked token; refused.
  - `test_by_id_blank_endpoint_is_changed`.
  - `test_by_id_masked_endpoint_value_is_ignored`: caller sends the masked placeholder as `url`; stored values merge.
  - `test_by_id_does_not_mutate_stored_row`: snapshot `[(c.key, c.value)]` of the stored list before and after, in both the unchanged and the changed+fresh paths.
  - `test_inline_request_unchanged`: no `setting_id`, `Settings.get_by_id` not called, values equal caller input.
- [ ] **Step 2: Run** `pytest tests/codemie/service/settings/test_settings_tester.py -k "by_id or inline_request" -v`. Expected: FAIL.
- [ ] **Step 3: Implement.** Order in `__init__`: filter masked caller values, then (only with `setting_id`) `copy.deepcopy` the stored values and the supplied ones, then `_endpoint_changed`. If changed, call `_ensure_secrets_resupplied` and use `[]` as the base, otherwise use the stored copy as the base. Then overlay, `_decrypt_fields`, `_normalize_credential_values`, as today. `_endpoint_changed` is true when any key in `ENDPOINT_KEYS.get(self.credential_type, ())` is supplied and either is absent from the stored row, is blank (`None` or whitespace only), or differs after `str(v).strip().rstrip("/")`. `_ensure_secrets_resupplied` raises when any stored value whose key is in `LIST_OF_SENSITIVE_FIELDS` is non-blank and its key is not in the supplied (already unmasked) list, or has a blank supplied value. Neither method decrypts anything.
- [ ] **Step 4: Run** the same command plus the full file. Expected: PASS, including existing `test_init_with_setting_id*` and `test_ms_exchange_masked_saved_secret_resolves`.
- [ ] **Step 5: Commit.**

Test-first: yes — `test_by_id_changed_url_masked_secret_is_refused` fails today because the stored token is merged and no exception is raised.

### Task 2: Complete endpoint table and MS_EXCHANGE NTLM coverage

**Files:**
- Modify: `src/codemie/service/settings/settings_tester.py` (`ENDPOINT_KEYS` only)
- Test: `tests/codemie/service/settings/test_settings_tester.py` (new `_ntlm_exchange_request` helper beside `_exchange_request`, `:649`)

**Interfaces:**
- Consumes: Task 1 `ENDPOINT_KEYS`, guard behavior.

- [ ] **Step 1: Write failing tests:**
  - `test_endpoint_keys_cover_every_handler_type`: every key of `SettingsTester.handlers` is in `ENDPOINT_KEYS`.
  - Parametrized `test_by_id_changed_endpoint_refused_for_type` over (type, endpoint key, secret key): GIT (`url`, `token`), XRAY (`base_url`, `client_secret`), SHAREPOINT (`url`, `client_secret`), EMAIL (`url`, `smtp_password`) and (`oauth_authority`, `oauth_client_secret`), SQL (`host`, `password`) and (`url` added to a row that stores `host`, `password`), SQL `port` change.
  - NTLM (stored `auth_type=ntlm`, `mailbox`, `ews_url`, `service_account_username`, `service_account_password`), all using `get_client` patched:
    - `test_ms_exchange_ntlm_changed_ews_url_masked_secret_refused`: `get_client` not called, stored password never appears in any call.
    - `test_ms_exchange_ntlm_changed_ews_url_fresh_secret_uses_caller_only`: `get_client.call_args.args[0].ews_url` is the caller's and `service_account_password` is the caller's.
    - `test_ms_exchange_ntlm_unchanged_ews_url_works_as_today`: masked password resolves to the stored one.
  - `test_aws_gcp_azure_have_no_endpoint_and_merge_as_today`.
- [ ] **Step 2: Run** `pytest tests/codemie/service/settings/test_settings_tester.py -k "endpoint or ntlm or aws_gcp" -v`. Expected: FAIL (types missing from the table).
- [ ] **Step 3: Complete `ENDPOINT_KEYS`.** GIT, SHAREPOINT `("url",)`; XRAY `("base_url",)`; EMAIL `("url", "oauth_authority")`; SQL `("host", "url", "port")`; MS_EXCHANGE `("ews_url",)`; AWS, GCP, AZURE `()`. The tool configs have no address key for those three, so their secrets are never reached by the guard.
- [ ] **Step 4: Run** the full test file. Expected: PASS.
- [ ] **Step 5: Commit.**

Test-first: yes — `test_endpoint_keys_cover_every_handler_type` and the NTLM refusal test fail until the table is complete.

### Task 3: Router-level refusal message

**Files:**
- Test: `tests/codemie/rest_api/routers/test_user_settings.py` (beside `test_test_setting_owner_allowed`, `:257`)
- Modify: `src/codemie/rest_api/routers/user_settings.py:342-352` only if the test shows the fixed message is not passed through.

**Interfaces:**
- Consumes: Task 1 refusal (`ExtendedHTTPException`). The router already has `except ExtendedHTTPException: raise` at `:344`, so no router edit is expected.

- [ ] **Step 1: Write failing test** `test_test_setting_changed_url_refused_with_fixed_message`: patch `LocalIdp.authenticate` as the neighbours do, and patch `Settings.get_by_id` to return `_stored(...)` built with `CredentialValues` instances (`url`, `token`). Do not patch `SettingsTester`, but patch the Jira tool class so a call is detectable. POST `{"credential_type": "Jira", "setting_id": "stored-1", "credential_values": [{"key": "url", "value": "https://attacker.example"}, {"key": "token", "value": "**********"}]}`. Assert `pytest.raises(ExtendedHTTPException)`, `code == 422`, `details` is the fixed text, `attacker.example` not in message, details or help, and the tool class was not instantiated.
- [ ] **Step 2: Run** `pytest tests/codemie/rest_api/routers/test_user_settings.py -k changed_url_refused -v`. Expected: FAIL before Task 1, PASS after it. If run after Task 1 and it passes at once, that is fine; it pins the end-to-end contract.
- [ ] **Step 3: Run** `pytest tests/codemie/rest_api/routers/test_user_settings.py tests/codemie/rest_api/routers/test_user_settings_crud.py tests/codemie/service/settings -v`. Expected: PASS.
- [ ] **Step 4: Commit.**

Test-first: yes — the test fails on the pre-Task-1 code, where the stored token reaches the Jira tool.

## Constraint check

- Backend only / no UI, models, storage, config, `update_settings`: tasks touch only `settings_tester.py` and tests.
- Inline unchanged: Task 1 `test_inline_request_unchanged`.
- No mutation: Task 1 `test_by_id_does_not_mutate_stored_row`.
- Fixed message, no URL echo: Tasks 1 and 3.
- No stored value merged on changed endpoint: Task 1 caller-only test; Task 2 NTLM.
