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

"""Tests for LiteLLM credentials retrieval (codemie.enterprise.litellm.credentials)."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from codemie_tools.base.models import CredentialTypes
from sqlalchemy.exc import SQLAlchemyError


def _setting(
    *,
    setting_id: str,
    alias: str,
    api_key: str,
    default: bool = False,
    project_name: str = "project-a",
    setting_type: str = "user",
    user_id: str = "user-1",
    is_global: bool = False,
    credential_type: CredentialTypes = CredentialTypes.LITE_LLM,
) -> MagicMock:
    setting = MagicMock()
    setting.id = setting_id
    setting.alias = alias
    setting.default = default
    setting.project_name = project_name
    setting.setting_type = setting_type
    setting.user_id = user_id
    setting.is_global = is_global
    setting.credential_type = credential_type
    setting.credential_values = []
    setting.normalize_values.return_value = {"api_key": api_key, "url": "https://litellm.local"}
    setting.credential.side_effect = {"api_key": api_key, "url": "https://litellm.local"}.get
    return setting


class TestGetLiteLLMCredentialsForUser:
    """Test get_litellm_credentials_for_user() function."""

    def test_returns_user_level_credentials_when_found(self):
        """Test returns user-level credentials when found."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-user-key", url="http://localhost:4000")

        with patch(
            "codemie.service.settings.settings.SettingsService.get_litellm_creds", return_value=mock_credentials
        ) as mock_get_creds:
            from codemie.enterprise.litellm.credentials import get_litellm_credentials_for_user

            result = get_litellm_credentials_for_user(user_id="test-user", user_applications=["app1", "app2"])

            # Should return user-level credentials
            assert result is mock_credentials
            assert result.api_key == "sk-user-key"

            # Should have checked user-level first (project_name=None)
            mock_get_creds.assert_called_once_with(project_name=None, user_id="test-user")

    def test_returns_application_level_credentials_when_user_level_not_found(self):
        """Test returns app-level credentials when user-level not found."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_app_credentials = LiteLLMCredentials(api_key="sk-app-key", url="http://localhost:4000")

        def get_creds_side_effect(project_name, user_id):
            if project_name is None:
                # User-level not found
                raise Exception("Not found")
            elif project_name == "app1":
                # App-level found
                return mock_app_credentials
            else:
                raise Exception("Not found")

        with patch(
            "codemie.service.settings.settings.SettingsService.get_litellm_creds", side_effect=get_creds_side_effect
        ) as mock_get_creds:
            from codemie.enterprise.litellm.credentials import get_litellm_credentials_for_user

            result = get_litellm_credentials_for_user(user_id="test-user", user_applications=["app1", "app2"])

            # Should return app-level credentials
            assert result is mock_app_credentials
            assert result.api_key == "sk-app-key"

            # Should have checked user-level first, then app1
            assert mock_get_creds.call_count == 2

    def test_checks_all_applications_in_order(self):
        """Test checks all applications in order until credentials found."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_app2_credentials = LiteLLMCredentials(api_key="sk-app2-key", url="http://localhost:4000")

        def get_creds_side_effect(project_name, user_id):
            if project_name is None:
                # User-level not found
                raise Exception("Not found")
            elif project_name == "app1":
                # App1-level not found
                raise Exception("Not found")
            elif project_name == "app2":
                # App2-level found
                return mock_app2_credentials
            else:
                raise Exception("Not found")

        with patch(
            "codemie.service.settings.settings.SettingsService.get_litellm_creds", side_effect=get_creds_side_effect
        ) as mock_get_creds:
            from codemie.enterprise.litellm.credentials import get_litellm_credentials_for_user

            result = get_litellm_credentials_for_user(user_id="test-user", user_applications=["app1", "app2", "app3"])

            # Should return app2-level credentials
            assert result is mock_app2_credentials
            assert result.api_key == "sk-app2-key"

            # Should have checked user-level, app1, and app2 (stops at app2)
            assert mock_get_creds.call_count == 3

    def test_returns_none_when_no_credentials_found(self):
        """Test returns None when no credentials found anywhere."""
        with patch(
            "codemie.service.settings.settings.SettingsService.get_litellm_creds", side_effect=Exception("Not found")
        ) as mock_get_creds:
            from codemie.enterprise.litellm.credentials import get_litellm_credentials_for_user

            result = get_litellm_credentials_for_user(user_id="test-user", user_applications=["app1", "app2"])

            # Should return None
            assert result is None

            # Should have checked user-level and all apps
            assert mock_get_creds.call_count == 3  # user + app1 + app2

    def test_returns_none_when_no_applications(self):
        """Test returns None when user has no applications and no user-level creds."""
        with patch(
            "codemie.service.settings.settings.SettingsService.get_litellm_creds", side_effect=Exception("Not found")
        ) as mock_get_creds:
            from codemie.enterprise.litellm.credentials import get_litellm_credentials_for_user

            result = get_litellm_credentials_for_user(user_id="test-user", user_applications=[])

            # Should return None
            assert result is None

            # Should have checked only user-level
            assert mock_get_creds.call_count == 1

    def test_logs_debug_messages_on_success(self):
        """Test logs debug messages when credentials found."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-user-key", url="http://localhost:4000")

        with (
            patch("codemie.service.settings.settings.SettingsService.get_litellm_creds", return_value=mock_credentials),
            patch("codemie.enterprise.litellm.credentials.logger") as mock_logger,
        ):
            from codemie.enterprise.litellm.credentials import get_litellm_credentials_for_user

            get_litellm_credentials_for_user(user_id="test-user", user_applications=["app1"])

            # Should have logged success
            mock_logger.debug.assert_called_once()
            call_args = mock_logger.debug.call_args[0][0]
            assert "Found user-level LiteLLM credentials" in call_args
            assert "test-user" in call_args

    def test_logs_debug_messages_on_failure(self):
        """Test logs debug/warning messages when credentials not found."""
        with (
            patch(
                "codemie.service.settings.settings.SettingsService.get_litellm_creds",
                side_effect=Exception("Not found"),
            ),
            patch("codemie.enterprise.litellm.credentials.logger") as mock_logger,
        ):
            from codemie.enterprise.litellm.credentials import get_litellm_credentials_for_user

            get_litellm_credentials_for_user(user_id="test-user", user_applications=["app1"])

            # Should have logged failures (warning for unexpected exceptions)
            # Since we raise generic Exception, it's logged as warning, not debug
            assert mock_logger.warning.call_count >= 1
            # At least one call should mention error retrieving credentials
            warning_calls = [call[0][0] for call in mock_logger.warning.call_args_list]
            assert any("error" in msg.lower() and "credentials" in msg.lower() for msg in warning_calls)

    def test_logs_debug_for_expected_exceptions(self):
        """Test logs debug (not warning) for expected exceptions like ValueError."""
        with (
            patch(
                "codemie.service.settings.settings.SettingsService.get_litellm_creds",
                side_effect=ValueError("Invalid credentials"),
            ),
            patch("codemie.enterprise.litellm.credentials.logger") as mock_logger,
        ):
            from codemie.enterprise.litellm.credentials import get_litellm_credentials_for_user

            get_litellm_credentials_for_user(user_id="test-user", user_applications=["app1"])

            # Should have logged with debug (expected exception)
            assert mock_logger.debug.call_count >= 1
            # Should NOT have logged warnings for expected exceptions
            assert mock_logger.warning.call_count == 0
            # At least one debug call should mention no credentials
            debug_calls = [call[0][0] for call in mock_logger.debug.call_args_list]
            assert any("No" in msg and "credentials" in msg for msg in debug_calls)

    def test_stops_at_first_valid_credentials(self):
        """Test stops searching when first valid credentials found (doesn't check remaining apps)."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-app1-key", url="http://localhost:4000")

        def get_creds_side_effect(project_name, user_id):
            if project_name is None:
                # User-level not found
                raise Exception("Not found")
            elif project_name == "app1":
                # App1-level found
                return mock_credentials
            else:
                # Should never be called for app2
                raise AssertionError("Should not check app2")

        with patch(
            "codemie.service.settings.settings.SettingsService.get_litellm_creds", side_effect=get_creds_side_effect
        ) as mock_get_creds:
            from codemie.enterprise.litellm.credentials import get_litellm_credentials_for_user

            result = get_litellm_credentials_for_user(user_id="test-user", user_applications=["app1", "app2"])

            # Should return app1 credentials
            assert result is mock_credentials

            # Should have checked user-level and app1 only (not app2)
            assert mock_get_creds.call_count == 2


class TestResolveLiteLLMUserCredentials:
    def setup_method(self):
        from codemie.enterprise.litellm.credentials import clear_litellm_user_credentials_cache

        clear_litellm_user_credentials_cache()

    def teardown_method(self):
        from codemie.enterprise.litellm.credentials import clear_litellm_user_credentials_cache

        clear_litellm_user_credentials_cache()

    def test_resolves_credentials_via_settings_service_for_current_project(self):
        from codemie.enterprise.litellm.credentials import resolve_litellm_user_credentials
        from codemie.rest_api.models.settings import LiteLLMCredentials

        credentials = LiteLLMCredentials(api_key="sk-default", url="https://litellm.local")
        setting = _setting(setting_id="s2", alias="default-key", api_key="sk-default")

        with (
            patch(
                "codemie.service.settings.settings.SettingsService.get_litellm_creds",
                return_value=credentials,
            ) as mock_get_creds,
            patch(
                "codemie.service.settings.settings.SettingsService.retrieve_setting",
                return_value=setting,
            ) as mock_retrieve,
        ):
            result = resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-a",
            )

        assert result is not None
        assert result.credentials.api_key == "sk-default"
        assert result.alias == "default-key"
        assert result.setting_id == "s2"
        mock_get_creds.assert_called_once_with(project_name="project-a", user_id="user-1")
        mock_retrieve.assert_called_once()

    def test_returns_none_when_settings_service_has_no_credentials(self):
        from codemie.enterprise.litellm.credentials import resolve_litellm_user_credentials

        with patch("codemie.service.settings.settings.SettingsService.get_litellm_creds", return_value=None):
            result = resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-a",
            )

        assert result is None

    def test_returns_none_when_resolved_credentials_have_empty_api_key(self):
        from codemie.enterprise.litellm.credentials import resolve_litellm_user_credentials
        from codemie.rest_api.models.settings import LiteLLMCredentials

        with patch(
            "codemie.service.settings.settings.SettingsService.get_litellm_creds",
            return_value=LiteLLMCredentials(api_key="", url="https://litellm.local"),
        ):
            result = resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-a",
            )

        assert result is None

    def test_returns_none_when_no_user_id(self):
        from codemie.enterprise.litellm.credentials import resolve_litellm_user_credentials

        result = resolve_litellm_user_credentials(
            user_id="",
            username="user@example.com",
            project_name="project-a",
        )

        assert result is None

    def test_logs_error_without_exception_details_and_returns_none_when_resolution_raises(self):
        from codemie.enterprise.litellm.credentials import resolve_litellm_user_credentials

        with (
            patch(
                "codemie.service.settings.settings.SettingsService.get_litellm_creds",
                side_effect=RuntimeError("api_key=sk-secret"),
            ),
            patch("codemie.enterprise.litellm.credentials.logger") as mock_logger,
        ):
            result = resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-a",
            )

        assert result is None
        message = mock_logger.error.call_args.args[0]
        assert "user_litellm_credentials_resolution_failed" in message
        assert "username='user@example.com'" in message
        assert "user_id='user-1'" in message
        assert "project_name='project-a'" in message
        assert "exception_type=RuntimeError" in message
        assert "sk-secret" not in message
        assert not mock_logger.error.call_args.kwargs.get("exc_info")

    def test_caches_positive_result_per_project(self):
        from codemie.enterprise.litellm.credentials import resolve_litellm_user_credentials
        from codemie.rest_api.models.settings import LiteLLMCredentials

        project_a_credentials = LiteLLMCredentials(api_key="sk-project-a", url="https://litellm.local")
        project_b_credentials = LiteLLMCredentials(api_key="sk-project-b", url="https://litellm.local")
        project_a_setting = _setting(setting_id="s1", alias="key-a", api_key="sk-project-a", project_name="project-a")
        project_b_setting = _setting(setting_id="s2", alias="key-b", api_key="sk-project-b", project_name="project-b")

        with (
            patch(
                "codemie.service.settings.settings.SettingsService.get_litellm_creds",
                side_effect=[project_a_credentials, project_b_credentials],
            ) as mock_get,
            patch(
                "codemie.service.settings.settings.SettingsService.retrieve_setting",
                side_effect=[project_a_setting, project_b_setting],
            ),
        ):
            first = resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-a",
            )
            second = resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-b",
            )
            third = resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-a",
            )

        assert first is not None
        assert second is not None
        assert third is not None
        assert first.credentials.api_key == "sk-project-a"
        assert second.credentials.api_key == "sk-project-b"
        assert third.credentials.api_key == "sk-project-a"
        assert mock_get.call_count == 2

    def test_caches_negative_result_per_project(self):
        from codemie.enterprise.litellm.credentials import resolve_litellm_user_credentials

        with patch(
            "codemie.service.settings.settings.SettingsService.get_litellm_creds",
            side_effect=[None, None],
        ) as mock_get:
            first = resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-a",
            )
            second = resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-b",
            )
            third = resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-a",
            )

        assert first is None
        assert second is None
        assert third is None
        assert mock_get.call_count == 2

    def test_cache_can_be_cleared_for_all_project_entries_of_user(self):
        from codemie.enterprise.litellm.credentials import (
            clear_litellm_user_credentials_cache,
            resolve_litellm_user_credentials,
        )
        from codemie.rest_api.models.settings import LiteLLMCredentials

        credentials = LiteLLMCredentials(api_key="sk-only", url="https://litellm.local")
        setting = _setting(setting_id="s1", alias="only-key", api_key="sk-only")

        with (
            patch(
                "codemie.service.settings.settings.SettingsService.get_litellm_creds",
                return_value=credentials,
            ) as mock_get,
            patch(
                "codemie.service.settings.settings.SettingsService.retrieve_setting",
                return_value=setting,
            ),
        ):
            resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-a",
            )
            resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-b",
            )
            clear_litellm_user_credentials_cache("user-1")
            resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-a",
            )
            resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-b",
            )

        assert mock_get.call_count == 4

    def test_create_user_litellm_setting_clears_user_cache(self):
        from codemie.rest_api.models.settings import CredentialValues, SettingRequest
        from codemie.service.settings.settings import SettingsService
        from codemie_tools.base.models import CredentialTypes

        request = SettingRequest(
            project_name="project-a",
            alias="user-litellm",
            credential_type=CredentialTypes.LITE_LLM,
            credential_values=[CredentialValues(key="api_key", value="sk-user")],
        )

        with (
            patch("codemie.rest_api.models.settings.Settings.check_alias_unique"),
            patch("codemie.service.settings.settings.SettingsService.check_webhook_unique"),
            patch(
                "codemie.service.settings.settings.SettingsService._prepare_cred_values",
                return_value=request.credential_values,
            ),
            patch(
                "codemie.service.settings.settings.SettingsService._encrypt_fields",
                return_value=request.credential_values,
            ),
            patch("codemie.service.settings.settings.ensure_application_exists"),
            patch("codemie.service.settings.settings.Settings") as mock_settings_model,
            patch("codemie.enterprise.litellm.credentials.clear_litellm_user_credentials_cache") as mock_clear,
        ):
            mock_settings_model.return_value.save.return_value = SimpleNamespace(id="setting-1")

            SettingsService.create_setting(user_id="user-1", request=request)

        mock_clear.assert_called_once_with("user-1")

    def test_update_user_litellm_setting_clears_user_cache(self):
        from codemie.rest_api.models.settings import CredentialValues, SettingRequest
        from codemie.service.settings.settings import SettingsService
        from codemie_tools.base.models import CredentialTypes

        request = SettingRequest(
            project_name="project-a",
            alias="user-litellm",
            credential_type=CredentialTypes.LITE_LLM,
            credential_values=[CredentialValues(key="api_key", value="sk-user")],
        )
        existing = MagicMock()
        existing.credential_values = []
        existing.user_id = "user-1"

        with (
            patch("codemie.rest_api.models.settings.Settings.check_alias_unique"),
            patch("codemie.service.settings.settings.SettingsService.check_webhook_unique"),
            patch("codemie.rest_api.models.settings.Settings.get_by_id", return_value=existing),
            patch(
                "codemie.service.settings.settings.SettingsService._prepare_cred_values",
                return_value=request.credential_values,
            ),
            patch("codemie.service.settings.settings.SettingsService._handle_new_creds"),
            patch("codemie.enterprise.litellm.credentials.clear_litellm_user_credentials_cache") as mock_clear,
        ):
            SettingsService.update_settings(
                credential_id="setting-1",
                request=request,
                user_id="user-1",
            )

        mock_clear.assert_called_once_with("user-1")

    def test_delete_user_litellm_setting_clears_user_cache(self):
        from codemie.rest_api.routers.user_settings import delete_user_setting
        from codemie_tools.base.models import CredentialTypes

        user = MagicMock()
        user.id = "user-1"
        setting_ability = MagicMock()
        setting_ability.credential_type = CredentialTypes.LITE_LLM

        with (
            patch(
                "codemie.rest_api.routers.user_settings.SettingsService.get_setting_ability",
                return_value=setting_ability,
            ),
            patch("codemie.rest_api.routers.user_settings.Ability") as mock_ability,
            patch("codemie.rest_api.routers.user_settings.BedrockOrchestratorService.delete_all_entities"),
            patch("codemie.rest_api.routers.user_settings.SettingsService.delete_setting") as mock_delete,
        ):
            mock_ability.return_value.can.return_value = True

            delete_user_setting(setting_id="setting-1", user=user)

        mock_delete.assert_called_once_with(credential_id="setting-1", user_id="user-1")

    def test_returns_none_when_retrieved_setting_is_project_scoped(self):
        """Project-scoped keys (e.g. platform budget key) must not activate user_credentials_bypass."""
        from codemie.enterprise.litellm.credentials import resolve_litellm_user_credentials
        from codemie.rest_api.models.settings import LiteLLMCredentials

        credentials = LiteLLMCredentials(api_key="sk-platform", url="https://litellm.local")
        project_setting = _setting(
            setting_id="s-platform",
            alias="codemie:project:project-a:category:platform",
            api_key="sk-platform",
            setting_type="project",
        )

        with (
            patch(
                "codemie.service.settings.settings.SettingsService.get_litellm_creds",
                return_value=credentials,
            ),
            patch(
                "codemie.service.settings.settings.SettingsService.retrieve_setting",
                return_value=project_setting,
            ),
        ):
            result = resolve_litellm_user_credentials(
                user_id="user-1",
                username="user@example.com",
                project_name="project-a",
            )

        assert result is None


INTEGRATION_ID = "integration-1"


def _own_integration(**overrides) -> MagicMock:
    fields = {
        "setting_id": INTEGRATION_ID,
        "alias": "personal-integration",
        "api_key": "sk-integration",
    }
    fields.update(overrides)
    return _setting(**fields)


def _encrypted_integration(stored_key: str = "enc:sk-integration", **overrides) -> MagicMock:
    from codemie.rest_api.models.settings import CredentialValues

    row = _own_integration(**overrides)
    row.credential_values = [
        CredentialValues(key="api_key", value=stored_key),
        CredentialValues(key="url", value="https://litellm.local"),
    ]
    row.credential.side_effect = lambda key: next((c.value for c in row.credential_values if c.key == key), None)
    return row


def _encryption_service(*, available: bool = True) -> MagicMock:
    service = MagicMock()
    service.decrypt.side_effect = lambda value: value.removeprefix("enc:") if available else value
    return service


def _encrypted_with(service):
    return patch("codemie.service.settings.settings.SettingsService.encryption_service", service)


def _resolve_integration(row, *, integration_id: str = INTEGRATION_ID, user_id="user-1", project_name="project-a"):
    from codemie.enterprise.litellm.credentials import resolve_integration_credentials

    with patch(
        "codemie.rest_api.models.settings.Settings.get_by_id",
        return_value=row,
        side_effect=None if row is not None else KeyError(integration_id),
    ) as by_id:
        result = resolve_integration_credentials(integration_id, user_id=user_id, project_name=project_name)
    by_id.assert_called_once_with(integration_id)
    return result


def _rejection_of(row, **kwargs):
    from codemie.enterprise.litellm.credentials import IntegrationHeaderError

    with pytest.raises(IntegrationHeaderError) as raised:
        _resolve_integration(row, **kwargs)
    return raised.value


class TestResolveIntegrationCredentials:
    def setup_method(self):
        from codemie.enterprise.litellm.credentials import clear_litellm_user_credentials_cache

        clear_litellm_user_credentials_cache()

    def teardown_method(self):
        from codemie.enterprise.litellm.credentials import clear_litellm_user_credentials_cache

        clear_litellm_user_credentials_cache()

    def test_own_integration_in_project_is_resolved(self):
        result = _resolve_integration(_own_integration())

        assert result.credentials.api_key == "sk-integration"
        assert result.setting_id == INTEGRATION_ID
        assert result.alias == "personal-integration"
        assert result.is_personal is True

    @pytest.mark.parametrize(
        ("row", "project_name"),
        [
            (_own_integration(project_name="project-b", is_global=True), "project-a"),
            (_own_integration(project_name="Project-A"), "project-a"),
            (_own_integration(project_name="project-b"), None),
        ],
        ids=["own_global", "project_casing", "no_project_named"],
    )
    def test_own_integration_is_resolved(self, row, project_name):
        assert _resolve_integration(row, project_name=project_name).credentials.api_key == "sk-integration"

    @pytest.mark.parametrize(
        ("row", "reason"),
        [
            (_own_integration(user_id="user-2"), "not_owned"),
            (_own_integration(user_id="user-2", project_name="project-b", is_global=True), "not_owned"),
            (_own_integration(setting_type="project"), "not_user_scope"),
            (_own_integration(setting_type="project", is_global=True), "not_user_scope"),
            (
                _own_integration(setting_type="project", alias="codemie:project:project-a:category:platform"),
                "not_user_scope",
            ),
            (None, "not_found"),
            (_own_integration(setting_id="other-id"), "not_found"),
            (_own_integration(credential_type=CredentialTypes.JIRA), "not_found"),
        ],
        ids=[
            "other_user",
            "other_users_global_row",
            "project_scope",
            "global_project_row",
            "budget_key",
            "missing",
            "id_mismatch",
            "other_credential_type",
        ],
    )
    @pytest.mark.parametrize("project_name", ["project-a", None])
    def test_foreign_integration_is_rejected(self, row, reason, project_name):
        error = _rejection_of(row, project_name=project_name)

        assert error.rejection == reason
        assert error.integration_project is None

    def test_own_integration_of_another_project_is_rejected_and_names_its_project(self):
        error = _rejection_of(_own_integration(project_name="project-b"))

        assert error.rejection == "project_mismatch"
        assert error.integration_project == "project-b"

    def test_id_over_length_cap_is_rejected_without_lookup(self):
        from codemie.enterprise.litellm.credentials import IntegrationHeaderError, resolve_integration_credentials

        with (
            patch("codemie.rest_api.models.settings.Settings.get_by_id") as by_id,
            pytest.raises(IntegrationHeaderError) as raised,
        ):
            resolve_integration_credentials("a" * 201, user_id="user-1", project_name="project-a")

        assert raised.value.rejection == "not_found"
        by_id.assert_not_called()

    def test_empty_key_is_rejected_and_not_cached(self):
        assert _rejection_of(_own_integration(api_key="")).rejection == "empty_key"
        assert _resolve_integration(_own_integration()).credentials.api_key == "sk-integration"

    def test_failed_decryption_is_rejected_and_not_cached(self):
        with patch(
            "codemie.service.settings.settings.SettingsService._decrypt_fields",
            side_effect=ValueError("sk-secret"),
        ):
            error = _rejection_of(_own_integration())

        assert error.rejection == "decrypt_failed"
        assert "sk-secret" not in str(error)
        assert _resolve_integration(_own_integration()).credentials.api_key == "sk-integration"

    def test_decrypted_key_is_cached_while_the_row_is_checked_every_time(self):
        service = _encryption_service()

        with _encrypted_with(service):
            results = [_resolve_integration(_encrypted_integration()) for _ in range(2)]

        service.decrypt.assert_called_once_with("enc:sk-integration")
        assert [result.credentials.api_key for result in results] == ["sk-integration", "sk-integration"]

    def test_rotated_key_replaces_the_cached_one_without_a_cache_clear(self):
        with _encrypted_with(_encryption_service()):
            _resolve_integration(_encrypted_integration())
            result = _resolve_integration(_encrypted_integration("enc:sk-rotated"))

        assert result.credentials.api_key == "sk-rotated"

    def test_value_the_encryption_service_returns_unchanged_is_not_cached(self):
        with _encrypted_with(_encryption_service(available=False)):
            _resolve_integration(_encrypted_integration())
        with _encrypted_with(_encryption_service()):
            result = _resolve_integration(_encrypted_integration())

        assert result.credentials.api_key == "sk-integration"

    @pytest.mark.parametrize(
        ("row", "reason"),
        [(None, "not_found"), (_encrypted_integration(user_id="user-2"), "not_owned")],
        ids=["deleted", "reassigned"],
    )
    def test_cached_key_is_not_served_once_the_row_stops_qualifying(self, row, reason):
        with _encrypted_with(_encryption_service()):
            _resolve_integration(_encrypted_integration())

            assert _rejection_of(row).rejection == reason

    def test_cached_key_is_not_served_to_another_user(self):
        with _encrypted_with(_encryption_service()):
            _resolve_integration(_encrypted_integration())

            assert _rejection_of(_encrypted_integration(), user_id="user-2").rejection == "not_owned"

    def test_clearing_the_users_cache_drops_the_integration_key(self):
        from codemie.enterprise.litellm.credentials import clear_litellm_user_credentials_cache

        service = _encryption_service()
        with _encrypted_with(service):
            _resolve_integration(_encrypted_integration())
            clear_litellm_user_credentials_cache("user-1")
            _resolve_integration(_encrypted_integration())

        assert service.decrypt.call_count == 2

    def test_lookup_error_propagates(self):
        from codemie.enterprise.litellm.credentials import resolve_integration_credentials

        with (
            patch("codemie.rest_api.models.settings.Settings.get_by_id", side_effect=SQLAlchemyError("db down")),
            pytest.raises(SQLAlchemyError),
        ):
            resolve_integration_credentials(INTEGRATION_ID, user_id="user-1", project_name="project-a")


class TestClearLiteLLMUserCredentialsCache:
    """Test clear_litellm_user_credentials_cache() function."""

    @pytest.fixture(autouse=True)
    def _clean_caches(self):
        from codemie.enterprise.litellm.credentials import _user_credentials_cache
        from codemie.enterprise.litellm.model_assignments import clear_user_model_caches

        clear_user_model_caches()
        _user_credentials_cache.clear()
        yield
        clear_user_model_caches()
        _user_credentials_cache.clear()

    @staticmethod
    def _populate_model_caches(user_ids):
        from codemie.enterprise.litellm.model_assignments import get_cached_litellm_models, get_user_model_assignments

        service = MagicMock()
        service.get_available_models.return_value = [{"model_name": "azure/gpt-4"}]
        service.get_key_spending_info.return_value = {"models": ["azure/gpt-4"]}
        with patch("codemie.enterprise.litellm.dependencies.get_litellm_service_or_none", return_value=service):
            for user_id in user_ids:
                get_cached_litellm_models(user_id, f"sk-{user_id}")
                get_user_model_assignments(user_id, f"sk-{user_id}")

    def test_clears_models_and_assignments_for_specific_user_only(self):
        from codemie.enterprise.litellm import model_assignments
        from codemie.enterprise.litellm.credentials import clear_litellm_user_credentials_cache

        self._populate_model_caches(["user-123", "user-456"])

        clear_litellm_user_credentials_cache("user-123")

        assert [key[0] for key in model_assignments._models_cache] == ["user-456"]
        assert [key[0] for key in model_assignments._assignments_cache] == ["user-456"]

    def test_clears_all_caches_when_no_user_specified(self):
        from codemie.enterprise.litellm import model_assignments
        from codemie.enterprise.litellm.credentials import _user_credentials_cache, clear_litellm_user_credentials_cache

        self._populate_model_caches(["user-1", "user-2"])
        _user_credentials_cache[("user-1", "", "", "")] = object()

        clear_litellm_user_credentials_cache(None)

        assert len(model_assignments._models_cache) == 0
        assert len(model_assignments._assignments_cache) == 0
        assert len(_user_credentials_cache) == 0

    def test_clears_credentials_cache_for_specific_user(self):
        from codemie.enterprise.litellm.credentials import _user_credentials_cache, clear_litellm_user_credentials_cache

        _user_credentials_cache[("user-123", "", "", "")] = object()
        _user_credentials_cache[("user-456", "", "", "")] = object()

        clear_litellm_user_credentials_cache("user-123")

        assert ("user-123", "", "", "") not in _user_credentials_cache
        assert ("user-456", "", "", "") in _user_credentials_cache


class TestGetPersonalLiteLLMCredentials:
    """get_personal_litellm_credentials() shares runtime resolution and ignores project keys."""

    def test_returns_credentials_when_personal(self):
        from unittest.mock import MagicMock, patch

        from codemie.enterprise.litellm.credentials import get_personal_litellm_credentials

        resolved = MagicMock(is_personal=True)
        with patch(
            "codemie.enterprise.litellm.credentials.resolve_litellm_user_credentials", return_value=resolved
        ) as resolve:
            assert get_personal_litellm_credentials("u1") is resolved.credentials
        assert resolve.call_args.kwargs["project_name"] is None

    def test_returns_none_when_unresolved_or_not_personal(self):
        from unittest.mock import MagicMock, patch

        from codemie.enterprise.litellm.credentials import get_personal_litellm_credentials

        for resolved in (None, MagicMock(is_personal=False)):
            with patch(
                "codemie.enterprise.litellm.credentials.resolve_litellm_user_credentials", return_value=resolved
            ):
                assert get_personal_litellm_credentials("u1") is None

    def test_resolves_non_global_personal_key_for_requested_project(self):
        from unittest.mock import MagicMock, patch

        from codemie.enterprise.litellm.credentials import get_personal_litellm_credentials

        resolved = MagicMock(is_personal=True)
        with patch(
            "codemie.enterprise.litellm.credentials.resolve_litellm_user_credentials",
            side_effect=lambda *, project_name=None, **_kw: resolved if project_name == "p1" else None,
        ) as resolve:
            assert (
                get_personal_litellm_credentials("u1", user_applications=["p2"], project_name="p1")
                is resolved.credentials
            )
        resolve.assert_called_once_with(user_id="u1", username="u1", project_name="p1")

    def test_falls_back_to_user_applications_when_no_project_specified(self):
        from unittest.mock import MagicMock, patch

        from codemie.enterprise.litellm.credentials import get_personal_litellm_credentials

        resolved = MagicMock(is_personal=True)
        with patch(
            "codemie.enterprise.litellm.credentials.resolve_litellm_user_credentials",
            side_effect=lambda *, project_name=None, **_kw: resolved if project_name == "p1" else None,
        ) as resolve:
            assert get_personal_litellm_credentials("u1", user_applications=["p1"]) is resolved.credentials
        assert [c.kwargs["project_name"] for c in resolve.call_args_list] == [None, "p1"]

    def test_does_not_leak_other_project_key_when_project_specified(self):
        from unittest.mock import MagicMock, patch

        from codemie.enterprise.litellm.credentials import get_personal_litellm_credentials

        resolved = MagicMock(is_personal=True)
        with patch(
            "codemie.enterprise.litellm.credentials.resolve_litellm_user_credentials",
            side_effect=lambda *, project_name=None, **_kw: resolved if project_name == "p2" else None,
        ):
            assert get_personal_litellm_credentials("u1", user_applications=["p2"], project_name="p1") is None
