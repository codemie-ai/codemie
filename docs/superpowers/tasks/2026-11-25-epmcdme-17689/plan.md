# EPMCDME-17689 Webhook Secret Encryption Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Encrypt and mask `github_webhook_secret` and `gitlab_webhook_token` the way other sensitive settings keys are handled, and tolerate decrypt failures for those two keys only, so secrets already stored as plaintext keep working.

**Architecture:** Add both keys to the sensitive-key list that drives encrypt-on-save, decrypt-on-load and masking. Add per-key decrypt tolerance in `BaseSettingsService._decrypt_fields`, using a key set defined on the base class. Stored plaintext is left as it is and keeps working through the tolerant decrypt.

**Tech Stack:** Python, SQLModel, pytest + `unittest.mock`.

**Spec:** `docs/superpowers/tasks/2026-11-25-epmcdme-17689/spec.md` (analysis: `technical-analysis.md` in the same directory)

Commit per task using the repository's existing convention.

## Global Constraints

- Key names, exactly: `github_webhook_secret`, `gitlab_webhook_token`. Mask: `"*" * 10`.
- No explanatory code comments in source changes.
- Tests come first and are mock-based like their neighbours. No real Postgres. Reversible encryption is `monkeypatch.setattr(SettingsService, "encryption_service", Base64EncryptionService())` (`test_exchange_settings.py:50-54`).
- Log lines name the key and the exception type and never a value or ciphertext.
- Do not touch `_handle_no_security`, `_handle_new_creds`, `_decrypt_credentials`, codemie-ui, or ENVIRONMENT_VARS handling.

## Review Focus

- A failed decrypt of either key must keep the stored value and never set it to empty or `None`. An empty secret makes `verify_security_header` fall through to `_handle_no_security` (`webhook.py:290,296,307`). Pinned in Task 2.
- A non-string stored value (Vault and Azure raise `TypeError`) for either key must be tolerated. Pinned in Task 2.
- When a webhook secret fails to decrypt, `secure_header_value` stored after it in the same setting must still decrypt. Pinned in Task 2.
- A wrong HMAC or token must still be rejected once the secrets are encrypted. Pinned in Task 1.
- A secret stored as plaintext before this change must still pass a correctly signed call, on backends whose decrypt raises and on backends whose decrypt returns its input, and a wrong signature must still give 401. Pinned in Task 1.
- A masked re-save must leave a stored plaintext secret unchanged, and a newly entered value must replace it with ciphertext. Pinned in Task 1.

Plan notes from arch review: the AC3 real-loader test is in Task 1. The tolerant set on `BaseSettingsService` is in Task 2. Keep-on-failure is in Task 2. The optional webhook-id log is not adopted: the spec treats `webhook.py` as a consumer only and asks for no new logging there.

---

### Task 1: Make both webhook secret keys sensitive

**Files:**
- Modify: `src/codemie/service/settings/settings.py:132-158`
- Test: `tests/codemie/service/settings/test_settings_service.py`, `tests/codemie/triggers/bindings/test_webhook_secret_encryption.py` (new)

**Interfaces:** Produces `SettingsService.LIST_OF_SENSITIVE_FIELDS` containing both keys, which `SettingsIndexService` picks up through its alias.

Test-first: yes — `test_webhook_secret_keys_are_encrypted_on_save` fails because `_encrypt_fields` leaves both values in plaintext.

- [ ] **Step 1: Write failing tests.** In `test_settings_service.py`, use the Base64 fixture and parametrize over both keys:
  - `test_webhook_secret_keys_are_encrypted_on_save`: `SettingsService._encrypt_fields` changes the value. `_decrypt_fields` returns the original value.
  - `test_webhook_secret_keys_are_masked`: `SettingsService.hide_sensitive_fields` and `SettingsIndexService.hide_sensitive_fields` both return `MASKED_VALUE` for each key, and `webhook_id` stays readable (AC2, AC4).
  - `test_webhook_secret_masked_value_keeps_stored_secret`: `_handle_new_creds` called with a submitted `MASKED_VALUE` leaves the existing encrypted value unchanged. A new plaintext value is stored encrypted (AC5).
  - `test_blank_webhook_secret_is_dropped`: `_filter_empty_sensitive_fields` removes `""` and `"  "` for both keys (AC5).

  In the new webhook test file (AC3), build a WEBHOOK `Settings` whose creds went through `SettingsService._encrypt_fields`. Assert that the stored values differ from the plaintext. Patch only `codemie.service.settings.settings.build_settings_handlers` so it returns that row, then call the real `SettingsService.retrieve_setting`. Do not patch `retrieve_setting` or `_decrypt_fields`. Pass the result to the real `WebhookService.verify_security_header`:
  - `test_github_signed_call_accepted_after_encryption`: the call has a correct `X-Hub-Signature-256` HMAC and returns `True`. A wrong signature raises `HTTPException` 401.
  - `test_gitlab_token_accepted_after_encryption`: the call has a correct `X-Gitlab-Token` and returns `True`. A wrong token raises 401.

  Reuse the request-building style of `test_webhook_github_integration.py:55-65` and `test_webhook_gitlab_integration.py:24-45`.

  Stored-plaintext compatibility (AC5, AC7), in the same new file. The stored row holds the plaintext secret as it was before this change, and `SettingsService.encryption_service` is a `MagicMock` whose `decrypt` either returns its input (GCP, AWS and Vault behaviour) or raises `ValueError` (Azure and Base64 behaviour):
  - `test_legacy_plaintext_github_secret_still_accepted` and `test_legacy_plaintext_gitlab_token_still_accepted`: parametrized over both backend behaviours. The loaded setting holds the plaintext. A correct signature or token returns `True`. A wrong one raises 401.
  - `test_legacy_plaintext_secret_is_masked_on_read`: `hide_sensitive_fields` returns `MASKED_VALUE` for the stored plaintext.
  - `test_masked_resave_leaves_legacy_plaintext_unchanged`: `_handle_new_creds` with a submitted `MASKED_VALUE` leaves the plaintext as stored.
  - `test_entering_secret_again_encrypts_legacy_plaintext`: `_handle_new_creds` with a new value stores its encrypted form.
- [ ] **Step 2: Run the tests and see them fail.** Run `poetry run pytest tests/codemie/service/settings/test_settings_service.py tests/codemie/triggers/bindings/test_webhook_secret_encryption.py -v`. Expected: the encryption and masking assertions fail. The stored-plaintext compatibility tests pass even before the change, because they pin behaviour that must not regress.
- [ ] **Step 3: Implement.** Add `"github_webhook_secret"` and `"gitlab_webhook_token"` to `LIST_OF_SENSITIVE_FIELDS` in `settings.py`, right after `SECURE_HEADER_VALUE`.
- [ ] **Step 4: Run the same command again.** Expected: PASS.

### Task 2: Tolerant decrypt for the two keys

**Files:**
- Modify: `src/codemie/service/settings/base_settings.py:15-20,43-48,70-77`
- Test: `tests/codemie/service/settings/test_settings_service.py`

**Interfaces:** Consumes the Task 1 list. Produces `BaseSettingsService.DECRYPT_TOLERANT_KEYS`, which every subclass inherits.

```python
DECRYPT_TOLERANT_KEYS: frozenset[str] = frozenset({"github_webhook_secret", "gitlab_webhook_token"})
```

Test-first: yes — `test_tolerant_key_decrypt_failure_keeps_raw_value` fails because `_decrypt_fields` raises today.

- [ ] **Step 1: Write failing tests.** Set `encryption_service` to a `MagicMock` whose `decrypt` raises for the value `"bad"` and returns `"dec:" + v` for every other value.
  - `test_tolerant_key_decrypt_failure_keeps_raw_value`: parametrize over both keys and over `ValueError` and `TypeError`. The creds are `[<key>="bad", secure_header_value="x"]`. The result holds `"bad"` (not empty, not `None`) for the key and `"dec:x"` for `secure_header_value`. A patched `codemie.service.settings.base_settings.logger.warning` is called once. Its message contains the key and the exception type name and does not contain `"bad"` (AC6).
  - `test_other_key_decrypt_failure_still_raises`: `secure_header_value="bad"` raises from `SettingsService._decrypt_fields` (AC6).
  - `test_settings_index_service_inherits_tolerance`: the same failure goes through `SettingsIndexService._decrypt_fields` and keeps `"bad"` without raising (`AttributeError` guard).
- [ ] **Step 2: Run the tests and see them fail.** Run `poetry run pytest tests/codemie/service/settings/test_settings_service.py -k "tolerant or other_key_decrypt or inherits_tolerance" -v`. Expected: FAIL with the mock's exception.
- [ ] **Step 3: Implement.**
  - Add the `DECRYPT_TOLERANT_KEYS` constant shown above next to `MASKED_VALUE`.
  - Add `from codemie.configs import logger`.
  - In `_decrypt_fields`, wrap the decrypt in `try/except Exception` only when `cred.key in cls.DECRYPT_TOLERANT_KEYS`. On failure, keep `cred.value` and log `logger.warning(f"Failed to decrypt {cred.key}: {type(e).__name__}")`. Leave the path for every other key unchanged so it still raises.
- [ ] **Step 4: Run the same command again.** Expected: PASS.

---

## Negative-constraint pass

- Tolerance applies to the two keys only, and other keys still raise: Task 2, tested by `test_other_key_decrypt_failure_still_raises`.
- The warning never contains the value: Task 2 asserts it.
- Stored values are not rewritten by any task.
- No codemie-ui change, no change to the signature bypass, no marked ciphertext format, no rotation work: no task touches any of these.
- No same-value guard or edit freeze: `_handle_new_creds` is left unchanged (Task 1 only tests it).
- `_decrypt_credentials` is not the place for the tolerance: Task 2 edits only `_decrypt_fields`.
- No encrypt-on-masked-re-save and no marked ciphertext: `_handle_new_creds` is left unchanged, and Task 1 pins that a masked re-save keeps the stored plaintext.
- AC8 and the `/sanity` request go in the MR description, not in a task.
