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

from __future__ import annotations

from typing import Any, ClassVar

from pydantic import model_validator, Field

from codemie_integrations.config.base import (
    CodeMieToolConfig,
    CredentialTypes,
    FileConfigMixin,
)


class JiraConfig(CodeMieToolConfig, FileConfigMixin):
    TOOL_NAME: ClassVar[str] = "jira"
    # Customer defaults as data (field -> tool_defaults key); the backend applies them through build_config.
    CUSTOMER_DEFAULTS: ClassVar[dict[str, str]] = {"url": "url", "cloud": "cloud"}
    CUSTOMER_PLACEHOLDERS: ClassVar[dict[str, str]] = {"url": "url_placeholder"}

    credential_type: CredentialTypes = Field(default=CredentialTypes.JIRA, exclude=True, frozen=True)
    url: str = Field(
        default="",
        description="URL to your Jira instance, e.g. https://jira.example.com/ or https://jira.example.com/jira/",
        json_schema_extra={"placeholder": ""},
    )
    username: str | None = Field(
        default=None,
        description="Username/email for Jira (Required for Jira Cloud)",
        json_schema_extra={"placeholder": "user@example.com"},
    )
    token: str = Field(
        default="",
        description="Personal Access Token for authentication.",
        json_schema_extra={
            "placeholder": "Token/ApiKey",
            "sensitive": True,
            "help": "https://confluence.atlassian.com/enterprise/using-personal-access-tokens-1026032365.html",
        },
    )
    cloud: bool | None = Field(
        default=False,
        description="Is this a Jira Cloud instance? Toggle on if using Atlassian Cloud",
    )

    # OAuth 2.0 (Atlassian 3LO) — populated when this config is loaded from a Jira Settings row
    # marked auth_type=oauth. The tool consults the Jira OAuth token manager per request; fields here identify the
    # setting and the acting user, and carry the Atlassian cloud_id used to build the API base URL.
    auth_type: str = Field(default="pat", description="'pat' (default) or 'oauth' for Atlassian 3LO")
    integration_id: str = Field(default="", description="Setting row id — used to resolve OAuth tokens")
    acting_user_id: str = Field(
        default="", description="Codemie user id whose per-user OAuth token to use", exclude=True
    )
    cloud_id: str = Field(default="", description="Atlassian cloud id for https://api.atlassian.com/ex/jira/{cloud_id}")

    @model_validator(mode='before')
    def validate_config(cls, values: dict[str, Any]) -> dict[str, Any]:
        if "password" in values:
            values["token"] = values.pop("password")

        if "is_cloud" in values:
            # Special handling for creating model from UI. is_cloud field is passed and should be passed to cloud
            values["cloud"] = values.pop("is_cloud")

        return values
