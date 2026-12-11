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

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient, ASGITransport

from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.settings import Settings, CredentialTypes, CredentialValues, SettingType
from codemie.rest_api.routers.user_settings import router
from codemie.rest_api.security.authentication import User

# Create a FastAPI app and include the router
app = FastAPI()
app.include_router(router)


@pytest.fixture(autouse=True)
def _restore_env(monkeypatch):
    """Tests below switch ``config.ENV`` off "local"; restore it so later tests see the session's ENV
    (a non-local ENV makes the log record factory JSON-encode messages)."""
    monkeypatch.setattr(config, "ENV", config.ENV)


@pytest.fixture
def anyio_backend():
    return 'asyncio'


user_settings = Settings(
    user_id="user123",
    project_name="test_project",
    alias="test_alias",
    credential_type=CredentialTypes.AWS,
    credential_values=[{"key": "test_key", "value": "test_value"}],
)

project_settings = Settings(
    user_id="user123",
    project_name="test_project",
    alias="test_project_alias",
    credential_type=CredentialTypes.JIRA,
    credential_values=[{"key": "test_key", "value": "test_value"}],
)

project_admin_settings = Settings(
    user_id="user123",
    project_name="test_other_project",
    alias="test_other_project_alias",
    credential_type=CredentialTypes.GCP,
    credential_values=[{"key": "test_key", "value": "test_value"}],
)

project_app_admin_settings = Settings(
    user_id="user123",
    project_name="test_app_admin_project",
    alias="test_app_admin_alias",
    credential_type=CredentialTypes.GIT,
    credential_values=[{"key": "test_key", "value": "test_value"}],
)


@pytest.mark.anyio
@patch('codemie.service.settings.settings_index_service.SettingsIndexService.run')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_index_user_settings(mock_authenticate, mock_index_service):
    mock_authenticate.return_value = User(id="user123", username="testuser")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get("/v1/settings/user", headers={"user-id": "user123"})
    mock_index_service.assert_called_once()

    assert response.status_code == 200


@pytest.mark.anyio
@patch('codemie.service.settings.settings.SettingsService.get_settings')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_index_available_settings(mock_authenticate, mock_get_settings):
    if config.ENV == "local":
        config.ENV = "dev"
    mock_authenticate.return_value = User(id="user123", username="testuser")
    mock_get_settings.side_effect = [[project_settings], [user_settings]]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get("/v1/settings/user/available", headers={"user-id": "user123"})

    assert response.status_code == 200
    assert response.json() == [user_settings.model_dump(), project_settings.model_dump()]


@pytest.mark.anyio
@patch('codemie.service.settings.settings.SettingsService.get_settings')
@patch('codemie.service.settings.settings.SettingsService.get_all_settings')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_index_settings_scope_query_param_has_no_effect(
    mock_authenticate, mock_get_all_settings, mock_get_settings
):
    # The endpoint no longer accepts a caller-supplied scope: a regular (non-admin) user is
    # still limited to their own member projects even when a marketplace scope is requested,
    # so get_all_settings (unscoped) must never be reached for this user.
    if config.ENV == "local":
        config.ENV = "dev"
    mock_authenticate.return_value = User(id="user123", username="testuser")
    mock_get_settings.side_effect = [[project_settings], [user_settings]]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get("/v1/settings/user/available?scope=marketplace", headers={"user-id": "user123"})

    assert response.status_code == 200
    mock_get_all_settings.assert_not_called()
    assert response.json() == [user_settings.model_dump(), project_settings.model_dump()]


@pytest.mark.anyio
@patch('codemie.service.settings.settings.SettingsService.get_settings')
@patch('codemie.service.settings.settings.SettingsService.get_all_settings')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_index_settings_admin(mock_authenticate, mock_get_all_settings, mock_get_settings):
    if config.ENV == "local":
        config.ENV = "dev"
    mock_authenticate.return_value = User(id="user123", username="testuser", roles=["admin"], is_admin=True)
    mock_get_all_settings.return_value = [project_settings, project_admin_settings]
    mock_get_settings.side_effect = [[user_settings]]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get("/v1/settings/user/available", headers={"user-id": "user123"})

    assert response.status_code == 200
    assert response.json() == [
        user_settings.model_dump(),
        project_settings.model_dump(),
        project_admin_settings.model_dump(),
    ]


@pytest.mark.anyio
@patch('codemie.service.settings.settings.SettingsService.get_settings')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_index_settings_app_admin(mock_authenticate, mock_get_settings):
    if config.ENV == "local":
        config.ENV = "dev"
    mock_authenticate.return_value = User(
        id="user123", username="testuser", admin_project_names=["test_app_admin_project"]
    )
    mock_get_settings.side_effect = [[project_app_admin_settings], [user_settings]]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get("/v1/settings/user/available", headers={"user-id": "user123"})

    assert response.status_code == 200
    assert response.json() == [user_settings.model_dump(), project_app_admin_settings.model_dump()]


@pytest.mark.anyio
@patch('codemie.service.settings.settings.SettingsService.get_settings')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_index_no_user_settings(mock_authenticate, mock_get_settings):
    mock_authenticate.return_value = User(id="user123", username="testuser")
    mock_get_settings.return_value = []

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get("/v1/settings/user/available", headers={"user-id": "user123"})

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.anyio
@patch('codemie.service.settings.settings_tester.SettingsTester.test')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_test_setting(mock_authenticate, mock_test_setting):
    mock_authenticate.return_value = User(id="user123", username="testuser")
    mock_test_setting.return_value = (True, "Test Passed")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            "/v1/settings/test/",
            headers={"user-id": "user123"},
            json={"credential_type": "Jira", "credential_values": [{"key": "test_key", "value": "test_value"}]},
        )

    assert response.status_code == 200
    assert response.json() == {"success": True, "message": "Test Passed"}


@pytest.mark.anyio
@patch('codemie.service.settings.settings_tester.SettingsTester.test')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_test_setting_exception(mock_authenticate, mock_test_setting):
    mock_authenticate.return_value = User(id="user123", username="testuser")
    mock_test_setting.side_effect = Exception("Test Failed")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        with pytest.raises(ExtendedHTTPException):
            await ac.post(
                "/v1/settings/test/",
                headers={"user-id": "user123"},
                json={"credential_type": "Jira", "credential_values": [{"key": "test_key", "value": "test_value"}]},
            )


def _stored(
    credential_type=CredentialTypes.JIRA, setting_type=SettingType.USER, user_id="owner-1", project_name="proj-A"
):
    s = Settings(
        user_id=user_id,
        project_name=project_name,
        alias="stored_alias",
        credential_type=credential_type,
        credential_values=[{"key": "test_key", "value": "test_value"}],
        setting_type=setting_type,
    )
    s.id = "stored-1"
    return s


@pytest.mark.anyio
@patch("codemie.service.settings.settings_tester.SettingsTester.test")
@patch("codemie.rest_api.models.settings.Settings.get_by_id")
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_test_setting_foreign_user_setting_denied(mock_auth, mock_get_by_id, mock_test):
    mock_auth.return_value = User(id="attacker-9", username="attacker")
    mock_get_by_id.return_value = _stored(setting_type=SettingType.USER, user_id="owner-1")
    transport = ASGITransport(app=app)
    with pytest.raises(ExtendedHTTPException) as exc:
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.post(
                "/v1/settings/test/",
                headers={"user-id": "attacker-9"},
                json={"credential_type": "Jira", "setting_id": "stored-1"},
            )
    assert exc.value.code == status.HTTP_403_FORBIDDEN
    mock_test.assert_not_called()


@pytest.mark.anyio
@patch("codemie.service.settings.settings_tester.SettingsTester.test")
@patch("codemie.rest_api.models.settings.Settings.get_by_id")
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_test_setting_owner_allowed(mock_auth, mock_get_by_id, mock_test):
    mock_auth.return_value = User(id="owner-1", username="owner")
    mock_get_by_id.return_value = _stored(setting_type=SettingType.USER, user_id="owner-1")
    mock_test.return_value = (True, "ok")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        resp = await ac.post(
            "/v1/settings/test/",
            headers={"user-id": "owner-1"},
            json={"credential_type": "Jira", "setting_id": "stored-1"},
        )
    assert resp.status_code == 200
    mock_test.assert_called_once()


@pytest.mark.anyio
@patch("codemie.service.settings.settings_tester.GenericJiraIssueTool")
@patch("codemie.rest_api.models.settings.Settings.get_by_id")
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_test_setting_changed_url_refused_with_fixed_message(mock_auth, mock_get_by_id, mock_jira_tool):
    mock_auth.return_value = User(id="owner-1", username="owner")
    stored = _stored(setting_type=SettingType.USER, user_id="owner-1")
    stored.credential_values = [
        CredentialValues(key="url", value="https://jira.corp.example"),
        CredentialValues(key="token", value="stored-token-value"),
    ]
    mock_get_by_id.return_value = stored
    transport = ASGITransport(app=app)
    with pytest.raises(ExtendedHTTPException) as exc:
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.post(
                "/v1/settings/test/",
                headers={"user-id": "owner-1"},
                json={
                    "credential_type": "Jira",
                    "setting_id": "stored-1",
                    "credential_values": [
                        {"key": "url", "value": "https://attacker.example"},
                        {"key": "token", "value": "**********"},
                    ],
                },
            )
    assert exc.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert exc.value.details == "The endpoint was changed. Re-enter the credentials to test the new endpoint."
    for text in (exc.value.message, exc.value.details, exc.value.help):
        assert "attacker.example" not in text
    mock_jira_tool.assert_not_called()


@pytest.mark.anyio
@patch("codemie.service.settings.settings_tester.SettingsTester.test")
@patch("codemie.rest_api.models.settings.Settings.get_by_id")
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_test_setting_project_member_allowed(mock_auth, mock_get_by_id, mock_test):
    mock_auth.return_value = User(id="member-2", username="member", project_names=["proj-A"])
    mock_get_by_id.return_value = _stored(setting_type=SettingType.PROJECT, user_id="owner-1", project_name="proj-A")
    mock_test.return_value = (True, "ok")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        resp = await ac.post(
            "/v1/settings/test/",
            headers={"user-id": "member-2"},
            json={"credential_type": "Jira", "setting_id": "stored-1"},
        )
    assert resp.status_code == 200
    mock_test.assert_called_once()


@pytest.mark.anyio
@patch("codemie.service.settings.settings_tester.SettingsTester.test")
@patch("codemie.rest_api.models.settings.Settings.get_by_id")
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_test_setting_project_non_member_denied(mock_auth, mock_get_by_id, mock_test):
    if config.ENV == "local":
        config.ENV = "dev"
    mock_auth.return_value = User(id="outsider-3", username="outsider", project_names=["proj-B"])
    mock_get_by_id.return_value = _stored(setting_type=SettingType.PROJECT, project_name="proj-A")
    transport = ASGITransport(app=app)
    with pytest.raises(ExtendedHTTPException) as exc:
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.post(
                "/v1/settings/test/",
                headers={"user-id": "outsider-3"},
                json={"credential_type": "Jira", "setting_id": "stored-1"},
            )
    assert exc.value.code == status.HTTP_403_FORBIDDEN
    mock_test.assert_not_called()


@pytest.mark.anyio
@patch("codemie.service.settings.settings_tester.SettingsTester.test")
@patch("codemie.rest_api.models.settings.Settings.get_by_id")
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_test_setting_credential_type_mismatch_rejected(mock_auth, mock_get_by_id, mock_test):
    mock_auth.return_value = User(id="owner-1", username="owner")
    mock_get_by_id.return_value = _stored(credential_type=CredentialTypes.JIRA, user_id="owner-1")
    transport = ASGITransport(app=app)
    with pytest.raises(ExtendedHTTPException) as exc:
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.post(
                "/v1/settings/test/",
                headers={"user-id": "owner-1"},
                json={"credential_type": "Confluence", "setting_id": "stored-1"},
            )
    assert exc.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY
    mock_test.assert_not_called()


@pytest.mark.anyio
@patch("codemie.service.settings.settings_tester.SettingsTester.test")
@patch("codemie.rest_api.models.settings.Settings.get_by_id")
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_test_setting_missing_setting_returns_404(mock_auth, mock_get_by_id, mock_test):
    mock_auth.return_value = User(id="owner-1", username="owner")
    mock_get_by_id.return_value = None
    transport = ASGITransport(app=app)
    with pytest.raises(ExtendedHTTPException) as exc:
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.post(
                "/v1/settings/test/",
                headers={"user-id": "owner-1"},
                json={"credential_type": "Jira", "setting_id": "does-not-exist"},
            )
    assert exc.value.code == status.HTTP_404_NOT_FOUND
    mock_test.assert_not_called()


@pytest.mark.anyio
@patch('codemie.service.settings.settings.SettingsService.create_setting')
@patch('codemie.rest_api.routers.user_settings.project_access_check')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_create_user_setting_project_access_denied(
    mock_authenticate,
    mock_project_access_check,
    mock_create_setting,
):
    user = User(id="user123", username="testuser", project_names=["other_project"])
    mock_authenticate.return_value = user
    mock_project_access_check.side_effect = ExtendedHTTPException(
        code=status.HTTP_403_FORBIDDEN,
        message="Access denied",
        details="You do not have permission to access the project 'forbidden_project'.",
    )
    mock_create_setting.return_value = None

    request_data = {
        "project_name": "forbidden_project",
        "alias": "test_alias",
        "credential_type": "AWS",
        "credential_values": [{"key": "test_key", "value": "test_value"}],
    }
    transport = ASGITransport(app=app)

    with pytest.raises(ExtendedHTTPException) as excinfo:
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.post("/v1/settings/user", headers={"user-id": "user123"}, json=request_data)

    assert excinfo.value.code == status.HTTP_403_FORBIDDEN
    assert "Access denied" in excinfo.value.message
    mock_project_access_check.assert_called_once_with(user, "forbidden_project")
    mock_create_setting.assert_not_called()


@pytest.mark.anyio
@patch('codemie.service.settings.settings.SettingsService.get_setting_ability')
@patch('codemie.service.settings.settings.SettingsService.update_settings')
@patch('codemie.rest_api.routers.user_settings.project_access_check')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_update_user_setting_project_access_denied(
    mock_authenticate, mock_project_access_check, mock_update_setting, mock_get_setting_ability
):
    user = User(id="user123", username="testuser", project_names=["other_project"])
    mock_authenticate.return_value = user
    mock_project_access_check.side_effect = ExtendedHTTPException(
        code=status.HTTP_403_FORBIDDEN,
        message="Access denied",
        details="You do not have permission to access the project 'forbidden_project'.",
    )
    mock_get_setting_ability.return_value = True
    mock_update_setting.return_value = None

    request_data = {
        "project_name": "forbidden_project",
        "alias": "test_alias",
        "credential_type": "AWS",
        "credential_values": [{"key": "test_key", "value": "test_value"}],
    }
    transport = ASGITransport(app=app)

    with pytest.raises(ExtendedHTTPException) as excinfo:
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.put("/v1/settings/user/setting_123", headers={"user-id": "user123"}, json=request_data)

    assert excinfo.value.code == status.HTTP_403_FORBIDDEN
    assert "Access denied" in excinfo.value.message
    mock_project_access_check.assert_called_once_with(user, "forbidden_project")
    mock_update_setting.assert_not_called()


@pytest.mark.anyio
@patch("codemie.rest_api.routers.user_settings.validate_litellm_request")
@patch("codemie.enterprise.litellm.require_litellm_enabled")
@patch("codemie.configs.customer_config.CustomerConfig.is_feature_enabled")
@patch('codemie.service.settings.settings.SettingsService.create_setting')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_regular_user_create_litellm_denied_when_personal_feature_disabled(
    mock_authenticate,
    mock_create_setting,
    mock_is_feature_enabled,
    mock_require_litellm_enabled,
    mock_validate_litellm_request,
):
    user = User(id="user123", username="testuser", project_names=["test_project"])
    user.is_admin = False
    mock_authenticate.return_value = user
    mock_is_feature_enabled.return_value = False

    request_data = {
        "project_name": "test_project",
        "alias": "personal-litellm",
        "credential_type": "LiteLLM",
        "credential_values": [{"key": "api_key", "value": "sk-test"}],
    }
    transport = ASGITransport(app=app)

    with pytest.raises(ExtendedHTTPException) as excinfo:
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.post("/v1/settings/user", headers={"user-id": "user123"}, json=request_data)

    assert excinfo.value.code == status.HTTP_403_FORBIDDEN
    assert excinfo.value.message == "Access denied"
    assert excinfo.value.details == "Personal LiteLLM integrations are not enabled for this customer."
    mock_is_feature_enabled.assert_any_call("personalLiteLLMIntegrations")
    mock_require_litellm_enabled.assert_not_called()
    mock_validate_litellm_request.assert_not_called()
    mock_create_setting.assert_not_called()


@pytest.mark.anyio
@patch("codemie.rest_api.routers.user_settings.validate_litellm_request")
@patch("codemie.enterprise.litellm.require_litellm_enabled")
@patch("codemie.configs.customer_config.CustomerConfig.is_feature_enabled")
@patch('codemie.service.settings.settings.SettingsService.create_setting')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_regular_user_create_litellm_allowed_when_personal_feature_enabled(
    mock_authenticate,
    mock_create_setting,
    mock_is_feature_enabled,
    mock_require_litellm_enabled,
    mock_validate_litellm_request,
):
    user = User(id="user123", username="testuser", project_names=["test_project"])
    user.is_admin = False
    mock_authenticate.return_value = user
    mock_is_feature_enabled.return_value = True
    created_setting = SimpleNamespace(id_="setting-123")
    mock_create_setting.return_value = created_setting

    request_data = {
        "project_name": "test_project",
        "alias": "personal-litellm",
        "credential_type": "LiteLLM",
        "credential_values": [{"key": "api_key", "value": "sk-test"}],
    }
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post("/v1/settings/user", headers={"user-id": "user123"}, json=request_data)

    assert response.status_code == 200
    assert response.json() == {"message": "Specified credentials saved", "id": "setting-123"}
    mock_is_feature_enabled.assert_any_call("personalLiteLLMIntegrations")
    mock_require_litellm_enabled.assert_called_once_with()
    mock_validate_litellm_request.assert_called_once()
    mock_create_setting.assert_called_once()
    assert mock_create_setting.call_args.kwargs["user_id"] == "user123"
    assert mock_create_setting.call_args.kwargs["user"] == user


@pytest.mark.anyio
@patch("codemie.rest_api.routers.user_settings.validate_litellm_request")
@patch("codemie.enterprise.litellm.require_litellm_enabled")
@patch("codemie.configs.customer_config.CustomerConfig.is_feature_enabled")
@patch('codemie.service.settings.settings.SettingsService.update_settings')
@patch('codemie.service.settings.settings.SettingsService.get_setting_ability')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_regular_user_update_litellm_denied_when_personal_feature_disabled(
    mock_authenticate,
    mock_get_setting_ability,
    mock_update_settings,
    mock_is_feature_enabled,
    mock_require_litellm_enabled,
    mock_validate_litellm_request,
):
    user = User(id="user123", username="testuser", project_names=["test_project"])
    user.is_admin = False
    mock_authenticate.return_value = user
    mock_is_feature_enabled.return_value = False

    request_data = {
        "project_name": "test_project",
        "alias": "personal-litellm",
        "credential_type": "LiteLLM",
        "credential_values": [{"key": "api_key", "value": "sk-test"}],
    }
    transport = ASGITransport(app=app)

    with pytest.raises(ExtendedHTTPException) as excinfo:
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.put("/v1/settings/user/setting_123", headers={"user-id": "user123"}, json=request_data)

    assert excinfo.value.code == status.HTTP_403_FORBIDDEN
    assert excinfo.value.message == "Access denied"
    assert excinfo.value.details == "Personal LiteLLM integrations are not enabled for this customer."
    mock_is_feature_enabled.assert_any_call("personalLiteLLMIntegrations")
    mock_get_setting_ability.assert_not_called()
    mock_update_settings.assert_not_called()
    mock_require_litellm_enabled.assert_not_called()
    mock_validate_litellm_request.assert_not_called()


@pytest.mark.anyio
@patch("codemie.rest_api.routers.user_settings.Settings")
@patch("codemie.rest_api.routers.user_settings.Ability")
@patch("codemie.rest_api.routers.user_settings.validate_litellm_request")
@patch("codemie.enterprise.litellm.require_litellm_enabled")
@patch("codemie.configs.customer_config.CustomerConfig.is_feature_enabled")
@patch('codemie.service.settings.settings.SettingsService.update_settings')
@patch('codemie.service.settings.settings.SettingsService.get_setting_ability')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_regular_user_update_litellm_allowed_when_personal_feature_enabled(
    mock_authenticate,
    mock_get_setting_ability,
    mock_update_settings,
    mock_is_feature_enabled,
    mock_require_litellm_enabled,
    mock_validate_litellm_request,
    mock_ability,
    mock_settings,
):
    user = User(id="user123", username="testuser", project_names=["test_project"])
    user.is_admin = False
    mock_authenticate.return_value = user
    mock_is_feature_enabled.return_value = True
    mock_get_setting_ability.return_value = object()
    mock_ability.return_value.can.return_value = True
    # Same project as the request below, so the new project-transfer path is not exercised here.
    mock_settings.get_by_id.return_value.project_name = "test_project"

    request_data = {
        "project_name": "test_project",
        "alias": "personal-litellm",
        "credential_type": "LiteLLM",
        "credential_values": [{"key": "api_key", "value": "sk-test"}],
    }
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.put("/v1/settings/user/setting_123", headers={"user-id": "user123"}, json=request_data)

    assert response.status_code == 200
    assert response.json() == {"message": "Specified credentials updated"}
    mock_is_feature_enabled.assert_any_call("personalLiteLLMIntegrations")
    mock_require_litellm_enabled.assert_called_once_with()
    mock_validate_litellm_request.assert_called_once()
    mock_get_setting_ability.assert_called_once()
    mock_update_settings.assert_called_once()


@pytest.mark.anyio
@patch("codemie.rest_api.routers.user_settings.validate_litellm_request")
@patch("codemie.enterprise.litellm.require_litellm_enabled")
@patch("codemie.configs.customer_config.CustomerConfig.is_feature_enabled")
@patch('codemie.service.settings.settings.SettingsService.create_setting')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_admin_create_litellm_unchanged_when_personal_feature_disabled(
    mock_authenticate,
    mock_create_setting,
    mock_is_feature_enabled,
    mock_require_litellm_enabled,
    mock_validate_litellm_request,
):
    user = User(id="admin123", username="admin", roles=["admin"], is_admin=True)
    mock_authenticate.return_value = user
    mock_is_feature_enabled.return_value = False
    created_setting = SimpleNamespace(id_="setting-456")
    mock_create_setting.return_value = created_setting

    request_data = {
        "project_name": "test_project",
        "alias": "admin-litellm",
        "credential_type": "LiteLLM",
        "credential_values": [{"key": "api_key", "value": "sk-admin"}],
    }
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post("/v1/settings/user", headers={"user-id": "admin123"}, json=request_data)

    assert response.status_code == 200
    assert response.json() == {"message": "Specified credentials saved", "id": "setting-456"}
    assert "personalLiteLLMIntegrations" not in [c.args[0] for c in mock_is_feature_enabled.call_args_list]
    mock_require_litellm_enabled.assert_called_once_with()
    mock_validate_litellm_request.assert_called_once()
    mock_create_setting.assert_called_once()


@pytest.mark.anyio
@patch(
    "codemie.configs.customer_config.CustomerConfig.is_feature_enabled",
    return_value=True,
)
@patch("codemie.rest_api.models.settings.Settings.check_ms_teams_exist_for_user", return_value=True)
@patch("codemie.service.assistant.assistant_service.AssistantService.belongs_to_project", return_value=True)
@patch('codemie.service.settings.settings.SettingsService.create_setting')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_create_user_setting_accepts_ms_teams(
    mock_authenticate, mock_create_setting, mock_belongs_to_project, mock_singleton, mock_is_feature_enabled
):
    mock_authenticate.return_value = User(id="user123", username="testuser", project_names=["test_project"])
    created_setting = SimpleNamespace(id_="setting-789")
    mock_create_setting.return_value = created_setting

    request_data = {
        "project_name": "test_project",
        "alias": "ms-teams-alias",
        "credential_type": "MSTeams",
        "credential_values": [{"key": "assistant_ids", "value": ["assistant-1"]}],
    }
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post("/v1/settings/user", headers={"user-id": "user123"}, json=request_data)

    assert response.status_code == status.HTTP_200_OK
    mock_create_setting.assert_called_once()


@pytest.mark.anyio
@patch(
    "codemie.configs.customer_config.CustomerConfig.is_feature_enabled",
    return_value=True,
)
@patch(
    "codemie.rest_api.models.settings.Settings.check_ms_teams_exist_for_user",
    side_effect=ValueError("duplicate"),
)
@patch("codemie.service.assistant.assistant_service.AssistantService.belongs_to_project", return_value=True)
@patch('codemie.service.settings.settings.SettingsService.create_setting')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_create_user_setting_ms_teams_singleton_conflict(
    mock_authenticate, mock_create_setting, mock_belongs_to_project, mock_singleton, mock_is_feature_enabled
):
    mock_authenticate.return_value = User(id="user123", username="testuser", project_names=["test_project"])

    request_data = {
        "project_name": "test_project",
        "alias": "ms-teams-alias",
        "credential_type": "MSTeams",
        "credential_values": [{"key": "assistant_ids", "value": ["assistant-1"]}],
    }
    transport = ASGITransport(app=app)

    with pytest.raises(ExtendedHTTPException) as excinfo:
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.post("/v1/settings/user", headers={"user-id": "user123"}, json=request_data)

    assert excinfo.value.code == status.HTTP_409_CONFLICT
    mock_create_setting.assert_not_called()


@pytest.mark.anyio
@patch(
    "codemie.rest_api.models.settings.Settings.get_by_id",
    return_value=SimpleNamespace(user_id="user123", project_name="test_project"),
)
@patch("codemie.rest_api.routers.user_settings.Ability")
@patch(
    "codemie.configs.customer_config.CustomerConfig.is_feature_enabled",
    return_value=True,
)
@patch("codemie.rest_api.models.settings.Settings.check_ms_teams_exist_for_user", return_value=True)
@patch("codemie.service.assistant.assistant_service.AssistantService.belongs_to_project", return_value=True)
@patch(
    "codemie.rest_api.models.settings.Settings.find_by_id",
    return_value=SimpleNamespace(user_id="user123", project_name="test_project"),
)
@patch('codemie.service.settings.settings.SettingsService.update_settings')
@patch('codemie.service.settings.settings.SettingsService.get_setting_ability')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_update_user_setting_accepts_ms_teams(
    mock_authenticate,
    mock_get_setting_ability,
    mock_update_settings,
    mock_find_by_id,
    mock_belongs_to_project,
    mock_singleton,
    mock_is_feature_enabled,
    mock_ability,
    mock_get_by_id,
):
    mock_authenticate.return_value = User(id="user123", username="testuser", project_names=["test_project"])
    mock_get_setting_ability.return_value = object()
    mock_ability.return_value.can.return_value = True

    request_data = {
        "project_name": "test_project",
        "alias": "ms-teams-alias",
        "credential_type": "MSTeams",
        "credential_values": [{"key": "assistant_ids", "value": ["assistant-1"]}],
    }
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.put("/v1/settings/user/setting_123", headers={"user-id": "user123"}, json=request_data)

    assert response.status_code == status.HTTP_200_OK
    mock_update_settings.assert_called_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stored_alias",
    ["__internal__IDE_abc", "codemie:project:test_project:category:premium", "Schedule_my-datasource"],
)
@patch("codemie.rest_api.routers.user_settings.Settings")
@patch("codemie.rest_api.routers.user_settings.Ability")
@patch('codemie.service.settings.settings.SettingsService.update_settings')
@patch('codemie.service.settings.settings.SettingsService.get_setting_ability')
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_update_user_setting_refuses_rename_of_managed_row_with_project_change(
    mock_authenticate, mock_get_setting_ability, mock_update_settings, mock_ability, mock_settings, stored_alias
):
    user = User(id="user123", username="testuser", project_names=["test_project", "second_project"])
    user.is_admin = False
    mock_authenticate.return_value = user
    mock_get_setting_ability.return_value = object()
    mock_ability.return_value.can.return_value = True
    mock_settings.get_by_id.return_value.project_name = "test_project"
    mock_settings.get_by_id.return_value.alias = stored_alias

    request_data = {
        "project_name": "second_project",
        "alias": "ordinary-git",
        "credential_type": "Git",
        "credential_values": [{"key": "token", "value": "t"}],
    }
    transport = ASGITransport(app=app)

    with pytest.raises(ExtendedHTTPException) as excinfo:
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            await ac.put("/v1/settings/user/setting_123", headers={"user-id": "user123"}, json=request_data)

    assert excinfo.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert stored_alias in excinfo.value.details
    mock_update_settings.assert_not_called()


@pytest.mark.anyio
@patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider.authenticate_and_load_user")
async def test_create_user_setting_rejects_unknown_credential_type(mock_authenticate):
    """An unrecognized credential_type must fail request validation (422), not reach the service."""
    mock_authenticate.return_value = User(id="user123", username="testuser")

    request_data = {
        "project_name": "test_project",
        "alias": "bogus-alias",
        "credential_type": "NotARealCredentialType",
        "credential_values": [{"key": "api_key", "value": "x"}],
    }
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post("/v1/settings/user", headers={"user-id": "user123"}, json=request_data)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
