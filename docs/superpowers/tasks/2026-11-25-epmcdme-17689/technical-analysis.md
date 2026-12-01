# Technical Research

**Task**: webhook secret encryption masking github gitlab
**Generated**: 2026-11-25
**Research path**: codegraph

---

## 1. Original Context

Implement EPMCDME-17689 following .ai-run/runs/EPMCDME-17689/handoff.md
(The handoff file at /Users/bohdan_maliar/Projects/codemie-dev/codemie/.ai-run/runs/EPMCDME-17689/handoff.md holds the ticket text, acceptance criteria and the prior analysis session's verified findings — read it in full as the requirements. Jira ticket title: "[G0.24] L42: the GitHub and GitLab webhook secrets are in plaintext"; parent story EPMCDME-17676; Risk: High.)

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: secret credential values are encrypted at rest and decrypted for server-side use.**
- `BaseSettingsService._encrypt_fields` / `_decrypt_fields` — `src/codemie/service/settings/base_settings.py:61-77`. Rule: acts on a key when `force_all` or `key in cls.LIST_OF_SENSITIVE_FIELDS`; mutates each `CredentialValues` in place; no per-key error handling.
- `SettingsService.LIST_OF_SENSITIVE_FIELDS` — `src/codemie/service/settings/settings.py:132-158` (25 keys incl. `secure_header_value`, the webhook's legacy-header sibling). `SettingsIndexService.LIST_OF_SENSITIVE_FIELDS` aliases it (`settings_index_service.py:38`). `SchedulerSettingsService` (`scheduler_settings_service.py:41`) defines none and calls none of the helpers.
- Encrypt call sites: `create_setting` `settings.py:407,417`; `update_settings` → `_handle_new_creds` `settings.py:511,524,628-642`; `upsert_ide_settings` `:1369`; `update_sharepoint_oauth_tokens` `:1887,1890`.
- Decrypt call sites: `SettingsService.retrieve_setting` `settings.py:1954-1970` → `_decrypt_credentials` `:1973-1982` (also `:1166,1241,1286`, `sharepoint_pkce_service.py:436`); `BaseSettingsService.retrieve_setting` `base_settings.py:51-59`; `enterprise/plugin/dependencies.py:89`; `index/index_encrypted_settings_service.py:97`; `settings/settings_tester.py:77`.
- Backend: `encryption_service` bound at class-definition time (`base_settings.py:48`) from `EncryptionFactory().get_current_encryption_service()`; `ENCRYPTION_TYPE` default `"plain"` (`configs/config.py:537`).

**Purpose B: secret values are masked on every read API.**
- `hide_sensitive_fields` — `base_settings.py:88-97`. Rule: masks to `"*"*10` when key is sensitive (or `force_all`), value truthy, and value not in `PASSTHROUGH_PHRASES` (`['!!!changeme!!!']`, `:38-40`).
- Callers: `get_all_settings` `settings.py:261`, `get_settings` `:283`, `get_setting_ability` `:299`, `SettingsIndexService.run` `settings_index_service.py:101-104`.
- `GET /v1/settings/user/available` → `index_settings` `rest_api/routers/user_settings.py:131-158`: `get_all_settings`/`get_settings` for PROJECT rows plus `get_settings(user_id=...)` for USER rows; all masked through the list.

**Purpose C: webhook verifies GitHub/GitLab calls against the stored secret.**
- `WebhookService.invoke_webhook_logic` `triggers/bindings/webhook.py:97-228` loads the row via `SettingsService.retrieve_setting(query)` (`:102-103`, handler chain `settings_handler.py:235-248`) then `verify_security_header` `:264-307`.
- Key constants `webhook.py:65-75`: `secure_header_name`, `secure_header_value`, `github_webhook_secret`, `gitlab_webhook_token`, `gitlab_event_filter`. Only readers of the two secret keys in `src/`: `webhook.py:286,294` (grep across `*.py`).
- GitHub: `GitHubWebhookSecurity.verify_signature` HMAC-SHA256/SHA-1 (`github_webhook_security.py:66-127,190`). GitLab: `GitLabWebhookSecurity.verify_token` `hmac.compare_digest` (`gitlab_webhook_security.py:52-60`), `verify_and_filter` `:163`.
- Sibling precedent: `secure_header_value` is already sensitive and consumed decrypted by `_verify_legacy_header` (`webhook.py:300-304`) through the same `retrieve_setting`.


### Decisions Already in the Code
- Whole-setting tolerance on decrypt already exists in the webhook path: `_decrypt_credentials` `settings.py:1975-1982` wraps `_decrypt_fields` in `except Exception` and logs `Failed to decrypt credentials: {e}`. Because `_decrypt_fields` mutates in place, on a raise the keys before the failing one stay decrypted, the failing key and all later keys stay raw. Alternative: per-key handling — none in code. Reason: none found.
- Other `_decrypt_fields` callers (`base_settings.py:55`, `plugin/dependencies.py:89`, `index_encrypted_settings_service.py:97`, `settings_tester.py:77`) have no such wrapper; a raise propagates.
- Backend decrypt-on-failure behaviour (read in code): plain identity (`base_encryption_service.py:30-35`); base64 `b64decode` with no guard (`:42-43`); GCP logs and returns input (`gcp_encryption_service.py:40-47`); AWS returns input (`aws_encryption_service.py:38-45`); Vault returns input, raises `TypeError` on non-str (`vault_encryption_service.py:117-153`); Azure re-raises, `TypeError` on non-str (`azure_encryption_service.py:139-166`). Azure/Vault `encrypt` raise on empty input.
- Convention: masked value round-trip — `_handle_new_creds` skips any incoming `MASKED_VALUE` (`settings.py:631,640`), so the stored value is kept.
- Convention: blank sensitive values are dropped before save (`_filter_empty_sensitive_fields`, `base_settings.py:80-86`; used `settings.py:407,511`).

### Task Statements Checked Against the Code
- "Two keys never added to `LIST_OF_SENSITIVE_FIELDS`" — holds (`settings.py:132-158`).
- "Webhook decrypts via `retrieve_setting` (`webhook.py:104`)" — holds; call is at `webhook.py:103`, and it is the `SettingsService` override with the try/except wrapper above.
- "List change gives masking on `get_all_settings`, `get_settings`, `get_setting_ability`, `SettingsIndexService.run`" — holds (cites in Purpose B).
- "Masked value on edit keeps the stored secret" — holds (`settings.py:631,640`).
- "Blank value removes the key, same effect as before" — holds: today a blank non-sensitive value is stored and `if github_secret`/`if gitlab_token` (`webhook.py:290,296`) is falsy; after, `_filter_empty_sensitive_fields` drops it.
- "Tolerant decrypt for the two keys only" — keeps an existing mechanism in place: `_decrypt_credentials` already tolerates a raise for the whole setting (consumers: every `SettingsService.retrieve_setting` caller incl. the webhook); a per-key path would change which later keys stay raw, and only in callers that bypass the wrapper does a raise currently propagate.
- Backend table in handoff — holds for all six backends (cites above).
- "codemie-ui marks both fields `sensitive: true`", production `ENCRYPTION_TYPE=gcp` and Argo blue/green — unverified (outside this repo; would be settled by `codemie-ui/src/utils/settingsUIConfig.ts:1036,1052` and `origin/production-helm-charts:deploy-templates/values.yaml`).
- "Signature bypass out of scope" — keeps `_handle_no_security` (`webhook.py:495-516`) in place; reached when provider headers are absent (`webhook.py:290,296`).

### Consumers of Changed Contracts
`LIST_OF_SENSITIVE_FIELDS` (searched the name across `src/`):
- `base_settings.py:65,74,85,92` — all four helpers; still get a list of str.
- `settings_index_service.py:38` — alias; inherits the two keys.
- All encrypt/decrypt/mask call sites listed in Purposes A/B apply to every credential type, not only WEBHOOK; no other type in `src/` uses the keys `github_webhook_secret`/`gitlab_webhook_token` (grep).
- `webhook.py:286,294` — receive the decrypted value through `retrieve_setting`; under GCP/AWS/Vault a failed decrypt returns ciphertext → 401.
- `invoke_webhook_logic` returns `BaseResponse(message=..., data=setting)` (`webhook.py:153,228`); `BaseResponse` declares only `message` (`core/models.py:883-884`, pydantic default `extra=ignore`), so the decrypted setting is not serialised. Checked, no change.
- `SettingsTransferService` move mode carries rows as stored; copy mode blocks WEBHOOK rows (`settings_transfer_service.py:165-178,454`).
- Tests patching `SettingsService.retrieve_setting` wholesale (`test_webhook.py`, `test_webhook_github_integration.py`) or using `_FakeSetting` (`test_webhook_gitlab_integration.py`) do not exercise decryption.

### Architecture and Layers Affected
- Service: `service/settings/settings.py`, `base_settings.py`, `settings_index_service.py`.
- Trigger binding: `triggers/bindings/webhook.py` (consumer only).
- API (read paths, unchanged code): `rest_api/routers/user_settings.py`, `project_settings.py`.

### Integration Points
- KMS backends via `service/encryption/*` (network for GCP/AWS/Azure/Vault).

### Patterns and Conventions
- Classmethod services; sensitive-key list drives all crypto/masking.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/agents/custom-tool-creation.md:55` — new secret keys go into `LIST_OF_SENSITIVE_FIELDS` "so they get masked/encrypted".
- `.ai-run/guides/development/security-patterns.md:16` — never log sensitive values.

### Architectural Decisions
None recorded for webhook secret storage. `gitlab_webhook_security.py:54` docstring calls the GitLab compare "plaintext".

### Derived Conventions
Test-side reversible encryption via `monkeypatch.setattr(SettingsService, "encryption_service", Base64EncryptionService())` (`tests/codemie/service/settings/test_exchange_settings.py:50-54`).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/settings/test_exchange_settings.py` — encrypt-on-save, mask, decrypt-on-get for a newly sensitive key (closest precedent).
- `tests/codemie/service/settings/test_settings_service.py:585-619` — `hide_sensitive_fields` empty value, `_filter_empty_sensitive_fields`.
- `tests/codemie/triggers/bindings/test_webhook_github_integration.py`, `test_webhook.py`, `test_webhook_gitlab_integration.py`, `test_github_webhook_security.py`, `test_gitlab_webhook_security.py`, `test_webhook_project_guard.py`, `test_deactivated_trigger_owner.py`.
- `tests/codemie/service/encryption/test_{azure,gcp,vault}_encryption_service.py`, `test_encryption_factory.py`.

### Testing Framework and Patterns
pytest, `unittest.mock`, monkeypatch; mock-based, no real Postgres in these areas. Default test encryption is plain (no-op).

### Coverage Gaps
- No test of `_decrypt_credentials` partial-failure behaviour.
- No webhook test runs real `retrieve_setting` + decrypt.

---

## 5. Configuration and Environment

### Environment Variables
`ENCRYPTION_TYPE` (`config.py:537`, default `plain`); backend-specific GCP/AWS/Azure/Vault vars read by each service (e.g. `GOOGLE_KMS_*`, `gcp_encryption_service.py:26-29`); `WEBHOOK_RATE_LIMIT_*` (`webhook_rate_limiter.py:75-77`).

### Configuration Files
None relevant.

### Feature Flags and Deployment Concerns
No flag governs webhook secret handling. Deployment caveats (blue/green) are in the handoff and outside this repo.

---

## 6. Risk Indicators

- Existing `_decrypt_credentials` (`settings.py:1973-1982`) already swallows decrypt errors for the whole setting with in-place partial mutation; a task statement adds per-key tolerance alongside it — see Task Statements.
- Callers of `_decrypt_fields` without the wrapper (`base_settings.py:55`, `plugin/dependencies.py:89`, `index_encrypted_settings_service.py:97`, `settings_tester.py:77`) see a raise for any newly sensitive key on Azure/base64 with plaintext leftovers.
- Base64 backend decrypt of a plaintext value may return garbage rather than raise (`base_encryption_service.py:42-43`) → silent 401.
- GCP/AWS/Vault decrypt failure returns ciphertext silently (logged) → webhook 401, no distinct metric.
- Webhook tests stub `retrieve_setting`, so they will not catch a decrypt regression.
- Signature bypass via `_handle_no_security` (`webhook.py:495-516`) remains, by statement.
- Speculative: the masking regression for `GET /v1/settings/user/available` (AC2/AC4) may sit at the service level, as current tests do, rather than the router.

---

## 7. Summary for Complexity Assessment

The change sits in the settings service layer, where one list (`SettingsService.LIST_OF_SENSITIVE_FIELDS`, `settings.py:132`) controls encryption on save, decryption on load and masking on every read API. The webhook trigger binding only consumes decrypted values through `SettingsService.retrieve_setting`. The sibling `secure_header_value` already takes this path end to end. The code-change surface is small: the list, possibly `base_settings.py` for the decrypt-tolerance decision, and tests. All read endpoints, including `GET /v1/settings/user/available`, mask through the shared helper without further edits.

The handoff's "tolerant decrypt" overlaps an existing whole-setting `try/except` in `_decrypt_credentials`, which already leaves partially decrypted values after a raise. The spec has to settle how the two interact. Backend behaviour on a decrypt failure differs: Azure raises, base64 can return garbage, GCP/AWS/Vault return the input.

Tests are mock-based and nearby precedents fit well (`test_exchange_settings.py` for encrypt/mask/decrypt). Gaps: no test covers the real decrypt path in the webhook or the partial-failure behaviour of `_decrypt_credentials`. The main risks are rollout ordering (in the handoff, outside the repo) and silent 401s from backend fallbacks.

---

## 8. External References

- `/Users/bohdan_maliar/Projects/codemie-dev/codemie/.ai-run/runs/EPMCDME-17689/handoff.md` — resolved. Key facts:
  - AC1: "Given a WEBHOOK integration is created, or an existing one is saved with a newly entered secret, then the stored values of `github_webhook_secret` and `gitlab_webhook_token` are encrypted."
  - AC2: "Given a WEBHOOK integration in a project, when any project member calls `GET /v1/settings/user/available`, then the two fields come back masked." This holds for secrets stored unencrypted as well as encrypted ones.
  - AC3: "Given an integration whose secret was stored unencrypted before this change and has not been saved again, when GitHub or GitLab sends a correctly signed call, then the webhook accepts it, as it did before the change."
  - AC4: "Given an integration whose secret was saved after this change, when GitHub or GitLab sends a correctly signed call, then the webhook accepts it."
  - AC5: "Given a user saves an existing integration without changing the masked secret field, then the stored secret is left as it was."
  - AC6: "A regression test covers the masking, and the test passes in CI."
  - Scope: add both keys to the list; a tolerant decrypt for these two keys only (keep the raw value, log a warning without the value, no change for other keys). Values stored unencrypted before the change are left as stored until the secret is entered again and saved.
  - Out of scope: the signature bypass and any UI change. Branch `EPMCDME-17689`. The MR must ask for `/sanity`. No code comments, test-first, mock-based tests.
  - The handoff's line refs differ slightly from current code: the webhook `retrieve_setting` call is at `webhook.py:103`; `encryption_service` is at `base_settings.py:48`.

## Facts Added by Review

Researched for the names the spec relies on, after the analysis above was written. Read like the facts layer; where a line here contradicts one above, this one was read later.

- `BaseSettingsService._decrypt_fields` — `src/codemie/service/settings/base_settings.py:70-77`. Classmethod. For each `CredentialValues`, when `force_all` or `cred.key in cls.LIST_OF_SENSITIVE_FIELDS`, calls `cls.encryption_service.decrypt(cred.value)` and writes the result back in place. Returns the same list. It has no try/except and no logging, and `base_settings.py` imports no logger (imports at `:15-20`). `encryption_service` is a class attribute built at import time (`:48`). Direct callers:
- `BaseSettingsService.retrieve_setting` `base_settings.py:51-59` (`force_all` for ENVIRONMENT_VARS). `SettingsService` overrides it, and no call to `SettingsIndexService.retrieve_setting` or `SchedulerSettingsService.retrieve_setting` was found.
- `SettingsService._decrypt_credentials` `settings.py:1977` (see below).
- `validate_plugin_key` `src/codemie/enterprise/plugin/dependencies.py:89`. It loads only PLUGIN rows matched by `setting_hash` (`:80-85`). The function is wrapped in `except Exception` at `:98-100`, which logs `Error validating plugin key: {e}` and returns False, so a raise does not escape this caller.
- `IndexEncryptedSettingsService._encrypt_credential_values` `src/codemie/service/index/index_encrypted_settings_service.py:97`, via `SettingsIndexService`. It loads the index's datasource integration (any credential type), then re-encrypts every field with the app's public key (`:99-100`). The call at `:57` sits in a try that re-raises as `IndexEncryptedSettingsError` (`:58-61`).
- `SettingsTester.__init__` `src/codemie/service/settings/settings_tester.py:77` (`SettingsTester(SettingsService)`). Its only caller is `user_settings.py:343`, inside a try that turns any exception into a 422 "Cannot test specified setting" (`:346-349`). WEBHOOK does not appear in `settings_tester.py`.
- `SettingsService._decrypt_credentials` — `src/codemie/service/settings/settings.py:1972-1982`. Runs only when `settings` and `settings.credential_values` are truthy. It calls `_decrypt_fields(..., force_all=credential_type == ENVIRONMENT_VARS)` and assigns the result. On any exception it logs `logger.error(f"Failed to decrypt credentials: {str(e)}")` and carries on: the message includes the exception text. Because decryption works in place, keys before the failing one end up decrypted and the rest stay raw. Callers:
- `retrieve_setting` `:1969`, which has 19 callers; one of them is the webhook, `triggers/bindings/webhook.py:103`.
- `sharepoint_pkce_service.py:436`, which has an outer `except Exception` at `:438`.
- `SettingsService.LIST_OF_SENSITIVE_FIELDS` `settings.py:132`.
- `SettingsIndexService.LIST_OF_SENSITIVE_FIELDS = SettingsService.LIST_OF_SENSITIVE_FIELDS` `settings_index_service.py:38`. This binds the same list object, so a change to the `SettingsService` list shows up here too.
- `SchedulerSettingsService` (`scheduler_settings_service.py:41`) defines no list and does not call encrypt or decrypt.
- `docker-compose.yml:56` sets `GOOGLE_APPLICATION_CREDENTIALS=/app/credentials.json` for the `codemie` service. That service's volumes (`:38-47`) do not mount a credentials file, so locally it resolves to the copied sample.
- Production `deploy-templates/values.yaml:93-94` points `GOOGLE_APPLICATION_CREDENTIALS` at `/secrets/gcp-service-account.json`, with `ENCRYPTION_TYPE=gcp` at `:49-50`.
- `GCPKMSEncryptionService.__init__` (`gcp_encryption_service.py:24-30`) builds `kms.KeyManagementServiceClient()` from default credentials. Its `encrypt` raises on error (`:32-38`). Its `decrypt` logs `Failed to decrypt data: {e}` and returns the input (`:40-47`).
- Its only consumer is `docker-compose.yml:181`, which mounts it as `/app/config.yaml` for the `litellm` service (`ghcr.io/berriai/litellm:1.99.4`, `:177-185`).
- Application logs, including the `logger.error` in `_decrypt_credentials`, go through the `codemie` logger, set up in `src/codemie/configs/logger.py:49-81,231-234`.
- Decrypt tolerance is per setting, not per key: `_decrypt_credentials` `settings.py:1976-1982`. No per-key handling was found anywhere. Reason: none found.
- Backends differ on a failed decrypt: GCP and AWS return the input, Azure raises (`azure_encryption_service.py:164-166`), and Base64 raises from `b64decode` (`base_encryption_service.py:42-43`).
- `plugin/dependencies.py:98` returns False.
- `index_encrypted_settings_service.py:58-61` re-raises as `IndexEncryptedSettingsError`.
- `user_settings.py:346` returns a 422.
- The base `retrieve_setting` (`base_settings.py:51`) has no try/except, and no caller of it was found.
- `_decrypt_fields`: the five callers listed above. No test exercises the real function. Tests only mock it: `test_index_encrypted_settings_service.py:185`, `test_settings_tester.py:754`, `test_tool_discovery_service.py:567,618`.
- `_decrypt_credentials`: the five callers listed above. It is mocked in `test_settings_service.py:701`.
