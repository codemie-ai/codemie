# EPMCDME-17689: encrypt and mask the GitHub and GitLab webhook secrets

## Intent

WEBHOOK integrations keep `github_webhook_secret` and `gitlab_webhook_token` in plaintext, and every read API returns them unmasked. Saving, loading and masking all key off one list, `SettingsService.LIST_OF_SENSITIVE_FIELDS` (`src/codemie/service/settings/settings.py:132-158`), and these two keys were never added to it. The sibling key `secure_header_value` already goes through that path from start to finish (`webhook.py:300-304`). This change puts the two secrets on the same footing for every value saved from now on, masks them on every read, and keeps signed GitHub and GitLab calls working for secrets that were stored unencrypted before the change. An existing secret stays as stored until a user enters it again and saves the integration.

## Behaviour

1. **Sensitive list.** Add both keys to `LIST_OF_SENSITIVE_FIELDS`. Existing paths then do the rest: create and update encrypt the keys (`settings.py:407-419`, `_handle_new_creds` `:628-642`), and `retrieve_setting` decrypts them for the webhook (`webhook.py:103`, `settings.py:1954-1982`). `hide_sensitive_fields` masks them in `get_all_settings`, `get_settings`, `get_setting_ability` and `SettingsIndexService.run` (`base_settings.py:88-97`). Masking keys off the field name, so it applies to stored plaintext and stored ciphertext alike. A submitted `**********` keeps the stored secret, whether that is plaintext or ciphertext (`settings.py:631,640`). A newly entered value is stored encrypted. A blank value is dropped (`base_settings.py:80-86`), which, as before, means no token check.
2. **Tolerant decrypt for the two keys.** In `BaseSettingsService._decrypt_fields` (`base_settings.py:71-77`), when the backend raises while decrypting one of the two keys, keep the stored value, log a warning that names the key and the exception type (never the value), and carry on with the remaining fields. Every other key behaves as it does today: its decrypt failure still raises. This is what keeps secrets stored as plaintext usable: on Azure, Base64 and Vault (non-string value) decrypt raises on plaintext and the raw value is kept. GCP, AWS and Vault already log and return the input (`gcp_encryption_service.py:40-47`), so there the plaintext comes back unchanged and the new warning never appears. This is the per-value tolerance the code already uses for sensitive prompt variables (`assistant_service.py:1157-1163`), not a new policy.
3. **Stored values.** Values stored before this change are not rewritten by any startup or deployment step. A stored plaintext secret is encrypted only when a user enters the secret again and saves the integration. Opening an integration and saving it with the masked value unchanged leaves the stored secret as it was.

## Acceptance criteria

- AC1: Creating a WEBHOOK integration, or saving an existing one with a newly entered value, stores `github_webhook_secret` and `gitlab_webhook_token` encrypted.
- AC2: For a WEBHOOK integration in a project, `GET /v1/settings/user/available` returns both fields as `**********` to any project member, and so does every other read path listed above. This holds for stored plaintext and for stored ciphertext.
- AC3: A correctly signed GitHub call (HMAC) and a correct GitLab token are accepted for an integration saved after this change, because verification uses the decrypted value. A wrong signature or token is still rejected with 401.
- AC4: A regression test covers masking of both keys and passes in CI.
- AC5: Saving with `**********` keeps the stored value unchanged, plaintext or ciphertext. A blank value removes the key. A newly entered value is stored encrypted, replacing a stored plaintext one.
- AC6: When decrypting either key raises, `_decrypt_fields` keeps the raw value, logs a warning without the value, and decrypts the remaining fields. When decrypting any other key raises, the exception propagates as before.
- AC7: For an integration whose secret was stored as plaintext before this change and has not been saved again, a correctly signed GitHub call and a correct GitLab token are accepted exactly as before, on backends whose decrypt raises and on backends whose decrypt returns its input. A wrong signature or token is still rejected with 401.
- AC8 (outside CI): The MR description asks the platform team to deploy the change against a copy of a production database and to confirm that each existing webhook still accepts its signed calls (handoff, "Outside check").

Tests are written first and are mock-based, like their neighbours. Masking and save/retrieve tests go in `tests/codemie/service/settings/test_settings_service.py`, with reversible encryption taken from `test_exchange_settings.py:50-54`. Webhook round-trip and stored-plaintext tests go in `tests/codemie/triggers/bindings/test_webhook_secret_encryption.py`, alongside `test_webhook_github_integration.py` and `test_gitlab_webhook_security.py`.

## Non-goals

- Any step that rewrites existing stored values. Existing plaintext secrets stay as stored.
- Encrypting a stored plaintext secret when the integration is saved with the masked value unchanged.
- The signature-check bypass through `_handle_no_security` when provider headers are absent (`webhook.py:290,296,495-516`).
- Any codemie-ui change. Both fields are already `sensitive: true` (`codemie-ui/src/utils/settingsUIConfig.ts:1036-1040,1052-1056`).
- Tolerant decrypt, or any other behaviour change, for keys other than the two.
- Release notes and deployment runbook. These go in the MR description (handoff, "Deployment caveats"), together with the `/sanity` request.
- Secrets created, edited, or read and saved back through old pods while the release rolls out. No edit freeze, same-value guard or re-save step.
- Rotating, or recommending rotation of, secrets that were readable before this release. Values already exposed stay valid.
- A marked or versioned ciphertext format. The two secrets are stored like every other sensitive settings key.

## Decisions

- Leave existing stored values in their current form until a user enters the secret again and saves — user, Jira EPMCDME-17689 updated on 2026-11-27
- Leave a masked re-save as a no-op for the stored value, rather than encrypting legacy plaintext on any save — user, option A
- Put the tolerant decrypt in the shared `_decrypt_fields` rather than only in `SettingsService._decrypt_credentials`. That protects every reader, including the four without a try/except. Side effect: in the webhook loader, fields after a failed webhook secret now decrypt — user
- Tolerate decrypt failures for the two keys only, rather than for all keys — user
- Have the warning log name the key and exception type rather than any value or ciphertext
- Put the masking regression test at service level rather than router level, as the handoff places it
- Keep stored secrets as unmarked ciphertext, as every other sensitive settings key is stored, rather than introducing a marked or versioned format — user, answers AR-4
- Leave edits and read-and-save round trips through old pods during the rollout unhandled, rather than adding a same-value guard or an edit freeze — user, answers AR-2
- Recommend no rotation of secrets exposed before this release, rather than asking owners to rotate them — user, answers AR-6
- Model the per-key tolerance on the existing prompt-variable decrypt (`assistant_service.py:1157-1163`) rather than a new failure policy

## Assumptions and risks

- Stored plaintext is read through the tolerant decrypt on every webhook call. On Azure and Vault the first decrypt of a plaintext value can fail only because the value is not ciphertext, so the warning is expected noise until the secret is saved again. On GCP, AWS and Vault the backend logs an error for each such call.
- Base64 can decode a plaintext leftover into garbage without raising. Tolerance does not catch that, and the webhook answers 401. Base64 is a development backend.
- A plaintext secret that happens to be valid ciphertext for the configured backend cannot be told apart from ciphertext, and would decrypt to something else. No such value is expected.
- GCP, AWS and Vault return the input on a failed decrypt, so a real decrypt failure on a stored ciphertext (for example a KMS outage) gives a 401 with no distinct signal.
- While the release rolls out, old pods compare signed calls against ciphertext and answer 401 for any secret saved after the change: until promotion under blue/green, and for the whole rollout under the chart's default rolling update (`values.yaml:20`). Only secrets saved during that window are affected. A rollback leaves such secrets as ciphertext that old code cannot read, and they have to be entered again.
- Stored ciphertext carries no marker, so plaintext rows cannot be listed later except by trying to decrypt them.
