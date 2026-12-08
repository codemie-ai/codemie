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

"""Integration config models: pure pydantic, re-exported from their historical ``codemie_tools`` paths."""

from __future__ import annotations

from codemie_integrations.config.base import CodeMieToolConfig, CredentialTypes, FileConfigMixin, RequiredField
from codemie_integrations.config.github import GithubConfig
from codemie_integrations.config.gitlab import GitlabConfig
from codemie_integrations.config.jira import JiraConfig

__all__ = [
    "CodeMieToolConfig",
    "CredentialTypes",
    "FileConfigMixin",
    "GithubConfig",
    "GitlabConfig",
    "JiraConfig",
    "RequiredField",
]
