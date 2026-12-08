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

"""The built-in Apis, registered on the default registry when this package is first imported.

``registry.api_for`` imports this package lazily, so callers never import it themselves. The Api modules do not
import the registry; only this module does, which keeps the import graph free of cycles.
"""

from __future__ import annotations

from codemie_integrations.apis.github import GitHubApi
from codemie_integrations.apis.gitlab import GitLabApi
from codemie_integrations.apis.jira import JiraApi
from codemie_integrations.config import GithubConfig, GitlabConfig, JiraConfig
from codemie_integrations.registry import register

register(GithubConfig, GitHubApi)
register(GitlabConfig, GitLabApi)
register(JiraConfig, JiraApi)

__all__ = ["GitHubApi", "GitLabApi", "JiraApi"]
