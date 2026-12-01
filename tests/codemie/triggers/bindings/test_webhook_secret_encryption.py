# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import hashlib
import hmac
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException, Request

from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.service.encryption.base_encryption_service import Base64EncryptionService
from codemie.service.monitoring.webhook_monitoring_service import WebhookMonitoringService
from codemie.service.settings.settings import SettingsService
from codemie.triggers.bindings.webhook import WebhookService
from codemie_tools.base.models import CredentialTypes

GITHUB_SECRET = "test-github-webhook-secret-12345"
GITLAB_TOKEN = "test-gitlab-webhook-token-12345"
PAYLOAD = b'{"action": "opened", "number": 42, "pull_request": {"id": 1}}'


@pytest.fixture(autouse=True)
def base64_encryption(monkeypatch):
    monkeypatch.setattr(SettingsService, "encryption_service", Base64EncryptionService())


@pytest.fixture(autouse=True)
def _silence_metrics():
    with patch.object(WebhookMonitoringService, "send_webhook_invocation_metric", return_value=None):
        yield


def _stored_webhook_setting(values: dict) -> Settings:
    creds = SettingsService._encrypt_fields([CredentialValues(key=k, value=v) for k, v in values.items()])
    return Settings(
        id="webhook-setting-id",
        user_id="user-123",
        project_name="test-project",
        alias="encrypted-webhook",
        credential_type=CredentialTypes.WEBHOOK,
        credential_values=creds,
        setting_type=SettingType.USER,
    )


def _load_setting(stored: Settings) -> Settings:
    handlers = MagicMock()
    handlers.handle.return_value = stored
    with patch("codemie.service.settings.settings.build_settings_handlers", return_value=handlers):
        return SettingsService.retrieve_setting({"webhook_id": "w1"})


def _github_request(secret: str) -> Request:
    request = MagicMock(spec=Request)
    signature = hmac.new(secret.encode("utf-8"), PAYLOAD, hashlib.sha256).hexdigest()
    request.headers = {
        "X-Hub-Signature-256": f"sha256={signature}",
        "X-GitHub-Event": "pull_request",
        "X-GitHub-Delivery": "12345-67890-abcdef",
        "User-Agent": "GitHub-Hookshot/abc123",
        "Content-Type": "application/json",
    }
    return request


def _gitlab_request(token: str):
    request = MagicMock()
    request.headers = {
        "X-Gitlab-Event": "Push Hook",
        "X-Gitlab-Delivery": "abc-123",
        "X-Gitlab-Token": token,
        "User-Agent": "GitLab/16.0",
    }
    return request


def _legacy_setting(values: dict) -> Settings:
    return Settings(
        id="webhook-setting-id",
        user_id="user-123",
        project_name="test-project",
        alias="legacy-webhook",
        credential_type=CredentialTypes.WEBHOOK,
        credential_values=[CredentialValues(key=k, value=v) for k, v in values.items()],
        setting_type=SettingType.USER,
    )


def _returns_input_on_failure():
    service = MagicMock()
    service.decrypt.side_effect = lambda value: value
    return service


def _raises_on_failure():
    service = MagicMock()
    service.decrypt.side_effect = ValueError("cannot decrypt")
    return service


@pytest.mark.parametrize("backend", [_returns_input_on_failure, _raises_on_failure])
def test_legacy_plaintext_github_secret_still_accepted(monkeypatch, backend):
    monkeypatch.setattr(SettingsService, "encryption_service", backend())
    stored = _legacy_setting({"webhook_id": "w1", "github_webhook_secret": GITHUB_SECRET})

    setting = _load_setting(stored)

    assert setting.credential("github_webhook_secret") == GITHUB_SECRET
    assert WebhookService.verify_security_header(_github_request(GITHUB_SECRET), setting, PAYLOAD) is True
    with pytest.raises(HTTPException) as exc_info:
        WebhookService.verify_security_header(_github_request("wrong-secret"), setting, PAYLOAD)
    assert exc_info.value.status_code == 401


@pytest.mark.parametrize("backend", [_returns_input_on_failure, _raises_on_failure])
def test_legacy_plaintext_gitlab_token_still_accepted(monkeypatch, backend):
    monkeypatch.setattr(SettingsService, "encryption_service", backend())
    stored = _legacy_setting({"webhook_id": "w1", "gitlab_webhook_token": GITLAB_TOKEN})

    setting = _load_setting(stored)

    assert setting.credential("gitlab_webhook_token") == GITLAB_TOKEN
    assert WebhookService.verify_security_header(_gitlab_request(GITLAB_TOKEN), setting, b'{"object_kind":"push"}')
    with pytest.raises(HTTPException) as exc_info:
        WebhookService.verify_security_header(_gitlab_request("wrong-token"), setting, b'{"object_kind":"push"}')
    assert exc_info.value.status_code == 401


@pytest.mark.parametrize("key", ["github_webhook_secret", "gitlab_webhook_token"])
def test_legacy_plaintext_secret_is_masked_on_read(key):
    stored = _legacy_setting({"webhook_id": "w1", key: "legacy-plaintext"})

    masked = SettingsService.hide_sensitive_fields(stored)

    assert masked.credential(key) == SettingsService.MASKED_VALUE
    assert masked.credential("webhook_id") == "w1"


@pytest.mark.parametrize("key", ["github_webhook_secret", "gitlab_webhook_token"])
def test_masked_resave_leaves_legacy_plaintext_unchanged(key):
    stored = _legacy_setting({"webhook_id": "w1", key: "legacy-plaintext"})
    existing = {c.key: c for c in stored.credential_values}

    SettingsService._handle_new_creds(
        existing, False, [CredentialValues(key=key, value=SettingsService.MASKED_VALUE)], stored
    )

    assert stored.credential(key) == "legacy-plaintext"


@pytest.mark.parametrize("key", ["github_webhook_secret", "gitlab_webhook_token"])
def test_entering_secret_again_encrypts_legacy_plaintext(key):
    stored = _legacy_setting({"webhook_id": "w1", key: "legacy-plaintext"})
    existing = {c.key: c for c in stored.credential_values}

    SettingsService._handle_new_creds(existing, False, [CredentialValues(key=key, value="new-secret")], stored)

    assert stored.credential(key) == Base64EncryptionService().encrypt("new-secret")


def test_github_signed_call_accepted_after_encryption():
    stored = _stored_webhook_setting({"webhook_id": "w1", "github_webhook_secret": GITHUB_SECRET})
    assert stored.credential("github_webhook_secret") != GITHUB_SECRET

    setting = _load_setting(stored)

    assert WebhookService.verify_security_header(_github_request(GITHUB_SECRET), setting, PAYLOAD) is True
    with pytest.raises(HTTPException) as exc_info:
        WebhookService.verify_security_header(_github_request("wrong-secret"), setting, PAYLOAD)
    assert exc_info.value.status_code == 401


def test_gitlab_token_accepted_after_encryption():
    stored = _stored_webhook_setting({"webhook_id": "w1", "gitlab_webhook_token": GITLAB_TOKEN})
    assert stored.credential("gitlab_webhook_token") != GITLAB_TOKEN

    setting = _load_setting(stored)

    assert WebhookService.verify_security_header(_gitlab_request(GITLAB_TOKEN), setting, b'{"object_kind":"push"}')
    with pytest.raises(HTTPException) as exc_info:
        WebhookService.verify_security_header(_gitlab_request("wrong-token"), setting, b'{"object_kind":"push"}')
    assert exc_info.value.status_code == 401
