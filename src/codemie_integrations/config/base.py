# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

"""Base model of every integration config, the credential types and the field helpers."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


def RequiredField(default="", **kwargs):  # noqa: N802 - public name kept for its many importers
    """
    Field that must be provided at runtime (lazy validation).

    This helper marks a field as required for tool execution, even though
    it has a default value to allow initialization with empty config.

    Args:
        default: Default value (typically "" for lazy validation pattern)
        **kwargs: Additional Field parameters

    Returns:
        Field: Pydantic Field with required_at_runtime metadata

    Example:
        url: str | None = RequiredField(
            description="Service URL",
            json_schema_extra={"placeholder": "https://example.com"}
        )
    """
    json_schema_extra = kwargs.get('json_schema_extra', {})
    json_schema_extra['required_at_runtime'] = True
    kwargs['json_schema_extra'] = json_schema_extra
    return Field(default=default, **kwargs)


class CredentialTypes(str, Enum):
    """
    Credential types for tool configurations.
    This enum defines all supported credential/authentication types for tools.
    """

    # User settings
    JIRA = "Jira"
    CONFLUENCE = "Confluence"
    GIT = "Git"
    SVN = "SVN"
    KUBERNETES = "Kubernetes"
    AWS = "AWS"
    GCP = "GCP"
    KEYCLOAK = "Keycloak"
    AZURE = "Azure"
    ELASTIC = "Elastic"
    OPEN_API = "OpenAPI"
    PLUGIN = "Plugin"
    FILE_SYSTEM = "FileSystem"
    SCHEDULER = "Scheduler"
    WEBHOOK = "Webhook"
    EMAIL = "Email"
    AZURE_DEVOPS = "AzureDevOps"
    SONAR = "Sonar"
    SQL = "SQL"
    TELEGRAM = "Telegram"
    ZEPHYR_SCALE = "ZephyrScale"
    _ZEPHYR_CLOUD = "ZephyrCloud"  # Deprecated
    XRAY = "Xray"
    SERVICENOW = "ServiceNow"
    REPORT_PORTAL = "ReportPortal"
    ENVIRONMENT_VARS = "MCP"
    AUTH_TOKEN = "AuthToken"  # noqa: S105 - not a credential
    A2A = "A2A"  # Assistant-to-Assistant integration
    LITE_LLM = "LiteLLM"
    SHAREPOINT = "SharePoint"
    XWIKI = "XWiki"
    GOOGLE_OAUTH = "GoogleOAuth"
    # EPMCDME-14586/14587: Jira/Confluence/GitLab OAuth are no longer standalone credential types.
    # They are folded into the existing Jira/Confluence/Git types, marked by auth_type=oauth in
    # credential_values. Existing rows are rewritten by the data migration; see
    # codemie.service.oauth.folded_credentials.

    # Project settings
    DIAL = "DIAL"
    MS_TEAMS = "MSTeams"
    MS_EXCHANGE = "MSExchange"


class FileConfigMixin(BaseModel):
    """Mixin for tool configs that support file operations."""

    input_files: list[Any] | None = Field(default=None, exclude=True)


class CodeMieToolConfig(BaseModel):
    """
    Base Pydantic class for CodeMie tool configuration.

    All tool configs should inherit from this class and define their credential_type.
    The credential_type field should be overridden in subclasses with frozen=True to prevent modification.
    """

    credential_type: CredentialTypes | None = Field(
        default=None, description="Credential type for this configuration", exclude=True, frozen=True
    )
