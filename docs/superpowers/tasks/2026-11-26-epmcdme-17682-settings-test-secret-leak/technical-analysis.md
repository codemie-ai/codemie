# Technical Research

**Task**: settings integration test tester secrets
**Generated**: 2026-11-26
**Research path**: codegraph

---

## 1. Original Context

Go ahead with the implementation, no need of UI changes. Make sure all acceptance criteria from https://jiraeu.epam.com/browse/EPMCDME-17682 covered.

Ticket EPMCDME-17682 "[G0.19] L25: an integration test by id sends a stored secret to a caller address" (body, verbatim):
Problem: The integration test endpoint (POST /v1/settings/test/), called with the id of a saved integration, checks whether the integration can connect. The request may also carry values such as credential_values, including a url. The service puts these caller values on the stored integration row before it decrypts the row, so the stored secret is then used against the address that the caller supplied. Any user who can read a project integration (any project member, or a platform admin) can use this to send the stored secret to a host of their own choice. The same applies to MS_EXCHANGE integrations with NTLM authentication: the caller can supply ews_url, and the platform then performs an NTLM handshake with the stored service account at that host.
Required change: A test by id never sends a stored secret to an address that the caller supplies.
Acceptance Criteria:
1. Given a saved integration, when a caller runs a test by id with a caller-supplied url or ews_url, then the platform does not connect to that address with the stored secret.
2. Given the same integration, when a caller runs a test with the stored values, then the test works as today.
3. The first case is also covered for an MS_EXCHANGE integration with NTLM.
4. A regression test covers these cases, and the test passes in CI.

Design agreed with the user (Option B): in SettingsTester.__init__ (src/codemie/service/settings/settings_tester.py), when a setting_id is given, compare the caller's endpoint fields (url, ews_url, and the endpoint-bearing keys of every credential type handled in SettingsTester.handlers) against the STORED row. Unchanged or absent endpoint -> merge stored secrets as today. Changed endpoint + caller supplies a fresh (non-masked) secret -> test runs using only caller-supplied values, stored secrets never used. Changed endpoint + secret masked/missing -> refuse BEFORE any network call with a fixed message (no provider text). Backend only; no UI changes; Save path (update_settings) unchanged. Router is src/codemie/rest_api/routers/user_settings.py::test_setting (already checks READ ability and credential type match). Need: list of endpoint keys and secret keys per credential type (LIST_OF_SENSITIVE_FIELDS in src/codemie/service/settings/base_settings.py), how masked values are filtered (_filter_masked_values / MASKED_VALUE), existing tests in tests/codemie/service/settings/test_settings_tester.py and tests/codemie/rest_api/routers for the test endpoint (mock-based style).

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: test an integration's connectivity, optionally by stored id.
- `src/codemie/rest_api/routers/user_settings.py:304-362` `test_setting` (POST `/v1/settings/test/`). With `setting_id`: loads `Settings.get_by_id` (404 if absent), builds `ProjectSetting`/`UserSetting`, requires `Ability(user).can(Action.READ, ...)` else `raise_forbidden("test")`, and 422 when `request.credential_type != setting.credential_type`. Then `SettingsTester(request).test()`. Any exception becomes 422 with `details=f"...{str(e)}"`; `success=False` becomes 400 with `details=message`. Inline requests (no id) get no ownership check. The only caller of `SettingsTester(...)` in `src`.
- `src/codemie/service/settings/settings_tester.py:64-79` `SettingsTester.__init__(request)`: with `setting_id` it calls `Settings.get_by_id(request.setting_id)` a second time and takes `setting.credential_values` (the stored row's own `CredentialValues` objects, not a copy). It then runs `_overwrite_credential_values(stored, _filter_masked_values(request.credential_values))`, then `self._decrypt_fields(...)`, then `_normalize_credential_values` into a flat dict `{key: value}`. The overwrite mutates stored objects in place (`existing.value = value.value`) and appends caller keys absent from the row. Decrypt runs after the overwrite, over every key in `LIST_OF_SENSITIVE_FIELDS`, so a caller-supplied plaintext secret is also passed through `decrypt` (identity on Plain, base64-decode on Base64; KMS/GCP/Vault return the input on failure). Without an id, `credential_values` starts as `[]`, so the inline path never touches a stored secret.
- `settings_tester.py:81-109` `test()` and `handlers` map of 17 types: JIRA, CONFLUENCE, KUBERNETES, AWS, GCP, AZURE, EMAIL, ZEPHYR_SCALE, XRAY, SERVICENOW, GIT, SONAR, REPORT_PORTAL, SHAREPOINT, XWIKI, SQL, MS_EXCHANGE. Each `_test_*` builds a tool config via `Config(**self.credential_values)` and calls `healthcheck()`; the connection is made there.
- `settings_tester.py:111-126` `_test_ms_exchange`: `ExchangeToolConfig(**values)` then `get_client(config).check_inbox()`. Fixed sentences only (invalid config text; `ExchangeError.MESSAGE`; `InternalError.MESSAGE`; success "Connection and Inbox access verified."). `.ai-run/guides/agents/custom-tool-creation.md:73` states this convention.
- `settings_tester.py:173-189` `_test_git`: reads `url` and `token`/`name` from the flat dict; `CodeRepoType.from_link_probing(url)` makes a network call before the healthcheck (a second place a caller `url` is contacted).
- `settings_tester.py:205-208` `_filter_masked_values`: drops items whose `value == self.MASKED_VALUE` (exact string `"*" * 10`, `base_settings.py:46`), for every key, not only sensitive keys.
- `base_settings.py:88-97` `hide_sensitive_fields`: masks values whose key is in `LIST_OF_SENSITIVE_FIELDS` (or all when `force_all`), except `PASSTHROUGH_PHRASES` (`!!!changeme!!!`). This is how the API returns secrets to the UI, so the UI sends back `MASKED_VALUE` for unchanged secrets. `_filter_empty_sensitive_fields` (`base_settings.py:80`) drops blank sensitive values on the Save path.
- `settings.py:132-158` `SettingsService.LIST_OF_SENSITIVE_FIELDS` (shared by `SettingsIndexService`, `settings_index_service.py:38`): `token`, `kubernetes_token`, `aws_secret_access_key`, `aws_access_key_id`, `aws_session_token`, `gcp_api_key`, `client_secret`, `azure_client_secret`, `elastic_api_key_id`, `elastic_api_key`, `api_key`, `plugin_key`, `smtp_password`, `oauth_client_secret`, `openapi_api_key`, `password`, `secure_header_value`, `env_vars`, `auth_value`, `private_key`, `access_token`, `refresh_token`, `ssh_key`, `ssh_passphrase`, `service_account_password`.
- Save path (not changed by the task): `settings.py:624-640` `_handle_new_creds` also keeps stored values when the incoming value equals `MASKED_VALUE`.

Endpoint and secret keys per tool config in `SettingsTester.handlers`, from the config models the handlers instantiate (`src/codemie_tools/**/models.py`). "In list" means the key is in `LIST_OF_SENSITIVE_FIELDS`.
- JIRA, CONFLUENCE, KUBERNETES, ZEPHYR_SCALE, XWIKI, SONAR, GIT: endpoint `url`; secret `token` (in list). Git also has `private_key` (in list). XWiki secret keys were not read (`xwiki/models.py:31` shows `url`).
- SERVICENOW: endpoint `url`; secret `api_key` (in list). REPORT_PORTAL: endpoint `url`; secret `api_key` (in list).
- XRAY: endpoint `base_url`; secret `client_secret` (in list).
- SHAREPOINT: endpoint `url`; secrets `client_secret`, `access_token` (both in list; `refresh_token` also in list, filtered by the config as stale, see `tests/.../test_settings_tester.py:442`).
- EMAIL: endpoints `url` (SMTP `host:port`, `email/models.py:50`) and `oauth_authority` (OAuth authority base URL, `email/models.py:94`); secrets `smtp_password`, `oauth_client_secret` (both in list).
- SQL: endpoint `host`, with `url` accepted as an alias (`sql/models.py:54`, `AliasChoices("host","url")`; `validate_config` copies `url` to `host` only when `host` is absent), plus `port`; secrets `password`, `token` (both in list).
- MS_EXCHANGE: endpoint `ews_url` (NTLM path only, `ms_exchange/models.py:54`); secrets `service_account_password` (in list) and `oauth_client_secret` (in list, OAuth path). The OAuth path has no endpoint key in the config. `_PATH_FIELDS` ties `ews_url`, `service_account_username`, `service_account_password` to `auth_type=ntlm`.
- AWS: no endpoint key (`region` only); secrets are named `access_key_id`, `secret_access_key`, `session_token` in the model (`aws/models.py:31-49`); the list holds `aws_`-prefixed names, so these model names are not in the list. GCP: secret `service_account_key` (`gcp/models.py:27`), not in the list; no endpoint key (the `url` at `gcp/models.py:73` is a tool-call argument). AZURE: secret `client_secret` (in list); no endpoint key (the `url` at `azure/models.py:81` is a tool-call argument).

Other touched code
- `src/codemie/rest_api/models/settings.py:41` `CredentialValues(key: str, value: Any = None)`; `:258` `TestSettingRequest(credential_type, credential_values=[], setting_id=None)`.
- `src/codemie/service/settings/settings_handler.py:122` `BySettingIDSettingsHandler`: separate by-id read path for runtime use, not used by the tester.

### Decisions Already in the Code
- Caller values override stored values per key before decryption: `settings_tester.py:74-77`. Alternative: keep stored and caller values apart. Reason: none found. The UI relies on it: it sends edited fields plus `MASKED_VALUE` for untouched secrets.
- Masked placeholder is a fixed constant compared by exact equality: `base_settings.py:46`, `settings_tester.py:207`. Same convention on Save (`settings.py:624-640`) and in `provider_datasource_base_service.py:79-81`.
- Convention for tester output: fixed sentences, no provider text, for Exchange (`settings_tester.py:112`, guide `custom-tool-creation.md:73`). Other handlers return the tool's `healthcheck()` text.
- Convention for tests: mock-based, patching `codemie.rest_api.models.settings.Settings.get_by_id` or `codemie.service.settings.settings_tester.Settings`, and tool classes (`SharePointTool`, `SQLTool`) or `get_client` (Exchange); healthchecks are never real.
- The stored row's `credential_values` list is mutated by the tester (in-place overwrite and decrypt). The data the task needs (stored value vs caller value per key) is therefore lost after `_overwrite_credential_values`; a comparison needs stored values read before that call.

### Task Statements Checked Against the Code
- "The service puts these caller values on the stored integration row before it decrypts the row": holds (`settings_tester.py:74-77`).
- "Any user who can read a project integration ... can use this": holds (`user_settings.py:329-332`, READ ability on the project setting; inline requests need no check).
- "the caller can supply ews_url" for NTLM: holds (`ews_url` is not filtered; `_overwrite_credential_values` accepts any key; `ms_exchange/models.py:54`).
- "Router ... already checks READ ability and credential type match": holds (`user_settings.py:331`, `:334`).
- "endpoint-bearing keys of every credential type handled in SettingsTester.handlers": the keys are listed in Existing Implementations. Not every handled type has one (AWS, GCP, AZURE have none in the tool config). The keys are not defined in `LIST_OF_SENSITIVE_FIELDS`, which holds only secrets; no endpoint-key list exists in the code (searched `base_settings.py`, `settings.py`, `settings_tester.py`).
- "Save path (update_settings) unchanged": holds; the Save path does not go through `SettingsTester`. Not verified in this pass: the update_settings function itself.
- "Changed endpoint + caller supplies a fresh (non-masked) secret -> test runs using only caller-supplied values": consistent with the inline path (no `setting_id`: `credential_values = []`, `settings_tester.py:71-72`), which already runs from caller values alone.
- "masked/missing" secret: masked is `value == "**********"` (`settings_tester.py:207`); "missing" is a key absent from the request; a blank value is neither masked nor absent and is not filtered in the tester (`_filter_empty_sensitive_fields` applies only on Save).

### Consumers of Changed Contracts
Changed: `SettingsTester.__init__` behaviour when `setting_id` is set, and its error signalling.
- `user_settings.py:343`: the only production caller. Maps any exception to HTTP 422 with `str(e)` in `details`, and `(False, message)` to HTTP 400 `Integration test failed` with `details=message`. A refusal raised in `__init__` would surface as 422 with its text; a refusal returned from `test()` would surface as 400.
- `tests/codemie/service/settings/test_settings_tester.py:40-79` (`test_init_with_setting_id`, `test_init_with_setting_id_and_creds`) and `:746-759` (`test_ms_exchange_masked_saved_secret_resolves`) build `SettingsTester` with a `setting_id`; none carries a changed endpoint, so each keeps the stored-merge path.
- `tests/codemie/service/settings/test_xwiki_settings.py:23`: `SettingsTester.__new__(SettingsTester)`, bypasses `__init__`.
- Router tests in `tests/codemie/rest_api/routers/test_user_settings.py:184-347` patch `SettingsTester.test` and `Settings.get_by_id`; `tests/codemie/rest_api/routers/test_user_settings_crud.py:736-811` patch the `SettingsTester` class. These do not execute `__init__` of the real class with a stored row.
- `tests/codemie/rest_api/router_guards/baselines/openapi.json` mentions the endpoint; the response model is `BaseResponse`.

### Architecture and Layers Affected
- REST router: `user_settings.py::test_setting`. Service: `SettingsTester(SettingsService(BaseSettingsService))`. Model: `Settings`, `CredentialValues`, `TestSettingRequest`. Tool layer (`codemie_tools`): per-type `*Config` and `healthcheck()`, where the network call occurs. Encryption: `BaseSettingsService.encryption_service` through `EncryptionFactory`.

### Integration Points
- Outbound connections happen only inside `healthcheck()` / `check_inbox()` / `from_link_probing` (Git). `__init__` itself makes no network call.
- Storage: `Settings.get_by_id` (Postgres via SQLModel).

### Patterns and Conventions
- Constants on `SettingsService` (`URL`, `TOKEN`, `PASSWORD`, `XRAY_BASE_URL`, `DATABASE_HOST`) name keys; `ews_url` and `oauth_authority` have no constant.
- Errors to clients go through `ExtendedHTTPException(code, message, details, help)`.
- Per `AGENTS.md`: no code comments, no feature docs in the repo; SDLC runs write tests.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/agents/custom-tool-creation.md:73` (tester returns fixed sentences). `.ai-run/guides/development/security-patterns.md`, `.ai-run/guides/testing/testing-patterns.md` and `testing-api-patterns.md` / `testing-service-patterns.md` exist and were not read in full.
- No guide describes the test-by-id endpoint, its masking behaviour, or endpoint-vs-secret pairing.

### Architectural Decisions
- None found for the merge order in `SettingsTester.__init__`.

### Derived Conventions
- Mask placeholder compared by equality across Save, tester and provider datasources.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/settings/test_settings_tester.py` (module-level functions, no classes): init with creds / id / id+masked (`:27-79`); handler dispatch (`:82-118`); per-type success/fail for Jira, Confluence, Email, Zephyr, Git, Sonar, SharePoint, SQL (four dialects); MS Exchange block (`:642-759`) with helpers `_exchange_request` (default `oauth_azure`; NTLM not exercised) and `_sharepoint_request`; Exchange masked secret resolves from the stored row (`:746`).
- `tests/codemie/rest_api/routers/test_user_settings.py:183-347`: endpoint tests via `ASGITransport` and `AsyncClient`, patching `LocalIdp.authenticate`, `Settings.get_by_id`, `SettingsTester.test`; cover 403 foreign user / non-member, 200 owner / project member, 422 type mismatch, 404 missing. `test_user_settings_crud.py:736-811`: success, 400, 422 with the class patched.
- No test covers a caller-supplied `url` or `ews_url` against a stored row.

### Testing Framework and Patterns
- pytest, `unittest.mock` (`patch`, `MagicMock`), `pytest.mark.anyio` for async endpoint tests, `caplog` for log-leak assertions. Stored rows are `MagicMock(credential_values=[CredentialValues(...)])` in service tests or `Settings(...)` with dict values in router tests. Tests that need identity decrypt patch `SettingsTester._decrypt_fields`.

### Coverage Gaps
- NTLM `auth_type` path for Exchange; any assertion that a tool config or client is (or is not) built with a stored secret and a caller endpoint; the 400/422 mapping of a refusal.

---

## 5. Configuration and Environment

### Environment Variables
- Encryption backend chosen by `EncryptionFactory` (`src/codemie/service/encryption/encryption_factory.py`); not specific to this change. No env var governs the tester.

### Configuration Files
- None found for the tester or masking.

### Feature Flags and Deployment Concerns
- None found. No migration or schema is involved in the existing code path.

---

## 6. Risk Indicators

- Task statement keeps the caller-overrides-stored merge (`settings_tester.py:74-77`) in place for unchanged or absent endpoints; consumers: UI test button, existing tests at `test_settings_tester.py:40-79`, `:746` (see Task Statements).
- No endpoint-key list exists in code; the per-type keys above are read from `codemie_tools` config models, and the keys stored in a row may differ from model names. Evidence: AWS/GCP secret names in the models (`secret_access_key`, `service_account_key`) are absent from `LIST_OF_SENSITIVE_FIELDS`, which uses `aws_secret_access_key`, `gcp_api_key`. A secret key outside the list is neither decrypted nor masked today.
- SQL address is `host` or alias `url` plus `port`; both names can appear in one flat dict, where `AliasChoices` takes `host` first (`sql/models.py:54`). Email carries two address keys (`url`, `oauth_authority`).
- `_test_git` probes `url` over the network (`from_link_probing`) before the healthcheck, in addition to the healthcheck itself.
- Stored row objects are mutated in place by overwrite and decrypt; the tester reads `Settings.get_by_id` a second time after the router read (router `:320`, tester `:69`).
- Speculative: the "changed" comparison must decide how a caller-added endpoint key absent from the stored row, a blank endpoint, and formatting differences (trailing slash, case) are treated; the code has no normalisation for URLs on the Save or test paths.
- Speculative: a refusal raised from `__init__` surfaces through `user_settings.py:346-352` as 422 with `str(e)`; one returned from `test()` surfaces as 400 with the message. The fixed-message requirement applies to whichever route is chosen.
- Speculative: caller-supplied plaintext secrets still pass `_decrypt_fields` (`settings_tester.py:77`); on the Base64 backend that decode may raise on plaintext, unchanged from the inline path today.
- Test coverage for the NTLM path does not exist (`_exchange_request` defaults to `oauth_azure`); AC 3 needs a new NTLM fixture.

---

## 7. Summary for Complexity Assessment

The leak is confined to `SettingsTester.__init__` (`settings_tester.py:64-79`), which overlays caller `credential_values` onto the stored row's own objects and then decrypts, so stored secrets and a caller endpoint end up in one flat dict handed to each `_test_*` handler. One production caller exists (`user_settings.py::test_setting`), which already enforces READ and credential-type match. Layers touched: one service class plus its unit tests and router-level tests; no model, storage, config or UI surface appears in the existing code path.

The unfamiliar part is the per-type endpoint/secret pairing, which is not recorded anywhere in code: endpoint keys must be read from 17 handler configs in `codemie_tools` (`url`, `base_url`, `ews_url`, SQL `host`/`url`/`port`, Email `url`/`oauth_authority`; AWS/GCP/Azure have none). Secret keys come from `LIST_OF_SENSITIVE_FIELDS`, with some model names not in the list. Masking is an exact-string constant filter already used across Save and the tester.

Test posture: `test_settings_tester.py` is dense and mock-based, with an Exchange block that covers only the `oauth_azure` path; router tests patch the tester. No test covers a caller-supplied endpoint with a stored id. Main risks: completeness of the endpoint-key set, the "changed" comparison rules, and which HTTP code a refusal produces.

---

## 8. External References

- https://jiraeu.epam.com/browse/EPMCDME-17682: not opened in this pass (Jira is fetched only through the codemie-jira-assistant agent). The ticket body and acceptance criteria are carried verbatim in `task_context` (Section 1); that text is what this analysis used. No file path was named by the task.
