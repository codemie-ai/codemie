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

"""The settings the integration gateway never serves, decided once for every CodeMinions reader.

A resolved setting whose credential the releaser always refuses claims no gateway address: the sandbox caller kind
skips it, the save check and the session start leave it out of the address-conflict check, and the session gets no
git rewrite for it. Three such settings: a Jira 3LO setting (its API is the Atlassian API origin, not the config's), a
GitHub App setting (its token is minted per call from the app key) and a Jira Cloud setting without a username (Basic
needs one).
"""

from __future__ import annotations

from codemie_integrations.api import IntegrationApi
from codemie_integrations.apis.github import GitHubApi
from codemie_integrations.apis.jira import JiraApi
from codemie_integrations.values import Refusal

JIRA_OAUTH_REFUSAL = Refusal("jira oauth setting is not served through the gateway")
GITHUB_APP_REFUSAL = Refusal("github app setting is not served through the gateway")
JIRA_CLOUD_USERNAME_REFUSAL = Refusal("jira cloud setting without a username is not served through the gateway")


def gateway_refusal(api: IntegrationApi) -> Refusal | None:
    """The refusal of a resolved setting the gateway never serves, None for one it serves."""
    if isinstance(api, JiraApi):
        if api.oauth:
            return JIRA_OAUTH_REFUSAL
        if api.username_missing:
            return JIRA_CLOUD_USERNAME_REFUSAL
    if isinstance(api, GitHubApi) and api.github_app:
        return GITHUB_APP_REFUSAL
    return None
