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

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, UTC
from typing import Any, List, Optional, Dict, Type, TypeVar, Union
from urllib.parse import urlparse
from uuid import uuid4

from codemie_tools.access_management.keycloak.models import KeycloakConfig
from codemie_tools.cloud.aws.models import AWSConfig
from codemie_tools.cloud.azure.models import AzureConfig
from codemie_tools.cloud.gcp.models import GCPConfig
from codemie_tools.cloud.kubernetes.models import KubernetesConfig
from codemie_tools.code.models import SonarConfig
from codemie_tools.core.project_management.confluence.models import ConfluenceConfig
from codemie_tools.core.project_management.jira.models import JiraConfig
from codemie_tools.core.project_management.xwiki.models import XWikiConfig
from codemie_tools.core.vcs.azure_devops_git.models import AzureDevOpsGitConfig
from codemie_tools.core.vcs.github.models import GithubConfig
from codemie_tools.core.vcs.gitlab.models import GitlabConfig
from codemie_tools.azure_devops.wiki.models import AzureDevOpsWikiConfig
from codemie_tools.azure_devops.work_item.models import AzureDevOpsWorkItemConfig
from codemie_tools.azure_devops.test_plan.models import AzureDevOpsTestPlanConfig
from codemie_tools.data_management.elastic.models import ElasticConfig
from codemie_tools.sharepoint.models import SharePointConfig
from codemie_tools.data_management.sql.models import SQLConfig
from codemie_tools.itsm.servicenow.models import ServiceNowConfig
from codemie_tools.notification.email.models import EmailToolConfig
from codemie_tools.notification.telegram.models import TelegramConfig
from codemie_tools.open_api.models import OpenApiConfig
from codemie_tools.qa.zephyr.models import ZephyrConfig
from codemie_tools.qa.xray.models import XrayConfig
from codemie_tools.report_portal.models import ReportPortalConfig
from codemie_tools.ms_exchange.models import ExchangeToolConfig
from sqlalchemy import ColumnElement, delete, func, update
from sqlalchemy.orm import attributes
from sqlmodel import Session, select

from codemie.configs import logger
from codemie.core.models import ToolConfig
from codemie.core.utils import get_url_domain, hash_string
from codemie.rest_api.security.user import User
from codemie.rest_api.models.settings import (
    UserSetting,
    ProjectSetting,
    SettingRequest,
    CredentialTypes,
    Credentials,
    AWSCredentials,
    SettingType,
    CredentialValues,
    PluginCredentials,
    Settings,
    DialCredentials,
    FileSystemConfig,
    AzureDevOpsCredentials,
    SharePointCredentials,
    SonarCredentials,
    SVNCredentials,
    AbilitySetting,
    LiteLLMCredentials,
    ALIAS_TERM,
    PROJECT_NAME_TERM,
)
from codemie.rest_api.utils.default_applications import ensure_application_exists
from codemie.service.oauth.folded_credentials import (
    OAUTH_PROVIDER_CONFLUENCE,
    OAUTH_PROVIDER_GITLAB,
    OAUTH_PROVIDER_JIRA,
    oauth_provider,
)
from codemie.service.settings.base_settings import BaseSettingsService, SearchFields
from codemie.service.settings.config_builder import build_config
from codemie.rest_api.security.user_context import get_current_user
from codemie.service.settings.settings_handler import build_settings_handlers
from codemie.service.settings.settings_util import user_can_access_setting

# Type variable for generic credential return types
T = TypeVar('T')

_require_invoking_user_access: ContextVar[bool] = ContextVar("require_invoking_user_access", default=False)


class SettingsService(BaseSettingsService):
    @staticmethod
    @contextmanager
    def require_invoking_user_access():
        """Within this scope a resolved setting is returned only if the invoking user may use it.

        Used for tools the assistant author did not choose: they resolve from the invoking user's and the
        project's settings, so a project credential must not reach a user who cannot access that project.
        Fails closed when no user is in context.
        """
        token = _require_invoking_user_access.set(True)
        try:
            yield
        finally:
            _require_invoking_user_access.reset(token)

    URL: str = "url"
    TOKEN: str = "token"
    NAME: str = "name"
    PROJECT: str = "project"
    REALM: str = "realm"
    CLIENT_ID: str = "client_id"
    CLIENT_SECRET: str = "client_secret"
    TENANT_ID: str = "tenant_id"
    ACTIVATE_COMMAND: str = "activate_command"
    ELASTIC_API_KEY_ID: str = "elastic_api_key_id"
    ELASTIC_API_KEY: str = "elastic_api_key"
    PLUGIN_KEY: str = "plugin_key"
    ROOT_DIRECTORY: str = "root_directory"
    USERNAME: str = "username"
    DIAL_API_KEY: str = "api_key"
    ORGANIZATION: str = "organization"
    SONAR_PROJECT_NAME: str = "sonar_project_name"
    DATABASE_NAME: str = "database_name"
    DATABASE_HOST: str = "host"
    DATABASE_PORT: str = "port"
    DATABASE_DIALECT: str = "dialect"
    DATABASE_INFLUXDB_BUCKET: str = "bucket"
    DATABASE_INFLUXDB_TOKEN: str = "token"
    DATABASE_INFLUXDB_VERIFY_SSL: str = "verify_ssl"
    DATABASE_INFLUXDB_ORG: str = "org"
    PASSWORD: str = "password"
    SECURE_HEADER_VALUE: str = "secure_header_value"
    WEBHOOK_ID: str = "webhook_id"
    XRAY_BASE_URL: str = "base_url"
    XRAY_CLIENT_ID: str = "client_id"
    XRAY_CLIENT_SECRET: str = "client_secret"
    XRAY_LIMIT: str = "limit"
    API_KEY = "api_key"
    ENV_VARS = "env_vars"
    INTERNAL_PREFIX = "__internal__"
    IDE_PREFIX = INTERNAL_PREFIX + "IDE_"
    IDE_PROJECT_NAME = IDE_PREFIX + "virtual"
    AUTH_VALUE = "auth_value"
    AUTH_TYPE = "auth_type"
    IS_CLOUD = "is_cloud"
    ENABLED = "enabled"
    ENFORCE_MEMBER_SPEND_LIMITS_ALIAS = "project_member_budget_tracking_enabled"
    PROJECT_BUDGET_ALIAS_PREFIX = "codemie:project:"

    LIST_OF_SENSITIVE_FIELDS: List[str] = [
        TOKEN,
        "kubernetes_token",
        "aws_secret_access_key",
        "aws_access_key_id",
        "aws_session_token",
        "gcp_api_key",
        "client_secret",
        "azure_client_secret",
        ELASTIC_API_KEY_ID,
        ELASTIC_API_KEY,
        DIAL_API_KEY,
        PLUGIN_KEY,
        "smtp_password",
        "oauth_client_secret",
        "openapi_api_key",
        PASSWORD,
        SECURE_HEADER_VALUE,
        "github_webhook_secret",
        "gitlab_webhook_token",
        ENV_VARS,
        AUTH_VALUE,
        "private_key",  # GitHub App private key
        "access_token",  # SharePoint OAuth delegated token
        "refresh_token",  # SharePoint OAuth refresh token
        "ssh_key",  # SVN SSH private key
        "ssh_passphrase",  # SVN SSH key passphrase
        "service_account_password",  # MS Exchange NTLM service account password
    ]

    # Define field mappings for each credential type
    ELASTIC_FIELDS = {URL: "url", ELASTIC_API_KEY_ID: "api_key_id", ELASTIC_API_KEY: "api_key"}
    PLUGIN_FIELDS = {PLUGIN_KEY: "plugin_key"}
    FILE_SYSTEM_FIELDS = {ROOT_DIRECTORY: "root_directory", ACTIVATE_COMMAND: "activate_command"}
    SONAR_FIELDS = {URL: "url", SONAR_PROJECT_NAME: "sonar_project_name", TOKEN: "token"}
    SQL_FIELDS = {
        URL: "host",
        DATABASE_PORT: "port",
        DATABASE_NAME: "database_name",
        USERNAME: "username",
        PASSWORD: "password",
        DATABASE_DIALECT: "dialect",
        DATABASE_INFLUXDB_TOKEN: "token",
        DATABASE_INFLUXDB_ORG: "org",
        DATABASE_INFLUXDB_BUCKET: "bucket",
        DATABASE_INFLUXDB_VERIFY_SSL: "verify_ssl",
    }
    ZEPHYR_FIELDS = {URL: "url", TOKEN: "token"}
    XRAY_FIELDS = {
        XRAY_BASE_URL: "base_url",
        XRAY_CLIENT_ID: "client_id",
        XRAY_CLIENT_SECRET: "client_secret",
        XRAY_LIMIT: "limit",
    }
    AZURE_DEVOPS_FIELDS = {URL: "base_url", PROJECT: "project", ORGANIZATION: "organization", TOKEN: "access_token"}
    SHAREPOINT_FIELDS = {
        URL: "url",
        TENANT_ID: "tenant_id",
        CLIENT_ID: "client_id",
        CLIENT_SECRET: "client_secret",
        AUTH_TYPE: "auth_type",
        "access_token": "access_token",
        "refresh_token": "refresh_token",
        "expires_at": "expires_at",
        USERNAME: "username",
    }
    DIAL_FIELDS = {"api_version": "api_version", "api_key": "api_key", "url": "url"}
    LITELLM_FIELDS = {"api_key": "api_key", "url": "url"}
    JIRA_FIELDS = {URL: "url", TOKEN: "token", USERNAME: "username", IS_CLOUD: "cloud"}
    GIT_FIELDS = {
        URL: "url",
        TOKEN: "token",
        NAME: "token_name",
        AUTH_TYPE: "auth_type",
        "app_id": "app_id",
        "private_key": "private_key",
        "installation_id": "installation_id",
    }
    SVN_FIELDS = {
        URL: "url",
        AUTH_TYPE: "auth_type",
        USERNAME: "username",
        PASSWORD: "password",
        "ssh_key": "ssh_key",
        "ssh_passphrase": "ssh_passphrase",
    }
    CONFLUENCE_FIELDS = {URL: "url", TOKEN: "token", USERNAME: "username", IS_CLOUD: "cloud"}

    XWIKI_FIELDS = {URL: "url", TOKEN: "token", USERNAME: "username"}

    __CREDENTIAL_CONFIG_TO_TYPE = {
        JiraConfig: CredentialTypes.JIRA,
        ConfluenceConfig: CredentialTypes.CONFLUENCE,
        XWikiConfig: CredentialTypes.XWIKI,
        KubernetesConfig: CredentialTypes.KUBERNETES,
        AWSConfig: CredentialTypes.AWS,
        AWSCredentials: CredentialTypes.AWS,
        GCPConfig: CredentialTypes.GCP,
        AzureConfig: CredentialTypes.AZURE,
        AzureDevOpsGitConfig: CredentialTypes.AZURE_DEVOPS,
        AzureDevOpsWikiConfig: CredentialTypes.AZURE_DEVOPS,
        AzureDevOpsWorkItemConfig: CredentialTypes.AZURE_DEVOPS,
        AzureDevOpsTestPlanConfig: CredentialTypes.AZURE_DEVOPS,
        GithubConfig: CredentialTypes.GIT,
        GitlabConfig: CredentialTypes.GIT,
        KeycloakConfig: CredentialTypes.KEYCLOAK,
        ServiceNowConfig: CredentialTypes.SERVICENOW,
        Credentials: CredentialTypes.GIT,
        SVNCredentials: CredentialTypes.SVN,
        TelegramConfig: CredentialTypes.TELEGRAM,
        EmailToolConfig: CredentialTypes.EMAIL,
        OpenApiConfig: CredentialTypes.OPEN_API,
        ReportPortalConfig: CredentialTypes.REPORT_PORTAL,
        ZephyrConfig: CredentialTypes.ZEPHYR_SCALE,
        XrayConfig: CredentialTypes.XRAY,
        ElasticConfig: CredentialTypes.ELASTIC,
        SQLConfig: CredentialTypes.SQL,
        SonarConfig: CredentialTypes.SONAR,
        SharePointConfig: CredentialTypes.SHAREPOINT,
        ExchangeToolConfig: CredentialTypes.MS_EXCHANGE,
    }

    @classmethod
    def get_all_settings(
        cls,
        settings_type: Optional[SettingType] = None,
        credential_type: Optional[CredentialTypes] = None,
    ):
        settings = Settings.get_all(setting_type=settings_type, credential_type=credential_type)

        return [
            cls.hide_sensitive_fields(
                data=setting, force_all=setting.credential_type == CredentialTypes.ENVIRONMENT_VARS
            )
            for setting in settings
        ]

    @classmethod
    def get_settings(
        cls,
        user_id: Optional[str] = None,
        project_names: Optional[str] | Optional[List[str]] = None,
        settings_type: Optional[SettingType] = None,
        credential_type: Optional[CredentialTypes] = None,
    ):
        if settings_type == SettingType.PROJECT:
            settings = Settings.get_by_project_names(project_names, credential_type=credential_type)
        else:
            settings = Settings.get_by_user_id(user_id, credential_type=credential_type)

        settings = [s for s in settings if not (s.alias and s.alias.startswith(cls.INTERNAL_PREFIX))]

        return [
            cls.hide_sensitive_fields(
                data=setting, force_all=setting.credential_type == CredentialTypes.ENVIRONMENT_VARS
            )
            for setting in settings
        ]

    @classmethod
    def get_setting_ability(
        cls,
        credential_id: str,
        settings_type: SettingType = SettingType.USER,
    ) -> AbilitySetting:
        setting = Settings.get_by_id(credential_id)
        if not setting:
            raise ValueError("Not found setting")

        setting = cls.hide_sensitive_fields(
            data=setting, force_all=setting.credential_type == CredentialTypes.ENVIRONMENT_VARS
        )

        return ProjectSetting(setting) if settings_type == SettingType.PROJECT else UserSetting(setting)

    @classmethod
    def is_budget_integration_hidden_from(cls, setting: Settings, user: User) -> bool:
        """Project budget LiteLLM keys are visible and manageable only by platform admins and maintainers."""
        return (
            not user.is_admin_or_maintainer
            and setting.setting_type == SettingType.PROJECT
            and setting.credential_type == CredentialTypes.LITE_LLM
            and (setting.alias or "").startswith(cls.PROJECT_BUDGET_ALIAS_PREFIX)
        )

    @classmethod
    def create_project_credentials_if_missing(
        cls,
        project_name: str,
        integration_alias: str,
        credential_type: CredentialTypes,
        credential_values: List[CredentialValues],
    ):
        """
        Pre-create missing settings (integrations) on a project level
        """
        existing_settings = cls.get_settings(
            project_names=[project_name], settings_type=SettingType.PROJECT, credential_type=credential_type
        )
        if any(s.alias == integration_alias for s in existing_settings):
            return

        sr = SettingRequest(
            project_name=project_name,
            alias=integration_alias,
            credential_type=credential_type,
            credential_values=credential_values,
        )
        cls.create_setting("system", sr, SettingType.PROJECT)

    @classmethod
    def upsert_project_setting(
        cls,
        *,
        project_name: str,
        alias: str,
        credential_type: CredentialTypes,
        credential_values: List[CredentialValues],
        is_global: bool = False,
    ) -> None:
        """Create or update a project-scoped setting by alias."""
        request = SettingRequest(
            project_name=project_name,
            alias=alias,
            credential_type=credential_type,
            credential_values=credential_values,
            is_global=is_global,
        )
        existing = Settings.get_by_fields(
            {
                ALIAS_TERM: alias,
                PROJECT_NAME_TERM: project_name,
                "credential_type": credential_type.value,
                "setting_type": SettingType.PROJECT.value,
            }
        )
        if existing:
            cls.update_settings(
                credential_id=existing.id,
                request=request,
                settings_type=SettingType.PROJECT,
            )
            return

        cls.create_setting(
            user_id="system",
            request=request,
            settings_type=SettingType.PROJECT,
        )

    @classmethod
    def create_setting(
        cls,
        user_id: str,
        request: SettingRequest,
        settings_type: Optional[SettingType] = None,
        user: Optional[User] = None,
    ):
        Settings.check_alias_unique(
            project_name=request.project_name, alias=request.alias, user_id=user_id, setting_type=settings_type
        )

        cls.check_webhook_unique(request)

        if request.credential_type == CredentialTypes.GOOGLE_OAUTH and request.oauth_state:
            from codemie.service.google_oauth.settings_service import GoogleOAuthSettingsService

            oauth_service = GoogleOAuthSettingsService()
            request.credential_values = oauth_service.populate_credentials_from_flow(request.oauth_state, user_id)

        if request.credential_type == CredentialTypes.SHAREPOINT:
            request.credential_values = cls._sharepoint_credential_values(request, user_id)
        # Per-user OAuth integrations keep only the shared app credentials on the setting row; the
        # creator's per-user tokens are written to enterprise TMS after the row exists (see below).
        cls._keep_only_oauth_app_credentials(request)

        prepared_creds = cls._prepare_cred_values(request.credential_type, request.credential_values)
        prepared_creds = cls._filter_empty_sensitive_fields(prepared_creds)

        # --- Set setting_hash for PLUGIN ---
        setting_hash = None
        if request.credential_type == CredentialTypes.PLUGIN:
            plugin_key_value = next((cred.value for cred in prepared_creds if cred.key == cls.PLUGIN_KEY), None)
            if plugin_key_value:
                setting_hash = hash_string(str(plugin_key_value))
        # -----------------------------------

        encrypted_creds = cls._encrypt_fields(
            prepared_creds, force_all=(request.credential_type == CredentialTypes.ENVIRONMENT_VARS)
        )

        if not settings_type:
            settings_type = SettingType.USER

        # Ensure Application exists for the project
        if request.project_name:
            ensure_application_exists(request.project_name)

        # Prepare created_by field from user object
        created_by = None
        if user:
            from codemie.core.models import CreatedByUser

            created_by = CreatedByUser(
                id=user.id,
                username=user.username,
                name=user.name,
            )

        new_user_setting = Settings(
            project_name=request.project_name,
            alias=request.alias,
            credential_type=request.credential_type,
            credential_values=encrypted_creds,
            user_id=user_id,
            created_by=created_by,
            setting_type=settings_type,
            is_global=request.is_global,
            setting_hash=setting_hash,  # Pass the hash here
        )

        saved = new_user_setting.save()

        # Per-user OAuth settings (GitLab / Jira / Confluence) are created with app credentials only;
        # the creator connects their own account afterward via the explicit OAuth connect flow, which
        # writes the per-user token to enterprise TMS. Setting creation no longer runs an OAuth flow.
        cls._clear_litellm_user_credentials_cache_if_needed(
            credential_type=request.credential_type,
            settings_type=settings_type,
            user_id=user_id,
        )
        return saved

    @classmethod
    def update_settings(
        cls,
        credential_id: str,
        request: SettingRequest,
        settings_type: Optional[SettingType] = None,
        user_id: Optional[str] = None,
    ):
        Settings.check_alias_unique(
            project_name=request.project_name,
            alias=request.alias,
            setting_id=credential_id,
            user_id=user_id,
            setting_type=settings_type,
        )

        cls.check_webhook_unique(request=request, setting_id=credential_id)

        user_setting = Settings.get_by_id(id_=credential_id)

        if request.credential_type == CredentialTypes.GOOGLE_OAUTH and request.oauth_state:
            from codemie.service.google_oauth.settings_service import GoogleOAuthSettingsService

            oauth_service = GoogleOAuthSettingsService()
            new_credentials = oauth_service.populate_credentials_from_flow(
                request.oauth_state,
                user_id or user_setting.user_id,
                existing_credentials=user_setting.credential_values,
            )

            # Revoke old credentials if email changed
            oauth_service.revoke_old_credentials_if_email_changed(
                user_id or user_setting.user_id,
                credential_id,
                user_setting.credential_values,
                new_credentials,
            )

            request.credential_values = new_credentials

        if request.credential_type == CredentialTypes.SHAREPOINT:
            request.credential_values = cls._sharepoint_credential_values(request, user_id or user_setting.user_id)
        # Keep only shared app credentials on the setting; per-user tokens are refreshed in
        # enterprise TMS after the update (see below) when a re-auth was performed.
        cls._keep_only_oauth_app_credentials(request)

        prepared_creds = cls._prepare_cred_values(request.credential_type, request.credential_values)

        prepared_creds = cls._filter_empty_sensitive_fields(prepared_creds)

        # Remove credentials that are no longer in the prepared credentials
        prepared_cred_keys = [cred.key for cred in prepared_creds]

        # For OAuth types, preserve app credentials even if not in the update request.
        cls._preserve_existing_credentials(request, user_setting, prepared_cred_keys)

        # Create a dictionary for existing credentials to quickly find and update keys
        existing_creds_dict = {cred.key: cred for cred in user_setting.credential_values}

        force_all = request.credential_type == CredentialTypes.ENVIRONMENT_VARS
        cls._apply_plugin_setting_hash(request, user_setting, prepared_creds)
        cls._handle_new_creds(existing_creds_dict, force_all, prepared_creds, user_setting)
        if settings_type == SettingType.PROJECT:
            user_setting.setting_type = SettingType.PROJECT
        else:
            user_setting.setting_type = SettingType.USER

        user_setting.alias = request.alias
        user_setting.is_global = request.is_global
        user_setting.update_date = datetime.now(UTC)
        user_setting.update()

        # Per-user OAuth re-authorization is no longer performed through the setting update path;
        # users (re)connect their own accounts via the explicit OAuth connect flow, which writes the
        # per-user token to enterprise TMS. Only app credentials are edited here.
        cls._clear_litellm_user_credentials_cache_if_needed(
            credential_type=request.credential_type,
            settings_type=user_setting.setting_type,
            user_id=user_id or user_setting.user_id,
        )

    @staticmethod
    def _cleanup_gitlab_oauth_tokens(setting_id: str) -> None:
        """Invalidate all user tokens for a GitLab OAuth integration in enterprise TMS."""
        from codemie.service.oauth.token_port import ToolOAuthTokenPort, map_tms_error_to_http

        try:
            ToolOAuthTokenPort.invalidate_by_integration(setting_id)
        except Exception as exc:
            raise map_tms_error_to_http("GitLab", exc)

    @staticmethod
    def _cleanup_jira_oauth_tokens(setting_id: str) -> None:
        """Invalidate all user tokens for a Jira OAuth integration in enterprise TMS."""
        from codemie.service.oauth.token_port import ToolOAuthTokenPort, map_tms_error_to_http

        try:
            ToolOAuthTokenPort.invalidate_by_integration(setting_id)
        except Exception as exc:
            raise map_tms_error_to_http("Jira", exc)

    @staticmethod
    def _cleanup_confluence_oauth_tokens(setting_id: str) -> None:
        """Invalidate all user tokens for a Confluence OAuth integration in enterprise TMS."""
        from codemie.service.oauth.token_port import ToolOAuthTokenPort, map_tms_error_to_http

        try:
            ToolOAuthTokenPort.invalidate_by_integration(setting_id)
        except Exception as exc:
            raise map_tms_error_to_http("Confluence", exc)

    @classmethod
    def delete_setting(cls, credential_id: str, user_id: Optional[str] = None) -> None:
        setting = Settings.get_by_id(id_=credential_id)

        if setting.credential_type == CredentialTypes.GOOGLE_OAUTH:
            try:
                from codemie.service.google_oauth.token_manager import GoogleOAuthTokenManager

                token_manager = GoogleOAuthTokenManager()
                token_manager.revoke_token(credential_id)
            except Exception as exc:
                logger.warning(f"Failed to revoke Google OAuth token for setting {credential_id}: {exc}")

        # EPMCDME-14586/14587: resolve the OAuth provider so folded OAuth settings (persisted under the
        # base Jira/Confluence/Git type with auth_type=oauth) clean up their per-user tokens too.
        oauth_provider = cls._oauth_provider(setting)
        if oauth_provider == OAUTH_PROVIDER_GITLAB:
            cls._cleanup_gitlab_oauth_tokens(credential_id)

        if oauth_provider == OAUTH_PROVIDER_JIRA:
            cls._cleanup_jira_oauth_tokens(credential_id)

        if oauth_provider == OAUTH_PROVIDER_CONFLUENCE:
            cls._cleanup_confluence_oauth_tokens(credential_id)

        Settings.delete_setting(credential_id)
        cls._clear_litellm_user_credentials_cache_if_needed(
            credential_type=setting.credential_type,
            settings_type=setting.setting_type,
            user_id=user_id or setting.user_id,
        )

    @staticmethod
    def _clear_litellm_user_credentials_cache_if_needed(
        *,
        credential_type: CredentialTypes,
        settings_type: SettingType,
        user_id: str | None,
    ) -> None:
        if credential_type != CredentialTypes.LITE_LLM or settings_type != SettingType.USER or not user_id:
            return

        from codemie.enterprise.litellm.credentials import clear_litellm_user_credentials_cache

        clear_litellm_user_credentials_cache(user_id)

    @classmethod
    def _apply_plugin_setting_hash(cls, request, user_setting, prepared_creds) -> None:
        if request.credential_type == CredentialTypes.PLUGIN:
            plugin_key_value = next((cred.value for cred in prepared_creds if cred.key == cls.PLUGIN_KEY), None)
            if plugin_key_value != cls.MASKED_VALUE:
                user_setting.setting_hash = hash_string(str(plugin_key_value))

    @classmethod
    def _handle_new_creds(cls, existing_creds_dict, force_all, prepared_creds, user_setting):
        for new_cred in prepared_creds:
            if new_cred.key in existing_creds_dict:
                if new_cred.value != cls.MASKED_VALUE:
                    existing_cred = existing_creds_dict[new_cred.key]
                    existing_cred.value = cls._encrypt_fields([new_cred], force_all=force_all)[0].value

                    # SQLModel tracks list structure changes but not modifications to existing objects within the list.
                    # When changing object properties (not references), we need to explicitly flag the change.
                    attributes.flag_modified(user_setting, 'credential_values')
            else:
                # Add new credentials that don't exist in the current settings
                if new_cred.value != cls.MASKED_VALUE:
                    encrypted_cred = cls._encrypt_fields([new_cred], force_all=force_all)[0]
                    user_setting.credential_values.append(encrypted_cred)

    # App-credential keys the admin enters in the GitLab OAuth integration form. They live on the
    # setting alongside the delegated tokens so the token manager can refresh without env config.
    GITLAB_OAUTH_APP_KEYS = ("client_id", "client_secret", "instance_url")
    # Jira (Atlassian Cloud) OAuth app-credential keys. No instance URL — Atlassian always
    # authorizes at auth.atlassian.com and the site is resolved per user via cloud_id.
    JIRA_OAUTH_APP_KEYS = ("client_id", "client_secret")
    CONFLUENCE_OAUTH_APP_KEYS = ("client_id", "client_secret")

    @classmethod
    def _prepare_cred_values(cls, cred_type: CredentialTypes, cred_values: List[CredentialValues]):
        for cred_pair in cred_values:
            if (
                cred_pair.key == cls.URL
                and cred_type in (CredentialTypes.GIT, CredentialTypes.SVN)
                and not cred_pair.value.endswith(".git")
            ):
                base_url = get_url_domain(cred_pair.value)
                cred_pair.value = base_url
        return cred_values

    @classmethod
    def _convert_to_appropriate_type(cls, value, field_type):
        """
        Convert a value to the appropriate type based on the field's type annotation.
        Handles typing.Optional types by extracting the inner type.

        Args:
            value: The value to convert
            field_type: The expected type for the field

        Returns:
            The converted value
        """

        # Check if field_type is an Optional type (from typing module)
        if hasattr(field_type, "__origin__") and field_type.__origin__ is Union:
            # Extract the actual type from Optional (which is Union[type, NoneType])
            types = field_type.__args__
            # Filter out NoneType
            actual_types = [t for t in types if t is not type(None)]
            if actual_types:
                # Use the first non-None type
                field_type = actual_types[0]

        # Handle boolean conversion
        if field_type is bool:
            if isinstance(value, str):
                return value.lower() in ('true', 'yes', '1', 'y')
            else:
                return bool(value)
        return value

    @classmethod
    def _extract_credential_value(cls, creds_source, key, attr, credential_class=None):
        """
        Extract a credential value from a source and convert it to the appropriate type.
        Handles typing.Optional fields by correctly processing the inner type.

        Args:
            creds_source: The source of credentials (settings object or dictionary)
            key: The key to look up in the source
            attr: The attribute name in the result object
            credential_class: Optional class to determine the expected type

        Returns:
            The extracted and converted value
        """
        # Get the value from the source
        if isinstance(creds_source, dict):
            value = creds_source.get(key, "")
        else:  # Assume it's a settings object
            value = creds_source.credential(key) if creds_source and creds_source.credential(key) else ""

        # Convert to appropriate type if credential_class is provided
        if credential_class and hasattr(credential_class, '__annotations__'):
            field_type = credential_class.__annotations__.get(attr, str)
            value = cls._convert_to_appropriate_type(value, field_type)

        return value

    @classmethod
    def _build_credential_result(cls, creds_source, required_fields, credential_class=None):
        """
        Build a credential result object from a source using the required fields.
        Properly handles Optional fields by only including non-None values in the result.

        Args:
            creds_source: The source of credentials (settings object or dictionary)
            required_fields: Dictionary mapping credential keys to attribute names
            credential_class: Optional class to instantiate

        Returns:
            An instance of credential_class or a dictionary with the extracted values
        """
        result = {}
        for key, attr in required_fields.items():
            value = cls._extract_credential_value(creds_source, key, attr, credential_class)
            # Only include non-None values in the result
            # This allows credential_class to use its default values for Optional fields
            if value is not None:
                result[attr] = value

        # Return as appropriate type
        if credential_class:
            return credential_class(**result)
        return result

    @classmethod
    def _handle_missing_config(
        cls,
        config_class: Type[T],
        user_id: str,
        credential_type: CredentialTypes,
    ) -> Optional[T]:
        """
        Handle missing configuration for specific tools.
        """
        from codemie.configs import config

        # Special handling for Elasticsearch: allow admins to use default config
        if credential_type == CredentialTypes.ELASTIC:
            if config.ELASTIC_URL:
                logger.info(f"Admin user '{user_id}': Using default Elasticsearch URL (no stored credentials found)")
                return ElasticConfig(url=config.ELASTIC_URL)
            else:
                logger.warning(
                    f"Admin user '{user_id}': Cannot provide default Elasticsearch config - "
                    f"config.ELASTIC_URL is not configured"
                )

        return None

    # --- Per-user OAuth (GitLab / Jira / Confluence) shared helpers ---------------------------

    @classmethod
    def _oauth_app_keys(cls, provider) -> Optional[list]:
        """Allowed shared-app credential keys for a per-user OAuth provider, else None."""
        return {
            OAUTH_PROVIDER_GITLAB: cls.GITLAB_OAUTH_APP_KEYS,
            OAUTH_PROVIDER_JIRA: cls.JIRA_OAUTH_APP_KEYS,
            OAUTH_PROVIDER_CONFLUENCE: cls.CONFLUENCE_OAUTH_APP_KEYS,
        }.get(provider)

    @classmethod
    def _keep_only_oauth_app_credentials(cls, request) -> None:
        """For a per-user OAuth integration, keep only the shared app credentials (plus the
        auth_type=oauth marker that folds it into the base type) on the Settings row; each member's
        tokens are written to enterprise TMS, not stored on the setting."""
        app_keys = cls._oauth_app_keys(cls._oauth_provider(request))
        if app_keys is not None:
            allowed = set(app_keys) | {cls.AUTH_TYPE}
            request.credential_values = [cred for cred in request.credential_values if cred.key in allowed]

    @classmethod
    def _oauth_settings_service(cls, obj):
        """Return the per-provider OAuth SettingsService class for a Setting/SettingRequest, or None.

        Google OAuth keeps its own standalone credential type; Jira/Confluence/GitLab OAuth are
        resolved from the folded base type + auth_type=oauth marker.
        """
        if obj.credential_type == CredentialTypes.GOOGLE_OAUTH:
            from codemie.service.google_oauth.settings_service import GoogleOAuthSettingsService

            return GoogleOAuthSettingsService
        provider = cls._oauth_provider(obj)
        if provider == OAUTH_PROVIDER_GITLAB:
            from codemie.service.gitlab_oauth.settings_service import GitLabOAuthSettingsService

            return GitLabOAuthSettingsService
        if provider == OAUTH_PROVIDER_JIRA:
            from codemie.service.jira_oauth.settings_service import JiraOAuthSettingsService

            return JiraOAuthSettingsService
        if provider == OAUTH_PROVIDER_CONFLUENCE:
            from codemie.service.confluence_oauth.settings_service import ConfluenceOAuthSettingsService

            return ConfluenceOAuthSettingsService
        return None

    @classmethod
    def _preserve_existing_credentials(cls, request, user_setting, prepared_cred_keys) -> None:
        """On update, keep existing OAuth app creds absent from the request; for non-OAuth
        types keep only the keys present in the prepared credentials."""
        service = cls._oauth_settings_service(request)
        if service is not None:
            preserved_keys = service.get_preserved_credential_keys(user_setting.credential_values, prepared_cred_keys)
        else:
            preserved_keys = prepared_cred_keys
        user_setting.credential_values = [cred for cred in user_setting.credential_values if cred.key in preserved_keys]

    # EPMCDME-14586/14587: OAuth is an authentication method within an existing integration type,
    # marked by auth_type=oauth in credential_values — Jira/Confluence OAuth persist under the base
    # Jira/Confluence type, GitLab OAuth under the shared Git type (only GitLab has OAuth on Git).
    # The fold logic and the OAUTH_PROVIDER_* constants are owned by
    # codemie.service.oauth.folded_credentials; reference them directly (imported at module scope).

    @classmethod
    def _oauth_provider(cls, obj) -> Optional[str]:
        """Resolve the per-user OAuth provider for a persisted Setting or a SettingRequest, or None
        for non-OAuth (PAT). Delegates to the shared folded-credentials resolver."""
        return oauth_provider(obj)

    @classmethod
    def _inject_oauth_config_values(cls, setting, user_id: str = None) -> dict:
        """Normalise a Setting into config-constructor kwargs, injecting OAuth-specific fields.

        All per-user OAuth settings are marked auth_type=oauth and carry integration_id (so the tool
        resolves the per-user token via its token manager) and acting_user_id. GitLab mirrors
        instance_url onto url; Jira/Confluence reach the Atlassian gateway with cloud=True (the tool
        overrides the URL to https://api.atlassian.com/ex/{jira|confluence}/{cloud_id} per request).
        """
        values = setting.normalize_values()
        provider = cls._oauth_provider(setting)
        if provider is None:
            return values
        values.setdefault("auth_type", "oauth")
        values["integration_id"] = setting.id
        values["acting_user_id"] = user_id or ""
        if provider == OAUTH_PROVIDER_GITLAB:
            if not values.get("url") and values.get("instance_url"):
                values["url"] = values["instance_url"]
        else:
            values["cloud"] = True
        return values

    @classmethod
    def _find_setting(
        cls,
        credential_type,
        project_name,
        user_id,
        assistant_id,
        integration_id,
        repo_link=None,
        *,
        tool_name: str | None = None,
    ):
        """Retrieve a single Setting by credential type / project / owner, optionally matched to a
        git repo link. Returns the Setting or None."""
        search_fields_dict = {
            SearchFields.CREDENTIAL_TYPE: credential_type,
            SearchFields.PROJECT_NAME: project_name,
        }
        if user_id:
            search_fields_dict[SearchFields.USER_ID] = user_id
        else:  # No user_id => resolve the project-scoped setting.
            search_fields_dict[SearchFields.SETTING_TYPE] = SettingType.PROJECT.value

        if repo_link:  # Handle git credentials
            search_fields_dict[SearchFields.CREDENTIAL_VALUES_KEY] = cls.URL
            search_fields_dict[SearchFields.CREDENTIAL_VALUES_VALUE] = repo_link
            logger.debug(f"Retrieve git creds for {repo_link}. Search fields: {search_fields_dict}")
        return cls.retrieve_setting(search_fields_dict, assistant_id, integration_id, tool_name=tool_name)

    @classmethod
    def _find_oauth_setting(
        cls, base_type, project_name, user_id, assistant_id, integration_id, *, tool_name: str | None = None
    ):
        """Retrieve a folded per-user OAuth setting: the base credential type (Jira/Confluence/Git)
        carrying an auth_type=oauth credential value. OAuth settings are not repo-scoped, so no
        repo_link is applied."""
        search_fields_dict = {
            SearchFields.CREDENTIAL_TYPE: base_type,
            SearchFields.PROJECT_NAME: project_name,
            SearchFields.CREDENTIAL_VALUES_KEY: cls.AUTH_TYPE,
            SearchFields.CREDENTIAL_VALUES_VALUE: "oauth",
        }
        if user_id:
            search_fields_dict[SearchFields.USER_ID] = user_id
        else:  # No user_id => resolve the project-scoped setting.
            search_fields_dict[SearchFields.SETTING_TYPE] = SettingType.PROJECT.value
        return cls.retrieve_setting(search_fields_dict, assistant_id, integration_id, tool_name=tool_name)

    # EPMCDME-14586/14587: base credential type an OAuth-capable tool config folds into. GitLab OAuth
    # reuses the shared Git type; only GitLab has OAuth on Git (GitHub has none).
    _OAUTH_BASE_TYPE_BY_CONFIG = {
        GitlabConfig: CredentialTypes.GIT,
        JiraConfig: CredentialTypes.JIRA,
        ConfluenceConfig: CredentialTypes.CONFLUENCE,
    }

    # EPMCDME-14587: OAuth provider a tool config is allowed to resolve. A config absent here expects no
    # OAuth (e.g. GithubConfig shares the Git type with GitLab but has no OAuth of its own). The
    # _lookup_setting guard rejects any OAuth-marked row whose provider is not the one the config
    # expects, so a future GitHub OAuth is a one-line map entry rather than another special case.
    _EXPECTED_OAUTH_PROVIDER_BY_CONFIG = {
        GitlabConfig: OAUTH_PROVIDER_GITLAB,
        JiraConfig: OAUTH_PROVIDER_JIRA,
        ConfluenceConfig: OAUTH_PROVIDER_CONFLUENCE,
    }

    @classmethod
    def _lookup_setting(  # noqa: PLR0913  # mirrors the _find_setting lookup keys; bundling them would obscure the call sites
        cls,
        config_class,
        credential_type,
        user_id,
        project_name,
        assistant_id,
        integration_id,
        repo_link,
        *,
        tool_name: str | None = None,
    ):
        """Prefer an OAuth-backed setting over a (possibly empty/stale) PAT one for the same provider.

        OAuth is folded into the base credential type (Jira/Confluence, or the shared Git type for
        GitLab) and marked auth_type=oauth. Preference order: folded OAuth setting, then the base-type
        PAT setting. Because GIT is shared across GitHub/GitLab, a GitHub lookup must never resolve an
        OAuth-marked (GitLab) Git setting — that would misroute GitHub calls to GitLab credentials.
        """
        setting = None
        # 1. Prefer a folded OAuth setting (base type + auth_type=oauth).
        oauth_base_type = cls._OAUTH_BASE_TYPE_BY_CONFIG.get(config_class)
        if oauth_base_type is not None:
            setting = cls._find_oauth_setting(
                oauth_base_type, project_name, user_id, assistant_id, integration_id, tool_name=tool_name
            )
        # 2. Base type (PAT). Only accept an OAuth-marked row whose provider is the one this config
        #    expects; e.g. a GitHub config (no expected provider) never resolves a GitLab-OAuth Git row.
        if not setting:
            setting = cls._find_setting(
                credential_type,
                project_name,
                user_id,
                assistant_id,
                integration_id,
                repo_link,
                tool_name=tool_name,
            )
            if setting is not None:
                found_provider = cls._oauth_provider(setting)
                expected_provider = cls._EXPECTED_OAUTH_PROVIDER_BY_CONFIG.get(config_class)
                if found_provider is not None and found_provider != expected_provider:
                    setting = None
        return setting

    @classmethod
    def _find_setting_by_repo_root(
        cls,
        credential_type,
        project_name,
        user_id,
        assistant_id,
        integration_id,
        repo_link,
        *,
        tool_name: str | None = None,
    ):
        """Second-chance git lookup by the repo's root domain when the full link found nothing."""
        if not (repo_link and repo_link.count("/") > 2):
            return None
        return cls._find_setting(
            credential_type,
            project_name,
            user_id,
            assistant_id,
            integration_id,
            get_url_domain(repo_link),
            tool_name=tool_name,
        )

    @classmethod
    def get_config[T](  # noqa: PLR0913  # public API with many established call sites; changing the signature is out of scope
        cls,
        config_class: Type[T],
        user_id: str = None,
        project_name: str = None,
        assistant_id: Optional[str] = None,
        integration_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
        is_admin: bool = False,
        tool_name: str | None = None,
        **kwargs,
    ):
        credential_type = cls.__CREDENTIAL_CONFIG_TO_TYPE.get(config_class)
        if not credential_type:
            raise ValueError(
                f"ConfigClass is not supported. "
                f"Class: {config_class}, "
                f"Supported types: {list(cls.__CREDENTIAL_CONFIG_TO_TYPE.keys())}"
            )

        # Use tool_config if provided: explicit creds short-circuit; an integration_id narrows lookup.
        if tool_config and tool_config.tool_creds:
            return build_config(config_class, tool_config.tool_creds)
        if tool_config and tool_config.integration_id:
            integration_id = tool_config.integration_id

        repo_link = kwargs.get("repo_link")
        setting = cls._lookup_setting(
            config_class,
            credential_type,
            user_id,
            project_name,
            assistant_id,
            integration_id,
            repo_link,
            tool_name=tool_name,
        )
        if not setting:
            if is_admin:
                return cls._handle_missing_config(
                    config_class=config_class,
                    user_id=user_id,
                    credential_type=credential_type,
                )
            setting = cls._find_setting_by_repo_root(
                credential_type,
                project_name,
                user_id,
                assistant_id,
                integration_id,
                repo_link,
                tool_name=tool_name,
            )
            if not setting:
                return None

        config = build_config(config_class, cls._inject_oauth_config_values(setting, user_id=user_id))
        cls._refresh_sharepoint_config(setting, config, user_id)
        return config

    @classmethod
    def _refresh_sharepoint_config(cls, setting: Settings, config: Any, user_id: str | None) -> None:
        if setting.credential_type != CredentialTypes.SHAREPOINT:
            return

        from codemie.service.sharepoint_pkce_service import get_valid_access_token

        access_token = get_valid_access_token(setting)
        if not access_token:
            return
        config.access_token = access_token
        if isinstance(config, SharePointConfig) and cls._is_personal_setting(setting, user_id):
            config.bind_delegated_user(user_id)

    @staticmethod
    def _is_personal_setting(setting: Settings, user_id: str | None) -> bool:
        return bool(user_id) and setting.user_id == user_id and setting.setting_type == SettingType.USER

    @classmethod
    def get_credentials(
        cls,
        credential_type: CredentialTypes,
        user_id: str = None,
        project_name: str = None,
        assistant_id: Optional[str] = None,
        integration_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
        required_fields: Dict[str, str] = None,
        credential_class: Optional[Type[T]] = None,
        special_handling: Optional[callable] = None,
    ) -> Union[Dict[str, Any], T]:
        """
        Generic method to retrieve credentials of any type.

        Args:
            credential_type: Type of credentials to retrieve
            user_id: User ID
            project_name: Project name
            assistant_id: Optional assistant ID
            integration_id: Optional setting ID
            tool_config: Optional tool configuration
            required_fields: Dictionary mapping credential keys to attribute names in the result object
            credential_class: Class to instantiate with the retrieved credentials
            special_handling: Optional function for special handling of credentials

        Returns:
            An instance of credential_class with the retrieved credentials, or a dictionary if no class is provided
        """
        # Use tool_config if provided
        if tool_config:
            if tool_config.tool_creds:
                # If direct credentials are provided in tool_creds, use them
                return cls._build_credential_result(tool_config.tool_creds, required_fields, credential_class)
            elif tool_config.integration_id:
                # If integration_id is provided, use it to look up credentials
                integration_id = tool_config.integration_id

        # Otherwise retrieve from settings
        search_fields = {
            SearchFields.CREDENTIAL_TYPE: credential_type,
            SearchFields.PROJECT_NAME: project_name,
        }
        if user_id:
            search_fields[SearchFields.USER_ID] = user_id
        else:  # If user_id is not provided, means getting project setting type
            search_fields[SearchFields.SETTING_TYPE] = SettingType.PROJECT.value

        setting = cls.retrieve_setting(search_fields, assistant_id, integration_id)

        if not setting:
            return None
        # Apply special handling if provided
        if special_handling and setting:
            return special_handling(setting, required_fields, credential_class)

        # Extract credentials using the helper method
        return cls._build_credential_result(setting, required_fields, credential_class)

    @classmethod
    def get_dial_creds(cls, project_name: str) -> Optional[DialCredentials]:
        """
        Retrieves DIAL credentials for a project.

        Args:
            project_name: The name of the project
            user_id: The user ID

        Returns:
            LiteLLMCredentials object if credentials exist, None otherwise
        """
        # We use a dummy user_id here since DIAL credentials are project-level settings
        return cls.get_credentials(
            credential_type=CredentialTypes.DIAL,
            project_name=project_name,
            required_fields=cls.DIAL_FIELDS,
            credential_class=DialCredentials,
        )

    @classmethod
    def get_litellm_creds(cls, project_name: str, user_id: str) -> Optional[LiteLLMCredentials]:
        """
        Retrieves LiteLLM credentials for a user/project.

        Args:
            project_name: The name of the project

        Returns:
            LiteLLMCredentials object if credentials exist, None otherwise
        """
        return cls.get_credentials(
            credential_type=CredentialTypes.LITE_LLM,
            project_name=project_name,
            user_id=user_id,
            required_fields=cls.LITELLM_FIELDS,
            credential_class=LiteLLMCredentials,
        )

    @classmethod
    def get_project_litellm_creds_by_alias(cls, project_name: str, alias: str) -> Optional[LiteLLMCredentials]:
        """Retrieve project-scoped LiteLLM credentials by integration alias."""
        if not project_name or not alias:
            return None

        setting = cls.retrieve_setting(
            {
                SearchFields.ALIAS: alias,
                SearchFields.PROJECT_NAME: project_name,
                SearchFields.CREDENTIAL_TYPE: CredentialTypes.LITE_LLM,
                SearchFields.SETTING_TYPE: SettingType.PROJECT.value,
            }
        )
        if not setting:
            return None

        return cls._build_credential_result(setting, cls.LITELLM_FIELDS, LiteLLMCredentials)

    @classmethod
    def get_enforce_member_spend_limits(cls, project_name: str) -> bool:
        """Return whether individual member spend limit enforcement is enabled for the project."""
        if not project_name:
            return False

        setting = cls.retrieve_setting(
            {
                SearchFields.ALIAS: cls.ENFORCE_MEMBER_SPEND_LIMITS_ALIAS,
                SearchFields.PROJECT_NAME: project_name,
                SearchFields.CREDENTIAL_TYPE: CredentialTypes.ENVIRONMENT_VARS,
                SearchFields.SETTING_TYPE: SettingType.PROJECT.value,
            }
        )
        if not setting:
            return False

        enabled = setting.normalize_values().get(cls.ENABLED)
        return str(enabled).lower() == "true"

    @classmethod
    def get_projects_enforcing_member_spend_limits(cls, project_names: list[str]) -> set[str]:
        """Return the subset of projects with member spend limit enforcement enabled, in one query."""
        if not project_names:
            return set()

        settings = Settings.get_by_project_names(project_names, credential_type=CredentialTypes.ENVIRONMENT_VARS)
        enforced: set[str] = set()
        for setting in settings:
            if setting.alias != cls.ENFORCE_MEMBER_SPEND_LIMITS_ALIAS:
                continue
            cls._decrypt_credentials(setting)
            if str(setting.normalize_values().get(cls.ENABLED)).lower() == "true":
                enforced.add(setting.project_name)
        return enforced

    @classmethod
    def _member_spend_limit_filters(cls, project_name: str) -> tuple[ColumnElement[bool], ...]:
        return (
            Settings.alias == cls.ENFORCE_MEMBER_SPEND_LIMITS_ALIAS,
            Settings.project_name == project_name,
            Settings.credential_type == CredentialTypes.ENVIRONMENT_VARS,
            Settings.setting_type == SettingType.PROJECT,
        )

    @classmethod
    def count_member_spend_limit_settings(cls, session: Session, project_name: str) -> int:
        """Count the stored member spend enforcement flags of the project."""
        statement = select(func.count(Settings.id)).where(*cls._member_spend_limit_filters(project_name))
        return session.exec(statement).one()

    @classmethod
    def rename_member_spend_limit_setting(cls, session: Session, old_name: str, new_name: str) -> None:
        """Move the member spend enforcement flag to the new project name in the caller's transaction.

        Replaces a leftover flag stored under the new name; without a flag to move, the leftover stays.
        """
        if old_name == new_name or not cls.count_member_spend_limit_settings(session, old_name):
            return
        session.execute(delete(Settings).where(*cls._member_spend_limit_filters(new_name)))
        session.execute(
            update(Settings).where(*cls._member_spend_limit_filters(old_name)).values(project_name=new_name)
        )

    @classmethod
    def set_enforce_member_spend_limits(cls, session: Session, project_name: str, enabled: bool) -> None:
        """Save the project-wide member spend enforcement flag in the caller's transaction (not committed here)."""
        if not project_name:
            return

        now = datetime.now()
        setting = session.exec(select(Settings).where(*cls._member_spend_limit_filters(project_name))).first()
        if setting is None:
            setting = Settings(
                id=str(uuid4()),
                date=now,
                project_name=project_name,
                alias=cls.ENFORCE_MEMBER_SPEND_LIMITS_ALIAS,
                credential_type=CredentialTypes.ENVIRONMENT_VARS,
                user_id="system",
                setting_type=SettingType.PROJECT,
                is_global=False,
            )
        setting.credential_values = cls._encrypt_fields(
            [CredentialValues(key=cls.ENABLED, value=str(enabled).lower())], force_all=True
        )
        setting.update_date = now
        session.add(setting)

    @classmethod
    def upsert_project_litellm_creds_by_alias(cls, project_name: str, alias: str, api_key: str) -> None:
        """Store project-scoped LiteLLM credentials as an encrypted project integration."""
        if not project_name or not alias or not api_key:
            return

        cls.upsert_project_setting(
            project_name=project_name,
            alias=alias,
            credential_type=CredentialTypes.LITE_LLM,
            credential_values=[
                CredentialValues(key=cls.API_KEY, value=api_key),
            ],
        )

    @classmethod
    def delete_project_litellm_creds_by_alias(cls, project_name: str, alias: str) -> None:
        """Delete project-scoped LiteLLM credentials by integration alias."""
        if not project_name or not alias:
            return

        setting = Settings.get_by_fields(
            {
                ALIAS_TERM: alias,
                PROJECT_NAME_TERM: project_name,
                "credential_type": CredentialTypes.LITE_LLM.value,
                "setting_type": SettingType.PROJECT.value,
            }
        )
        if setting:
            Settings.delete_setting(setting.id)

    @classmethod
    def _extract_api_keys_from_settings(
        cls,
        settings: list[Settings],
        seen_ids: set[str],
    ) -> list[str]:
        """
        Extract API keys from settings with deduplication.

        Args:
            settings: List of Settings objects to process
            seen_ids: Set of already processed setting IDs (modified in-place)

        Returns:
            List of decrypted API keys
        """

        api_keys = []

        for setting in settings:
            if setting.id in seen_ids:
                continue
            seen_ids.add(setting.id)

            # Decrypt and extract credentials
            cls._decrypt_credentials(setting)
            cred = cls._build_credential_result(setting, cls.LITELLM_FIELDS, LiteLLMCredentials)

            if cred and cred.api_key:
                api_keys.append(cred.api_key)
            else:
                logger.warning(f"No API key found in setting {setting.id}")

        return api_keys

    @classmethod
    def get_user_litellm_settings_with_metadata(cls, user_id: str, project_names: list[str]) -> dict[str, list[dict]]:
        """
        Get all LiteLLM settings with metadata for a user, grouped by type.

        Retrieves LiteLLM credentials from both USER and PROJECT settings
        and returns metadata including api_key, alias, and project_name.

        Args:
            user_id: User ID
            project_names: List of all projects user has access to

        Returns:
            Dictionary with settings metadata grouped by type:
            {
                "user_keys": [
                    {"api_key": "sk-...", "alias": "my-key", "project_name": "ProjectA"},
                    ...
                ],
                "project_keys": [...]
            }
        """
        logger.debug(f"User {user_id} requesting litellm settings with metadata from Settings")

        seen_ids = set()

        def extract_settings_metadata(settings: list[Settings], seen: set[str]) -> list[dict]:
            """Extract api_key, alias, and project_name from settings."""
            result = []
            for setting in settings:
                if setting.id in seen:
                    continue
                seen.add(setting.id)

                # Decrypt and extract credentials
                cls._decrypt_credentials(setting)
                cred = cls._build_credential_result(setting, cls.LITELLM_FIELDS, LiteLLMCredentials)

                if cred and cred.api_key:
                    result.append(
                        {
                            "api_key": cred.api_key,
                            "alias": setting.alias,
                            "project_name": setting.project_name,
                        }
                    )
                else:
                    logger.warning(f"No API key found in setting {setting.id}")

            return result

        # 1. Get USER-scoped settings
        user_settings = Settings.get_by_user_id(user_id, CredentialTypes.LITE_LLM)
        user_keys_metadata = extract_settings_metadata(user_settings, seen_ids)

        # 2. Get PROJECT-scoped settings
        project_settings = Settings.get_by_project_names(project_names, CredentialTypes.LITE_LLM)
        project_keys_metadata = extract_settings_metadata(project_settings, seen_ids)

        return {
            "user_keys": user_keys_metadata,
            "project_keys": project_keys_metadata,
        }

    @classmethod
    def get_user_litellm_api_keys(cls, user_id: str, project_names: list[str]) -> dict[str, list[str]]:
        """
        Get all LiteLLM API keys for a user, grouped by type.

        Retrieves LiteLLM credentials from both USER and PROJECT settings
        across all projects the user has access to, and extracts the API keys
        grouped by their setting type.

        Args:
            user_id: User ID
            project_names: List of all projects user has access to

        Returns:
            Dictionary with keys grouped by type:
            {
                "user_keys": ["key1", "key2", ...],
                "project_keys": ["key3", "key4", ...]
            }
        """
        metadata = cls.get_user_litellm_settings_with_metadata(user_id, project_names)
        return {
            "user_keys": [s["api_key"] for s in metadata["user_keys"]],
            "project_keys": [s["api_key"] for s in metadata["project_keys"]],
        }

    @classmethod
    def get_ide_setting_alias(cls, ide_installation_id: str):
        return f'{cls.IDE_PREFIX}{ide_installation_id}'

    @classmethod
    def get_ide_settings(cls, user_id: str, ide_installation_id: str):
        alias = cls.get_ide_setting_alias(ide_installation_id)
        search_fields = {
            SearchFields.SETTING_TYPE: SettingType.USER.value,
            SearchFields.USER_ID: user_id,
            SearchFields.CREDENTIAL_TYPE: CredentialTypes.PLUGIN,
            SearchFields.PROJECT_NAME: cls.IDE_PROJECT_NAME,
            SearchFields.ALIAS: alias,
        }
        setting = cls.retrieve_setting(search_fields)
        if (
            setting
            and setting.alias == alias
            and setting.project_name == cls.IDE_PROJECT_NAME
            and setting.user_id == user_id
        ):
            return setting

        return None

    @classmethod
    def upsert_ide_settings(cls, user_id: str, ide_installation_id: str, plugin_key: str):
        plugin_setting = cls.get_ide_settings(user_id=user_id, ide_installation_id=ide_installation_id)
        credential_values = cls._encrypt_fields(
            [
                CredentialValues(key=SettingsService.PLUGIN_KEY, value=plugin_key),
                CredentialValues(key="url", value="AutoGenerated"),
            ]
        )

        if plugin_setting:
            plugin_setting.credential_values = credential_values
        else:
            plugin_setting = Settings(
                project_name=cls.IDE_PROJECT_NAME,
                alias=cls.get_ide_setting_alias(ide_installation_id=ide_installation_id),
                credential_type=CredentialTypes.PLUGIN,
                credential_values=credential_values,
                user_id=user_id,
                setting_type=SettingType.USER.value,
            )
        plugin_setting.setting_hash = hash_string(plugin_key)

        plugin_setting.save(refresh=True)

    @classmethod
    def get_jira_creds(
        cls,
        user_id: str,
        project_name: str = None,
        assistant_id: Optional[str] = None,
        setting_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
    ) -> JiraConfig:
        return cls.get_config(
            config_class=JiraConfig,
            user_id=user_id,
            project_name=project_name,
            assistant_id=assistant_id,
            integration_id=setting_id,
            tool_config=tool_config,
        )

    @classmethod
    def get_confluence_creds(
        cls,
        user_id: str,
        project_name: str,
        assistant_id: Optional[str] = None,
        setting_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
    ) -> ConfluenceConfig:
        return cls.get_config(
            config_class=ConfluenceConfig,
            user_id=user_id,
            project_name=project_name,
            assistant_id=assistant_id,
            integration_id=setting_id,
            tool_config=tool_config,
        )

    @classmethod
    def get_xwiki_creds(
        cls,
        user_id: str,
        project_name: str,
        assistant_id: Optional[str] = None,
        setting_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
    ) -> Optional[XWikiConfig]:
        return cls.get_config(
            config_class=XWikiConfig,
            user_id=user_id,
            project_name=project_name,
            assistant_id=assistant_id,
            integration_id=setting_id,
            tool_config=tool_config,
        )

    @classmethod
    def get_git_creds(
        cls,
        user_id: str,
        project_name: str,
        repo_link: Optional[str],
        assistant_id: Optional[str] = None,
        setting_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
    ) -> Credentials:
        config = cls.get_config(
            config_class=Credentials,
            user_id=user_id,
            project_name=project_name,
            assistant_id=assistant_id,
            integration_id=setting_id,
            tool_config=tool_config,
            repo_link=repo_link,
        )
        # For GitLab repos, prefer a GitLab OAuth setting when PAT credentials are absent or empty.
        # Cloning uses the resulting access_token as the password with username "oauth2" — GitLab's
        # supported OAuth-over-HTTPS convention.
        if repo_link and (not config or not getattr(config, "token", None)):
            oauth_creds = cls._try_gitlab_oauth_creds(
                user_id=user_id,
                project_name=project_name,
                assistant_id=assistant_id,
                setting_id=setting_id,
                repo_link=repo_link,
            )
            if oauth_creds is not None:
                return oauth_creds
        if not config:
            config = Credentials(url="", token="", token_name="", auth_type="pat")
        return config

    @classmethod
    def _try_gitlab_oauth_creds(
        cls,
        user_id: str,
        project_name: Optional[str],
        assistant_id: Optional[str],
        setting_id: Optional[str],
        repo_link: str,
    ) -> Optional[Credentials]:
        """Return git Credentials backed by a GitLab OAuth setting, or None.

        Only triggers when repo_link is a GitLab URL. The token is obtained via
        GitLabOAuthTokenManager so it is auto-refreshed if within the expiry buffer.
        """
        from codemie.core.models import CodeRepoType

        try:
            if CodeRepoType.from_link(repo_link) != CodeRepoType.GITLAB:
                return None
        except ValueError:
            return None

        search_fields = {
            SearchFields.CREDENTIAL_TYPE: CredentialTypes.GIT,
            SearchFields.PROJECT_NAME: project_name,
            SearchFields.USER_ID: user_id,
            SearchFields.CREDENTIAL_VALUES_KEY: cls.AUTH_TYPE,
            SearchFields.CREDENTIAL_VALUES_VALUE: "oauth",
        }
        setting = cls.retrieve_setting(search_fields, assistant_id, setting_id)
        if not setting or cls._oauth_provider(setting) != OAUTH_PROVIDER_GITLAB:
            return None

        from codemie.service.gitlab_oauth.token_manager import GitLabOAuthTokenManager

        try:
            access_token = GitLabOAuthTokenManager().get_valid_access_token(setting.id, user_id)
        except Exception as exc:
            logger.warning(f"GitLab OAuth: unable to obtain access token for git clone (setting {setting.id}): {exc}")
            return None

        return Credentials(url=repo_link, token=access_token, token_name="oauth2", auth_type="oauth")

    @classmethod
    def get_svn_creds(
        cls,
        user_id: str,
        project_name: str,
        repo_link: Optional[str],
        setting_id: Optional[str] = None,
    ) -> SVNCredentials:
        config = cls.get_config(
            config_class=SVNCredentials,
            user_id=user_id,
            project_name=project_name,
            integration_id=setting_id,
            repo_link=repo_link,
        )
        if not config:
            config = SVNCredentials(url="")
        return config

    @classmethod
    def get_kubernetes_creds(
        cls,
        user_id: str,
        project_name: str = None,
        assistant_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
    ) -> Credentials:
        return cls.get_credentials(
            credential_type=CredentialTypes.KUBERNETES,
            user_id=user_id,
            project_name=project_name,
            assistant_id=assistant_id,
            tool_config=tool_config,
            required_fields=cls.KUBERNETES_FIELDS,
            credential_class=Credentials,
        )

    @classmethod
    def get_azure_devops_creds(
        cls,
        user_id: str,
        project_name: str = None,
        assistant_id: Optional[str] = None,
        creds: Optional[Credentials] = None,
        indexed_repo: Optional[Any] = None,
        tool_config: Optional[ToolConfig] = None,
        setting_id: Optional[str] = None,
    ) -> AzureDevOpsCredentials:
        """
        Retrieve the Azure DevOps credentials for a given user and project.
        This method is designed to handle both standard and git-specific integrations.
        For git tools, additional parameters `creds` and `indexed_repo` are used to gather
        Git integration credentials for Azure DevOps as the retrieve_setting returns setting object with empty values.

        Parameters:
            user_id (str): The ID of the user whose credentials are being retrieved.
            project_name (str, optional): The name of the project. Defaults to None.
            assistant_id (str, optional): The ID of the assistant. Defaults to None.
            creds (Credentials, optional):
              The credentials object containing default values for git integration. Defaults to None.
            indexed_repo (Any, optional):
              The indexed repository object, used to extract project and organization names for git tools integration.
              Defaults to None.

        Returns:
            AzureDevOpsCredentials: An object containing the Azure DevOps credentials including
            base_url, project, organization, and access_token.

        Notes:
            - For standard integrations, `user_id`, `project_name`, and `assistant_id` are used to retrieve
             the Azure DevOps credentials from the settings.
            - For git tools integration, if the retrieved setting has empty values, `creds` and `indexed_repo`
             are used to fill in the missing information.
            - The `retrieve_setting` object is expected to contain real Azure DevOps credentials values for standard
              integrations.
        """

        def extract_project_and_org_names(indexed_repo):
            if not indexed_repo:
                return "", ""
            parsed_url = urlparse(indexed_repo.link)
            path_parts = parsed_url.path.strip('/').split('/')
            return (path_parts[1] if len(path_parts) > 1 else "", path_parts[0] if len(path_parts) > 0 else "")

        search_fields = {
            SearchFields.USER_ID: user_id,
            SearchFields.CREDENTIAL_TYPE: CredentialTypes.AZURE_DEVOPS,
            SearchFields.PROJECT_NAME: project_name,
        }

        project_name, organization_name = extract_project_and_org_names(indexed_repo)
        setting = cls.retrieve_setting(search_fields, assistant_id, setting_id)

        def get_credential(attr: str, default: str) -> str:
            return setting.credential(attr) if setting and setting.credential(attr) else default

        base_url = get_credential(cls.URL, creds.url if creds else "")
        project = get_credential(cls.PROJECT, project_name)
        organization = get_credential(cls.ORGANIZATION, organization_name)
        token = get_credential(cls.TOKEN, creds.token if creds else "")

        return AzureDevOpsCredentials(base_url=base_url, project=project, organization=organization, access_token=token)

    @classmethod
    def get_elastic_creds(
        cls,
        user_id: str,
        project_name: str = None,
        assistant_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
    ) -> ElasticConfig:
        search_fields = {
            SearchFields.USER_ID: user_id,
            SearchFields.CREDENTIAL_TYPE: CredentialTypes.ELASTIC,
            SearchFields.PROJECT_NAME: project_name,
        }
        setting = cls.retrieve_setting(search_fields, assistant_id)
        url = setting.credential(cls.URL) if setting and setting.credential(cls.URL) else ""
        if setting and setting.credential(cls.ELASTIC_API_KEY_ID) and setting.credential(cls.ELASTIC_API_KEY):
            return ElasticConfig(
                url=url, api_key=(setting.credential(cls.ELASTIC_API_KEY_ID), setting.credential(cls.ELASTIC_API_KEY))
            )
        else:
            return ElasticConfig(url=url)

    @classmethod
    def get_aws_creds(
        cls,
        user_id: Optional[str] = None,
        project_name: Optional[str] = None,
        assistant_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
        integration_id: Optional[str] = None,
    ) -> AWSCredentials:
        return cls.get_config(
            config_class=AWSCredentials,
            user_id=user_id,
            project_name=project_name,
            assistant_id=assistant_id,
            integration_id=integration_id,
            tool_config=tool_config,
        )

    @classmethod
    def get_plugin_creds(
        cls,
        user_id: str,
        project_name: str = None,
        assistant_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
    ) -> PluginCredentials:
        return cls.get_credentials(
            credential_type=CredentialTypes.PLUGIN,
            user_id=user_id,
            project_name=project_name,
            assistant_id=assistant_id,
            tool_config=tool_config,
            required_fields=cls.PLUGIN_FIELDS,
            credential_class=PluginCredentials,
        )

    @classmethod
    def get_file_system_config(
        cls,
        user_id: str,
        project_name: str = None,
        assistant_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
    ) -> FileSystemConfig:
        return cls.get_credentials(
            credential_type=CredentialTypes.FILE_SYSTEM,
            user_id=user_id,
            project_name=project_name,
            assistant_id=assistant_id,
            tool_config=tool_config,
            required_fields=cls.FILE_SYSTEM_FIELDS,
            credential_class=FileSystemConfig,
        )

    @classmethod
    def get_sonar_creds(
        cls,
        user_id: str,
        project_name: str = None,
        assistant_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
    ) -> SonarCredentials:
        return cls.get_credentials(
            credential_type=CredentialTypes.SONAR,
            user_id=user_id,
            project_name=project_name,
            assistant_id=assistant_id,
            tool_config=tool_config,
            required_fields=cls.SONAR_FIELDS,
            credential_class=SonarCredentials,
        )

    @classmethod
    def get_sql_creds(
        cls,
        user_id: str,
        project_name: str = None,
        assistant_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
    ) -> SQLConfig:
        return cls.get_credentials(
            credential_type=CredentialTypes.SQL,
            user_id=user_id,
            project_name=project_name,
            assistant_id=assistant_id,
            tool_config=tool_config,
            required_fields=cls.SQL_FIELDS,
            credential_class=SQLConfig,
        )

    @classmethod
    def get_zephyr_creds(
        cls,
        user_id: str,
        project_name: str = None,
        assistant_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
    ) -> ZephyrConfig:
        return cls.get_credentials(
            credential_type=CredentialTypes.ZEPHYR_SCALE,
            user_id=user_id,
            project_name=project_name,
            assistant_id=assistant_id,
            tool_config=tool_config,
            required_fields=cls.ZEPHYR_FIELDS,
            credential_class=ZephyrConfig,
        )

    @classmethod
    def get_xray_creds(
        cls,
        user_id: str,
        project_name: str = None,
        assistant_id: Optional[str] = None,
        setting_id: Optional[str] = None,
        tool_config: Optional[ToolConfig] = None,
    ) -> XrayConfig:
        return cls.get_config(
            config_class=XrayConfig,
            user_id=user_id,
            project_name=project_name,
            assistant_id=assistant_id,
            integration_id=setting_id,
            tool_config=tool_config,
        )

    @classmethod
    def get_sharepoint_creds(
        cls,
        user_id: str,
        project_name: str = None,
        assistant_id: Optional[str] = None,
        setting_id: Optional[str] = None,
    ) -> SharePointCredentials:
        search_fields = {
            SearchFields.USER_ID: user_id,
            SearchFields.CREDENTIAL_TYPE: CredentialTypes.SHAREPOINT,
            SearchFields.PROJECT_NAME: project_name,
        }

        setting = cls.retrieve_setting(search_fields, assistant_id, setting_id)

        if not setting:
            raise ValueError(f"SharePoint credentials not found for user {user_id}")

        def _get(key: str) -> str:
            val = setting.credential(key) if setting else None
            return val if val else ""

        auth_type = _get("auth_type") or "app"
        expires_at_raw = _get("expires_at")
        try:
            expires_at = int(expires_at_raw) if expires_at_raw else 0
        except (ValueError, TypeError):
            expires_at = 0

        return SharePointCredentials(
            auth_type=auth_type,
            tenant_id=_get(cls.TENANT_ID),
            client_id=_get(cls.CLIENT_ID),
            client_secret=_get(cls.CLIENT_SECRET),
            access_token=_get("access_token"),
            refresh_token=_get("refresh_token"),
            expires_at=expires_at,
            username=_get(cls.USERNAME),
        )

    # Written by the delegated sign-in; meaningless once an integration uses app auth.
    SHAREPOINT_DELEGATED_KEYS = ("access_token", "refresh_token", "expires_at", "username")

    @classmethod
    def _drop_sharepoint_delegated_credentials(cls, request) -> List[CredentialValues]:
        """Strip delegated tokens from a SharePoint setting that is saved as app auth.

        The mirror of `_sharepoint_oauth_credentials`: switching to an app registration
        must not leave a usable sign-in behind, or the tool would keep acting as the
        previously signed-in user instead of as the configured application.
        """
        values = request.credential_values or []
        if next((cred.value for cred in values if cred.key == "auth_type"), "app") != "app":
            return values
        return [cred for cred in values if cred.key not in cls.SHAREPOINT_DELEGATED_KEYS]

    @classmethod
    def _sharepoint_credential_values(cls, request, user_id: str) -> List[CredentialValues]:
        """Pick the credential values a SharePoint setting is saved with.

        An `oauth_state` means the user just completed a sign-in, so the tokens come from
        that flow. Anything else is an app-registration save, which must not keep a
        previous sign-in behind or the tool would still act as that user.
        """
        if request.oauth_state:
            return cls._sharepoint_oauth_credentials(request, user_id)
        return cls._drop_sharepoint_delegated_credentials(request)

    @classmethod
    def _sharepoint_oauth_credentials(cls, request, user_id: str) -> List[CredentialValues]:
        """Merge delegated sign-in tokens into the submitted SharePoint credential values.

        App-auth fields are dropped on purpose: a delegated integration must not keep stale
        tenant/client/secret values, or it would be ambiguous which identity the tool acts as.
        Non-auth values the user typed (notably `url`) are preserved.
        """
        from codemie.service.sharepoint_pkce_service import SharePointPKCEService

        oauth_values = SharePointPKCEService().populate_credentials_from_flow(request.oauth_state, user_id)
        replaced_keys = {cred.key for cred in oauth_values}
        app_auth_keys = {cls.TENANT_ID, cls.CLIENT_ID, cls.CLIENT_SECRET}

        preserved = [
            cred
            for cred in (request.credential_values or [])
            if cred.key not in replaced_keys and cred.key not in app_auth_keys
        ]
        return preserved + oauth_values

    @classmethod
    def update_sharepoint_oauth_tokens(
        cls,
        setting_id: str,
        access_token: str,
        refresh_token: str,
        expires_at: int,
    ) -> None:
        """Persist refreshed OAuth tokens back to the stored SharePoint setting."""
        setting = Settings.get_by_id(id_=setting_id)
        if not setting:
            logger.error(f"Cannot update SharePoint OAuth tokens: setting {setting_id} not found")
            return

        updates = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": str(expires_at),
        }
        existing_dict = {cred.key: cred for cred in setting.credential_values}
        for key, value in updates.items():
            if key in existing_dict:
                existing_dict[key].value = cls._encrypt_fields([CredentialValues(key=key, value=value)])[0].value
                attributes.flag_modified(setting, "credential_values")
            else:
                encrypted = cls._encrypt_fields([CredentialValues(key=key, value=value)])[0]
                setting.credential_values.append(encrypted)

        setting.update()

    @classmethod
    def get_a2a_creds(cls, user_id: str, project_name: str = None, integration_id: str = None) -> Dict[str, str]:
        """
        Retrieves A2A (Assistant-to-Assistant) credentials for the specified user and project.

        Args:
            user_id: The user ID to retrieve credentials for
            project_name: Optional project name to filter credentials
            integration_id: Optional integration id to get credentials for

        Returns:
            Dictionary containing authentication information for A2A integration
        """
        search_fields = {
            SearchFields.USER_ID: user_id,
            SearchFields.CREDENTIAL_TYPE: CredentialTypes.A2A,
            SearchFields.PROJECT_NAME: project_name,
        }
        setting = cls.retrieve_setting(search_fields=search_fields, setting_id=integration_id)

        # helper to safely get credential values
        def get_cred(key: str, default: Optional[str] = ""):
            return setting.credential(key) if setting else default

        # Get authentication type (bearer, basic, apikey)
        auth_type = setting.credential("auth_type") if setting else ""

        # Get credentials based on auth type
        if auth_type == "basic":
            return {
                "auth_type": auth_type,
                "username": get_cred("username"),
                "password": get_cred("password"),
            }
        if auth_type == "apikey":
            return {
                "auth_type": auth_type,
                "auth_value": get_cred("auth_value"),
                "header_name": get_cred("header_name"),
            }
        if auth_type == "aws_signature":
            creds = {
                "auth_type": auth_type,
                "aws_access_key_id": get_cred("aws_access_key_id"),
                "aws_secret_access_key": get_cred("aws_secret_access_key"),
                "aws_region": get_cred("aws_region"),
                "aws_service_name": get_cred("aws_service_name"),
            }
            aws_session_token = get_cred("aws_session_token", None)
            if aws_session_token:
                creds["aws_session_token"] = aws_session_token
            return creds
        # bearer token is the default
        return {
            "auth_type": "bearer",
            "auth_value": get_cred("auth_value"),
        }

    @classmethod
    def retrieve_setting(
        cls, search_fields, assistant_id: str = None, setting_id: str = None, *, tool_name: str | None = None
    ):
        """
        Invoke setting search chain
        Args:
            search_fields: Dictionary containing search parameters
            assistant_id: Optional assistant identifier
            setting_id: Optional setting identifier
            tool_name: Optional name of the tool asking (e.g. "github" / "gitlab"); handed to the handler chain

        Returns:
            Settings object or None if no matching settings found
        """
        settings = build_settings_handlers().handle(
            search_fields=search_fields,
            assistant_id=assistant_id,
            setting_id=setting_id,
            tool_name=tool_name,
        )

        if settings and _require_invoking_user_access.get() and not cls._invoking_user_can_use(settings):
            return None

        cls._decrypt_credentials(settings)
        return settings

    @staticmethod
    def _invoking_user_can_use(setting) -> bool:
        user = get_current_user()
        if not user:
            logger.warning("No current user in context while an access check is required; skipping the setting")
            return False
        # marketplace=True: the setting's own project must be reachable by the user, whatever the assistant's project
        return user_can_access_setting(setting, user, None, marketplace=True)

    @classmethod
    def _decrypt_credentials(cls, settings):
        # Decrypt credentials if settings found
        if settings and settings.credential_values:
            try:
                creds = cls._decrypt_fields(
                    settings.credential_values, force_all=settings.credential_type == CredentialTypes.ENVIRONMENT_VARS
                )
                settings.credential_values = creds
            except Exception as e:
                logger.error(f"Failed to decrypt credentials: {str(e)}")

    @classmethod
    def check_webhook_unique(cls, request: SettingRequest, setting_id: Optional[str] = None):
        if request.credential_type != CredentialTypes.WEBHOOK:
            return

        webhook_id = next(
            (webhook.value for webhook in request.credential_values if webhook.key == cls.WEBHOOK_ID), None
        )
        if not webhook_id:
            raise ValueError("Webhook ID must be provided.")
        Settings.check_webhook_id_unique(webhook_id=webhook_id, setting_id=setting_id)
