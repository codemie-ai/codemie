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

"""Allowed integrations for the gateway tests: a setting id and the core Api of a config URL (no secrets read)."""

from __future__ import annotations

from codemie.service.integration_gateway.callers import AllowedIntegration
from codemie.service.integration_gateway.urls import address_prefix
from codemie_integrations.apis.github import GitHubApi
from codemie_integrations.apis.gitlab import GitLabApi
from codemie_integrations.apis.jira import JiraApi
from codemie_integrations.config import GithubConfig, GitlabConfig, JiraConfig

_TOKEN = "test-" + "token"


def gitlab(setting_id: str, url: str, **kw) -> AllowedIntegration:
    return AllowedIntegration(setting_id, GitLabApi(GitlabConfig(url=url, token=_TOKEN)), **kw)


def github(setting_id: str, url: str, **kw) -> AllowedIntegration:
    return AllowedIntegration(setting_id, GitHubApi(GithubConfig(url=url, token=_TOKEN)), **kw)


def jira(setting_id: str, url: str, *, cloud: bool = False, **kw) -> AllowedIntegration:
    config = JiraConfig(url=url, token=_TOKEN, cloud=cloud, username="user@example.test" if cloud else None)
    return AllowedIntegration(setting_id, JiraApi(config), **kw)


def address(integration: AllowedIntegration) -> str:
    """The integration's primary address prefix, without the trailing slash."""
    upstream = integration.api.upstream()
    origin = upstream.primary
    host = f"[{origin.host}]" if ":" in origin.host else origin.host
    return address_prefix(origin.scheme, host, origin.effective_port, upstream.base_path)[:-1]
