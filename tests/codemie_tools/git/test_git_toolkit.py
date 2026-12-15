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

from unittest.mock import MagicMock

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.tools import ToolException

from codemie_tools.git.repo_scope import AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE, RepoWrapperPool
from codemie_tools.git.toolkit import GitToolkit
from codemie_tools.git.utils import TYPE_AZURE_DEVOPS, TYPE_BITBUCKET, TYPE_GITHUB, TYPE_GITLAB

PROVIDER_URLS = {
    TYPE_GITHUB: "https://github.com",
    TYPE_GITLAB: "https://gitlab.com",
    TYPE_BITBUCKET: "https://bitbucket.org",
}


@pytest.mark.parametrize(
    "domain_only_repo_link",
    [
        "https://github.com",
        "https://gitlab.com",
        "https://bitbucket.org",
        "https://dev.azure.com",
    ],
)
def test_git_integration_domain_only_repo_link(domain_only_repo_link):
    """Test that domain-only URLs return False."""
    configs = {
        "repo_type": TYPE_GITHUB,
        "repo_link": domain_only_repo_link,
    }

    result = GitToolkit.git_integration_healthcheck(configs)
    assert result[0] is False
    assert result[1] == "Testing the connection requires the full repository URL"


def _per_call_toolkit(provider):
    url = PROVIDER_URLS[provider]
    pool = RepoWrapperPool(provider, url, MagicMock(return_value={"token": "t", "url": url}))
    return GitToolkit.get_per_call_toolkit(
        configs={"token": "t", "url": url, "repo_link": url},
        repo_pool=pool,
        llm_model=FakeListChatModel(responses=[]),
    )


def test_get_per_call_toolkit_github_tools_are_repo_scoped():
    tools = _per_call_toolkit(TYPE_GITHUB).get_tools()
    assert tools
    for tool in tools:
        assert " " not in tool.name
        assert tool.args_schema.model_fields["repo_link"].is_required(), tool.name


def test_get_per_call_toolkit_gitlab_tools_are_repo_scoped():
    tools = _per_call_toolkit(TYPE_GITLAB).get_tools()
    assert tools
    for tool in tools:
        assert " " not in tool.name
        assert tool.args_schema.model_fields["repo_link"].is_required(), tool.name


def test_get_per_call_toolkit_bitbucket_tools_are_repo_scoped():
    tools = _per_call_toolkit(TYPE_BITBUCKET).get_tools()
    assert tools
    for tool in tools:
        assert " " not in tool.name
        assert tool.args_schema.model_fields["repo_link"].is_required(), tool.name


def test_get_per_call_toolkit_azure_devops_rejected():
    with pytest.raises(ToolException, match=AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE):
        GitToolkit.get_per_call_toolkit(
            configs={"repo_type": TYPE_AZURE_DEVOPS, "token": "t", "url": "https://dev.azure.com"},
            repo_pool=None,
            llm_model=None,
        )
