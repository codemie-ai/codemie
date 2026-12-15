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


from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from codemie_tools.base.models import CredentialTypes

from codemie.configs import config
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.service.internal_requests.base import InternalRequestOrigins, VerifiedControlPlaneRequest
from codemie.rest_api.security.user import User
from codemie.service.activity.activity_models import IntegrationEvent
from codemie.service.internal_requests.encryption import ApplicationKeyCrypto, SealedFields
from codemie.service.encryption.base_encryption_service import Base64EncryptionService
from codemie.service.internal_requests import integrations as integration
from codemie.service.settings.base_settings import BaseSettingsService
from codemie.service.internal_requests.integrations import AuditUnavailableError, IntegrationAccessDeniedError
from codemie.service.internal_requests.integrations import ResolveRequest, SignedResolveCall
from codemie.service.settings.settings import SettingsService


@pytest.fixture
def dependencies(monkeypatch):
    monkeypatch.setattr(config, "ENV", "prod")
    monkeypatch.setattr(BaseSettingsService, "encryption_service", Base64EncryptionService())
    user = User(id="runner", username="runner", email="runner@example.com", project_names=["demo"])
    query, insert, release = Mock(), AsyncMock(), AsyncMock()
    session = SimpleNamespace(commit=AsyncMock())

    @asynccontextmanager
    async def get_session():
        yield session

    @contextmanager
    def get_sync_session():
        yield session

    monkeypatch.setattr(integration, "get_async_session", get_session)
    monkeypatch.setattr(integration, "get_session", get_sync_session)
    monkeypatch.setattr(
        integration.application_repository, "get_visible_project", Mock(return_value=SimpleNamespace(name="demo"))
    )
    monkeypatch.setattr(integration, "aload_user_by_id", AsyncMock(return_value=SimpleNamespace(user=user)))
    monkeypatch.setattr(Settings, "get_by_project_names", query)
    monkeypatch.setattr(integration.activity_event_repository, "async_insert", insert)
    monkeypatch.setattr(integration.activity_event_repository, "async_insert_strict", release)
    return SimpleNamespace(query=query, insert=insert, release=release, commit=session.commit)


def make_call(credential_type, selector, acting_as=None):
    crypto = Mock(spec=ApplicationKeyCrypto)
    crypto.seal.return_value = SealedFields(alg="alg", wrapped_key="wrapped", iv="iv", ciphertext="sealed", tag="tag")
    return SignedResolveCall(
        application=VerifiedControlPlaneRequest(
            application_name="control-plane", principal_id="runner", nonce="nonce", crypto=crypto
        ),
        request=ResolveRequest.model_validate(
            {"project": "demo", "credential_type": credential_type, "selector": selector, "run": {"id": "run-123"}}
            | ({"acting_as": acting_as} if acting_as else {})
        ),
    )


def setting(alias, url, credential_type=CredentialTypes.GIT):
    values = [CredentialValues(key="url", value=url), CredentialValues(key="token", value="test-value")]
    return Settings(
        id=alias,
        project_name="demo",
        setting_type=SettingType.PROJECT,
        alias=alias,
        credential_type=credential_type,
        credential_values=SettingsService._encrypt_fields(values),
    )


@pytest.mark.asyncio
async def test_resolve_returns_all_candidates_and_keeps_stored_values_encrypted(dependencies):
    url = "https://git.example.com/team/repo"
    call = make_call(CredentialTypes.GIT, {"repo": url})
    repo = setting("repo", url)
    encrypted_token = repo.credential_values[1].value
    dependencies.query.return_value = [setting("host", "https://git.example.com"), repo]

    result = await integration.InternalIntegrationsService(origin=InternalRequestOrigins.CONTROL_PLANE).resolve(call)

    dependencies.query.assert_called_once_with(["demo"], credential_type=CredentialTypes.GIT)
    assert [item.setting_id for item in result] == ["host", "repo"]
    assert all(item.public_fields == {} for item in result)
    plaintext, binding = call.application.crypto.seal.call_args.args
    assert b'"token":"test-value"' in plaintext
    assert (binding.setting_id, binding.nonce) == ("repo", "nonce")
    assert repo.credential_values[1].value == encrypted_token != "test-value"
    event, _ = dependencies.release.call_args.args
    assert event.event_type == IntegrationEvent.RELEASED
    assert event.attributes["run_id"] == "run-123"
    assert "test-value" not in event.model_dump_json()
    dependencies.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_denies_platform_budget_keys_to_project_members(dependencies):
    url = "https://llm.example.com"
    call = make_call(CredentialTypes.LITE_LLM, {"url": url})
    dependencies.query.return_value = [
        setting(f"{SettingsService.PROJECT_BUDGET_ALIAS_PREFIX}private", url, CredentialTypes.LITE_LLM)
    ]

    with pytest.raises(IntegrationAccessDeniedError):
        await integration.InternalIntegrationsService(origin=InternalRequestOrigins.CONTROL_PLANE).resolve(call)

    call.application.crypto.seal.assert_not_called()
    dependencies.release.assert_not_awaited()
    event, _ = dependencies.insert.call_args.args
    assert event.event_type == IntegrationEvent.DENIED


@pytest.mark.asyncio
async def test_resolve_leaves_out_platform_budget_keys_and_releases_the_rest_to_a_member(dependencies):
    url = "https://llm.example.com"
    call = make_call(CredentialTypes.LITE_LLM, {"url": url})
    budget = setting(f"{SettingsService.PROJECT_BUDGET_ALIAS_PREFIX}private", url, CredentialTypes.LITE_LLM)
    dependencies.query.return_value = [budget, setting("team-llm", url, CredentialTypes.LITE_LLM)]

    result = await integration.InternalIntegrationsService(origin=InternalRequestOrigins.CONTROL_PLANE).resolve(call)

    assert [item.setting_id for item in result] == ["team-llm"]


@pytest.mark.asyncio
async def test_resolve_refuses_to_release_when_audit_commit_fails(dependencies, monkeypatch):
    url = "https://git.example.com/team/repo"
    dependencies.query.return_value = [setting("repo", url)]
    dependencies.commit.side_effect = RuntimeError("internal database error")
    logger = Mock()
    monkeypatch.setattr(integration, "logger", logger)

    with pytest.raises(AuditUnavailableError):
        await integration.InternalIntegrationsService(origin=InternalRequestOrigins.CONTROL_PLANE).resolve(
            make_call(CredentialTypes.GIT, {"repo": url})
        )

    dependencies.release.assert_awaited_once()
    logger.info.assert_not_called()
    assert "internal database error" not in str(logger.error.call_args)


@pytest.mark.asyncio
@pytest.mark.parametrize("acting_as", [{"kind": "service"}, {"kind": "project", "project": "demo"}])
async def test_a_service_token_run_still_never_gets_platform_budget_keys(dependencies, monkeypatch, acting_as):
    url = "https://llm.example.com"
    monkeypatch.setattr(integration.application_repository, "get_active_by_name", Mock(return_value=object()))
    budget = setting(f"{SettingsService.PROJECT_BUDGET_ALIAS_PREFIX}private", url, CredentialTypes.LITE_LLM)
    dependencies.query.return_value = [budget, setting("team-llm", url, CredentialTypes.LITE_LLM)]
    call = make_call(CredentialTypes.LITE_LLM, {"url": url}, acting_as)

    result = await integration.InternalIntegrationsService(origin=InternalRequestOrigins.CONTROL_PLANE).resolve(call)

    assert [item.setting_id for item in result] == ["team-llm"]
