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

import copy
from typing import Any, Tuple

from pydantic import ValidationError

from codemie_tools.cloud.aws.models import AWSConfig
from codemie_tools.cloud.aws.tools import GenericAWSTool
from codemie_tools.cloud.azure.models import AzureConfig
from codemie_tools.cloud.azure.tools import GenericAzureTool
from codemie_tools.cloud.gcp.models import GCPConfig
from codemie_tools.cloud.gcp.tools import GenericGCPTool
from codemie_tools.cloud.kubernetes.models import KubernetesConfig
from codemie_tools.cloud.kubernetes.tools import GenericKubernetesTool
from codemie_tools.code.models import SonarConfig
from codemie_tools.code.sonar.tools import SonarTool
from codemie_tools.core.project_management.confluence.models import ConfluenceConfig
from codemie_tools.core.project_management.confluence.tools import GenericConfluenceTool
from codemie_tools.core.project_management.jira.models import JiraConfig
from codemie_tools.core.project_management.jira.tools import GenericJiraIssueTool
from codemie_tools.core.project_management.xwiki.models import XWikiConfig
from codemie_tools.core.project_management.xwiki.tools import ListWikisTool
from codemie_tools.ms_exchange.client_factory import get_client
from codemie_tools.ms_exchange.errors import ExchangeError, InternalError
from codemie_tools.ms_exchange.models import ExchangeToolConfig
from codemie_tools.sharepoint.models import SharePointConfig
from codemie_tools.sharepoint.tools import SharePointTool
from codemie_tools.git.toolkit import GitToolkit
from codemie_tools.itsm.servicenow.models import ServiceNowConfig
from codemie_tools.itsm.servicenow.tools import ServiceNowTableTool
from codemie_tools.notification.email.models import EmailToolConfig
from codemie_tools.notification.email.tools import EmailTool
from codemie_tools.qa.zephyr.models import ZephyrConfig
from codemie_tools.qa.zephyr.tools import ZephyrGenericTool
from codemie_tools.qa.xray.models import XrayConfig
from codemie_tools.qa.xray.tools import XrayGetTestsTool
from codemie_tools.report_portal.models import ReportPortalConfig
from codemie_tools.report_portal.tools import GetAllLaunchesTool
from codemie_tools.data_management.sql.models import SQLConfig
from codemie_tools.data_management.sql.tools import SQLTool

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import CodeRepoType
from codemie.rest_api.models.settings import CredentialValues, Settings, TestSettingRequest
from codemie_tools.base.models import CredentialTypes
from codemie.service.settings.settings import SettingsService
from codemie.service.settings.config_builder import build_config


ENDPOINT_CHANGED_DETAILS = "The endpoint was changed. Re-enter the credentials to test the new endpoint."
ENDPOINT_CHANGED_HELP = (
    "Enter the credentials again for the new endpoint, or test the setting without changing its endpoint."
)

ENDPOINT_KEYS: dict[CredentialTypes, tuple[str, ...]] = {
    CredentialTypes.JIRA: ("url",),
    CredentialTypes.CONFLUENCE: ("url",),
    CredentialTypes.KUBERNETES: ("url", "kubernetes_url"),
    CredentialTypes.ZEPHYR_SCALE: ("url",),
    CredentialTypes.XWIKI: ("url",),
    CredentialTypes.SONAR: ("url",),
    CredentialTypes.SERVICENOW: ("url",),
    CredentialTypes.REPORT_PORTAL: ("url",),
    CredentialTypes.GIT: ("url",),
    CredentialTypes.SHAREPOINT: ("url",),
    CredentialTypes.XRAY: ("base_url", "url"),
    CredentialTypes.EMAIL: ("url", "oauth_authority"),
    CredentialTypes.SQL: ("host", "url", "port"),
    CredentialTypes.MS_EXCHANGE: ("ews_url",),
    CredentialTypes.AWS: (),
    CredentialTypes.GCP: (),
    CredentialTypes.AZURE: (),
}

KEY_ALIASES: dict[CredentialTypes, dict[str, str]] = {
    CredentialTypes.KUBERNETES: {"kubernetes_url": "url", "kubernetes_token": "token"},
    CredentialTypes.XRAY: {"url": "base_url"},
    CredentialTypes.JIRA: {SettingsService.PASSWORD: SettingsService.TOKEN},
}


class SettingsTesterHandlerNotFound(Exception):
    pass


class SettingsTester(SettingsService):
    def __init__(self, request: TestSettingRequest):
        self.credential_type = request.credential_type

        supplied_values = self._filter_masked_values(request.credential_values)

        if request.setting_id:
            setting = Settings.get_by_id(request.setting_id)
            credential_values = copy.deepcopy(setting.credential_values)
            supplied_values = copy.deepcopy(supplied_values)
            if self._endpoint_changed(credential_values, supplied_values):
                self._ensure_secrets_resupplied(credential_values, supplied_values)
                credential_values = []
        else:
            credential_values = []

        credential_values = self._overwrite_credential_values(credential_values, supplied_values)
        credential_values = self._decrypt_fields(credential_values)

        self.credential_values = self._normalize_credential_values(credential_values)

    def test(self) -> Tuple[bool, str]:
        handler = self.handlers.get(self.credential_type)

        if not handler:
            raise SettingsTesterHandlerNotFound(f"Unsupported setting type: {self.credential_type}")

        return handler(self)

    @property
    def handlers(self):
        return {
            CredentialTypes.JIRA: SettingsTester._test_jira,
            CredentialTypes.CONFLUENCE: SettingsTester._test_confluence,
            CredentialTypes.KUBERNETES: SettingsTester._test_kubernetes,
            CredentialTypes.AWS: SettingsTester._test_aws,
            CredentialTypes.GCP: SettingsTester._test_gcp,
            CredentialTypes.AZURE: SettingsTester._test_azure,
            CredentialTypes.EMAIL: SettingsTester._test_email,
            CredentialTypes.ZEPHYR_SCALE: SettingsTester._test_zephyr,
            CredentialTypes.XRAY: SettingsTester._test_xray,
            CredentialTypes.SERVICENOW: SettingsTester._test_snow,
            CredentialTypes.GIT: SettingsTester._test_git,
            CredentialTypes.SONAR: SettingsTester._test_sonar,
            CredentialTypes.REPORT_PORTAL: SettingsTester._test_report_portal,
            CredentialTypes.SHAREPOINT: SettingsTester._test_sharepoint,
            CredentialTypes.XWIKI: SettingsTester._test_xwiki,
            CredentialTypes.SQL: SettingsTester._test_sql,
            CredentialTypes.MS_EXCHANGE: SettingsTester._test_ms_exchange,
        }

    def _test_ms_exchange(self) -> Tuple[bool, str]:
        # Fixed sentences only: provider text can carry tenant/client ids, URLs and accounts.
        try:
            config = ExchangeToolConfig(**self.credential_values)
        except ValidationError:
            return False, (
                "The Exchange connection settings are invalid. "
                "Check the required fields for the selected authentication type."
            )
        try:
            get_client(config).check_inbox()
        except ExchangeError as exc:
            return False, exc.MESSAGE
        except Exception:
            return False, InternalError.MESSAGE
        return True, "Connection and Inbox access verified."

    def _test_xwiki(self) -> Tuple[bool, str]:
        ok, message = ListWikisTool(config=build_config(XWikiConfig, self.credential_values)).healthcheck()
        if not ok:
            return ok, message
        # xWiki grants guest read by default and its REST API exposes no "current user"
        # resource, so a 200 here does not prove the password is correct. Say so.
        return True, (
            "xWiki instance reachable, credentials accepted. Note: xWiki grants guest read "
            "access by default, so this check cannot confirm the password is correct - the "
            "datasource health check reports the real page count for the space you connect."
        )

    def _test_snow(self) -> Tuple[bool, str]:
        return ServiceNowTableTool(config=build_config(ServiceNowConfig, self.credential_values)).healthcheck()

    def _test_sharepoint(self) -> Tuple[bool, str]:
        return SharePointTool(config=build_config(SharePointConfig, self.credential_values)).healthcheck()

    def _test_jira(self) -> Tuple[bool, str]:
        return GenericJiraIssueTool(config=build_config(JiraConfig, self.credential_values)).healthcheck()

    def _test_confluence(self) -> Tuple[bool, str]:
        return GenericConfluenceTool(config=build_config(ConfluenceConfig, self.credential_values)).healthcheck()

    def _test_kubernetes(self) -> Tuple[bool, str]:
        return GenericKubernetesTool(config=build_config(KubernetesConfig, self.credential_values)).healthcheck()

    def _test_aws(self) -> Tuple[bool, str]:
        return GenericAWSTool(config=build_config(AWSConfig, self.credential_values)).healthcheck()

    def _test_gcp(self) -> Tuple[bool, str]:
        return GenericGCPTool(config=build_config(GCPConfig, self.credential_values)).healthcheck()

    def _test_azure(self) -> Tuple[bool, str]:
        return GenericAzureTool(config=build_config(AzureConfig, self.credential_values)).healthcheck()

    def _test_email(self) -> Tuple[bool, str]:
        return EmailTool(config=build_config(EmailToolConfig, self.credential_values)).healthcheck()

    def _test_zephyr(self) -> Tuple[bool, str]:
        return ZephyrGenericTool(config=build_config(ZephyrConfig, self.credential_values)).healthcheck()

    def _test_xray(self) -> Tuple[bool, str]:
        return XrayGetTestsTool(config=build_config(XrayConfig, self.credential_values)).healthcheck()

    def _test_git(self) -> Tuple[bool, str]:
        default_branch = "main"
        repo_link = self.credential_values.get("url")
        credentials = self.credential_values
        repo_type = CodeRepoType.from_link(str(repo_link))
        if repo_type == CodeRepoType.UNKNOWN:
            repo_type = CodeRepoType.from_link_probing(str(repo_link))

        return GitToolkit.git_integration_healthcheck(
            configs={
                "base_branch": default_branch,
                "repo_type": repo_type.value,
                "repo_link": repo_link,
                "token": credentials.get("token"),
                "token_name": credentials.get("name"),
            }
        )

    def _test_sonar(self) -> Tuple[bool, str]:
        """Test Sonar integration using SonarTool instance."""
        return SonarTool(config=build_config(SonarConfig, self.credential_values)).healthcheck()

    def _test_report_portal(self) -> Tuple[bool, str]:
        return GetAllLaunchesTool(config=build_config(ReportPortalConfig, self.credential_values)).healthcheck()

    def _test_sql(self) -> Tuple[bool, str]:
        return SQLTool(config=build_config(SQLConfig, self.credential_values)).healthcheck()

    @staticmethod
    def _is_blank(value: Any) -> bool:
        return value is None or (isinstance(value, str) and not value.strip())

    @staticmethod
    def _canonical_endpoint(value: Any) -> str:
        return str(value).strip().rstrip("/")

    def _canonical_key(self, key: str) -> str:
        return KEY_ALIASES.get(self.credential_type, {}).get(key, key)

    def _endpoint_changed(self, stored: list[CredentialValues], supplied: list[CredentialValues]) -> bool:
        endpoint_keys = ENDPOINT_KEYS.get(self.credential_type, ())
        stored_endpoints: dict[str, set[str]] = {}
        for item in stored:
            if item.key in endpoint_keys and not self._is_blank(item.value):
                stored_endpoints.setdefault(self._canonical_key(item.key), set()).add(
                    self._canonical_endpoint(item.value)
                )
        for item in supplied:
            if item.key not in endpoint_keys:
                continue
            if self._is_blank(item.value):
                return True
            known = stored_endpoints.get(self._canonical_key(item.key), set())
            if self._canonical_endpoint(item.value) not in known:
                return True
        return False

    def _ensure_secrets_resupplied(self, stored: list[CredentialValues], supplied: list[CredentialValues]) -> None:
        supplied_keys = {self._canonical_key(item.key) for item in supplied if not self._is_blank(item.value)}
        for item in stored:
            canonical_key = self._canonical_key(item.key)
            is_secret_key = item.key in self.LIST_OF_SENSITIVE_FIELDS or canonical_key in self.LIST_OF_SENSITIVE_FIELDS
            if is_secret_key and not self._is_blank(item.value) and canonical_key not in supplied_keys:
                raise ExtendedHTTPException(
                    code=422,
                    message="Cannot test specified setting",
                    details=ENDPOINT_CHANGED_DETAILS,
                    help=ENDPOINT_CHANGED_HELP,
                )

    def _normalize_credential_values(self, credential_values: list) -> dict:
        """Normalize credential values to a dictionary"""
        return {item.key: item.value for item in credential_values}

    def _filter_masked_values(self, credential_values: list) -> list:
        """Filter *masked* values from the list of credential values"""
        filtered = filter(lambda item: item.value != self.MASKED_VALUE, credential_values)
        return list(filtered)

    def _overwrite_credential_values(self, credential_values: list, new_credential_values: list) -> dict:
        """Overwrite existing credential values with new ones"""
        for value in new_credential_values:
            try:
                existing_value = next(item for item in credential_values if item.key == value.key)
                existing_value.value = value.value
            except StopIteration:
                credential_values.append(value)

        return credential_values
