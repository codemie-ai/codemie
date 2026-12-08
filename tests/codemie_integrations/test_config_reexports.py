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

"""The old config paths re-export the integration core's models: same objects, not copies."""

from codemie_integrations.config import base, github, gitlab, jira
from codemie_tools.base import models as tools_models
from codemie_tools.core.project_management.jira import models as jira_models
from codemie_tools.core.vcs.github import models as github_models
from codemie_tools.core.vcs.gitlab import models as gitlab_models


def test_base_models_are_the_core_objects():
    assert tools_models.CodeMieToolConfig is base.CodeMieToolConfig
    assert tools_models.CredentialTypes is base.CredentialTypes
    assert tools_models.RequiredField is base.RequiredField
    assert tools_models.FileConfigMixin is base.FileConfigMixin


def test_tool_configs_are_the_core_objects():
    assert gitlab_models.GitlabConfig is gitlab.GitlabConfig
    assert github_models.GithubConfig is github.GithubConfig
    assert jira_models.JiraConfig is jira.JiraConfig


def test_get_tool_default_stays_on_the_old_path():
    from codemie.configs.customer_config import customer_config

    assert tools_models.get_tool_default == customer_config.get_tool_default
