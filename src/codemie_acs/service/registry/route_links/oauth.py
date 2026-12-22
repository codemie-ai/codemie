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

from __future__ import annotations

from typing import Final

from codemie_acs.service.registry.entries import RouteLink
from codemie_acs.service.registry.route_links.shared import SETTING_USE, links, oauth_factory

_OAUTH_CONNECTION_MANAGE: Final = "oauth-connection.manage"
_PUBLIC_READ: Final = "public.read"

_MCP_AUTH_ENTRY: Final = (_OAUTH_CONNECTION_MANAGE, "mcp-catalog.manage", _PUBLIC_READ)
_MCP_AUTH_SIGN_IN: Final = ("public.sign-in", _PUBLIC_READ)

LINKS: Final[tuple[RouteLink, ...]] = (
    *oauth_factory("/v1/gitlab-oauth"),
    *oauth_factory("/v1/atlassian-oauth"),
    *links((_OAUTH_CONNECTION_MANAGE,), "POST /v1/confluence-oauth/initiate"),
    *links(
        (_OAUTH_CONNECTION_MANAGE, *SETTING_USE),
        "POST /v1/confluence-oauth/connect",
        "GET /v1/confluence-oauth/connection",
        "DELETE /v1/confluence-oauth/connection",
    ),
    *links(
        _MCP_AUTH_ENTRY,
        "POST /v1/mcp-auth/oauth2/initiate",
        "POST /v1/mcp-auth/saml/initiate",
        "GET /v1/mcp-auth/status",
    ),
    *links(
        _MCP_AUTH_SIGN_IN,
        "GET /v1/mcp-auth/oauth2/callback",
        "GET /v1/mcp-auth/oauth2/callback-page.js",
        "POST /v1/mcp-auth/oauth2/callback-diagnostics",
        "POST /v1/mcp-auth/saml/acs",
    ),
    *links((_PUBLIC_READ,), "GET /v1/mcp-auth/saml/metadata", "GET /oauth/client-metadata.json"),
)
