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

from typing import ClassVar

from pydantic import Field, PrivateAttr

from codemie_tools.base.models import (
    CodeMieToolConfig,
    CredentialTypes,
    FileConfigMixin,
    RequiredField,
    get_tool_default,
)


class SharePointConfig(CodeMieToolConfig, FileConfigMixin):
    TOOL_NAME: ClassVar[str] = "sharepoint"
    _delegated_user_id: str | None = PrivateAttr(default=None)

    def bind_delegated_user(self, user_id: str) -> None:
        self._delegated_user_id = user_id

    def has_delegated_user(self, user_id: str) -> bool:
        return self._delegated_user_id == user_id

    credential_type: CredentialTypes = Field(default=CredentialTypes.SHAREPOINT, exclude=True, frozen=True)
    url: str = RequiredField(
        title="URL",
        default=get_tool_default(TOOL_NAME, "url") or "",
        description="SharePoint tenant root URL",
        json_schema_extra={"placeholder": get_tool_default(TOOL_NAME, "url_placeholder") or ""},
    )
    auth_type: str = Field(
        default="app",
        description=(
            "Authentication type: 'app' for an Azure app registration, "
            "'oauth' for a delegated Sign in with Microsoft integration."
        ),
    )

    # Delegated ('oauth') credential. Set by the platform, which renews it when stale;
    # the refresh token and its expiry stay on the setting and never reach a tool.
    access_token: str = Field(
        default="", description="Delegated access token", json_schema_extra={"sensitive": True, "hidden": True}
    )

    # App ('app') credentials.
    tenant_id: str = RequiredField(
        title="Tenant ID",
        description="Azure AD tenant ID",
        json_schema_extra={"placeholder": "12345678-1234-1234-1234-123456789012"},
    )
    client_id: str = RequiredField(
        title="Client ID",
        description="Azure AD application (client) ID",
        json_schema_extra={"placeholder": "12345678-1234-1234-1234-123456789012"},
    )
    client_secret: str = RequiredField(
        title="Client secret",
        description="Azure AD application client secret",
        json_schema_extra={"placeholder": "client secret", "sensitive": True},
    )
