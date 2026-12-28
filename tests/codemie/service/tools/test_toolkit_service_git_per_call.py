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

"""Git tools without a Code data source: registered from the Git integration pinned on the toolkit.

Ported from EPMCDME-14345_git-toolkit-repo-direct-settings's
tests/codemie/service/tools/test_toolkit_service_git_per_call.py, dropping every host-routed /
host-lookup case (that mode, EPMCDME-15248, is out of scope here): with no integration selected on
the Git toolkit, no Git tools are registered and main's existing warning fires instead.
"""

from unittest.mock import MagicMock, Mock, patch

import pytest
from codemie_tools.base.models import ToolSet
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from codemie.core.models import CodeRepoType
from codemie.rest_api.models.assistant import Assistant, AssistantChatRequest, Context, ContextType, ToolKitDetails
from codemie.rest_api.models.settings import Credentials
from codemie.rest_api.security.user import User
from codemie.service.tools import ToolkitService
from codemie.service.tools import toolkit_settings_service
from codemie.service.tools.toolkit_settings_service import ToolkitSettingService

SETTINGS_SERVICE = "codemie.service.settings.settings.SettingsService"


def _setting(setting_id):
    return MagicMock(id=setting_id) if setting_id else None


def _tool(name, setting_id=None):
    tool = MagicMock()
    tool.name = name
    tool.settings = _setting(setting_id)
    return tool


def _git_toolkit(tools, setting_id=None):
    tk = MagicMock(spec=ToolKitDetails)
    tk.toolkit = ToolSet.GIT
    tk.tools = tools
    tk.settings = _setting(setting_id)
    return tk


def _assistant(toolkits, contexts=()):
    a = MagicMock(spec=Assistant)
    a.id = "assistant-1"
    a.name = "test-assistant"
    a.project = "demo"
    a.context = list(contexts)
    a.toolkits = toolkits
    return a


def _code_context():
    c = MagicMock(spec=Context)
    c.context_type = ContextType.CODE
    c.name = "repo"
    return c


@pytest.fixture(autouse=True)
def _clear_provider_cache():
    toolkit_settings_service.git_provider_for_url.cache_clear()
    yield
    toolkit_settings_service.git_provider_for_url.cache_clear()


@pytest.fixture
def user():
    u = Mock(spec=User)
    u.id = "user-1"
    return u


def _run(assistant, user):
    request = Mock(spec=AssistantChatRequest)
    request.conversation_id = None
    request.history_index = None
    return ToolkitService.add_context_tools(
        assistant=assistant, request=request, llm_model="gpt-4", user=user, request_uuid="req-1"
    )


class TestRegistration:
    def test_pinned_integration_without_code_context_registers_selected_tools(self, user):
        assistant = _assistant([_git_toolkit([_tool("create_branch")], setting_id="int-1")])
        branch_tool, other_tool = MagicMock(metadata=None), MagicMock(metadata=None)
        branch_tool.name, other_tool.name = "create_branch", "create_file"
        with patch.object(
            ToolkitSettingService, "get_git_tools_for_integration", return_value=[branch_tool, other_tool]
        ) as get_tools:
            tools = _run(assistant, user)
        assert tools == [branch_tool]
        assert get_tools.call_args.kwargs["setting_id"] == "int-1"
        assert get_tools.call_args.kwargs["project_name"] == "demo"

    def test_tool_level_integration_counts_when_all_tools_share_it(self, user):
        tools = [_tool("create_branch", "int-2"), _tool("create_file", "int-2")]
        with patch.object(ToolkitSettingService, "get_git_tools_for_integration", return_value=[]) as get_tools:
            _run(_assistant([_git_toolkit(tools)]), user)
        assert get_tools.call_args.kwargs["setting_id"] == "int-2"

    def test_mixed_tool_level_integrations_are_not_a_pinned_integration(self, user):
        tools = [_tool("create_branch", "int-2"), _tool("create_file", "int-3")]
        with patch.object(ToolkitSettingService, "get_git_tools_for_integration") as get_tools:
            result = _run(_assistant([_git_toolkit(tools)]), user)
        get_tools.assert_not_called()
        assert result == []

    def test_tool_level_integration_wins_over_toolkit_level(self, user):
        tools = [_tool("create_branch", "int-2")]
        with patch.object(ToolkitSettingService, "get_git_tools_for_integration", return_value=[]) as get_tools:
            _run(_assistant([_git_toolkit(tools, setting_id="int-1")]), user)
        assert get_tools.call_args.kwargs["setting_id"] == "int-2"

    def test_azure_devops_integration_keeps_tools_that_report_it_on_use(self, user):
        from codemie_tools.git.repo_scope import AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE
        from langchain_core.tools import ToolException

        azure = toolkit_settings_service.AzureDevOpsIntegrationUnsupported(AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE)
        assistant = _assistant([_git_toolkit([_tool("create_branch")], setting_id="int-1")])
        with patch.object(ToolkitSettingService, "get_git_tools_for_integration", side_effect=azure):
            tools = _run(assistant, user)
        assert [t.name for t in tools] == ["create_branch"]
        with pytest.raises(ToolException, match="Azure DevOps Repos still needs a Code data source"):
            tools[0].run({})

    def test_code_context_wins(self, user):
        assistant = _assistant([_git_toolkit([_tool("create_branch")], "int-1")], [_code_context()])
        with (
            patch.object(ToolkitService, "_add_code_tools"),
            patch.object(ToolkitService, "_add_git_related_tools") as data_source_path,
            patch.object(ToolkitSettingService, "get_git_tools_for_integration") as get_tools,
        ):
            _run(assistant, user)
        data_source_path.assert_called_once()
        get_tools.assert_not_called()

    def test_no_integration_selected_registers_no_tools_and_warns(self, user):
        """AC3: no context and no integration selected -> no Git tools, main's existing warning."""
        assistant = _assistant([_git_toolkit([_tool("create_branch")])])
        with (
            patch.object(ToolkitSettingService, "get_git_tools_for_integration") as get_tools,
            patch("codemie.service.tools.toolkit_service.logger") as logger,
        ):
            tools = _run(assistant, user)
        assert tools == []
        get_tools.assert_not_called()
        logger.warning.assert_called_once()

    def test_one_tool_selecting_an_integration_pins_it(self, user):
        tools = [_tool("create_branch", "int-4"), _tool("create_file")]
        with patch.object(ToolkitSettingService, "get_git_tools_for_integration", return_value=[]) as pinned:
            _run(_assistant([_git_toolkit(tools)]), user)
        assert pinned.call_args.kwargs["setting_id"] == "int-4"


def _llm():
    return FakeListChatModel(responses=[])


def _creds(url, token="tok", provider=None):
    return Credentials(url=url, token=token, auth_type="pat", provider=provider)


class TestGetGitToolsForIntegration:
    def _call(self):
        return ToolkitSettingService.get_git_tools_for_integration(
            user_id="user-1", project_name="demo", setting_id="int-1", llm_model="gpt-4", request_uuid="req-1"
        )

    def test_github_integration_builds_plain_named_per_call_tools(self):
        with (
            patch(f"{SETTINGS_SERVICE}.get_git_creds", return_value=_creds("https://github.com")),
            patch("codemie.service.tools.toolkit_settings_service.get_llm_by_credentials", return_value=_llm()),
        ):
            tools = self._call()
        names = {t.name for t in tools}
        assert {"create_branch", "create_file", "set_active_branch"} <= names
        assert all("repo_link" in t.args_schema.model_fields for t in tools)

    def test_per_call_credentials_use_pinned_integration_and_repository(self):
        with (
            patch(f"{SETTINGS_SERVICE}.get_git_creds", return_value=_creds("https://github.com")) as get_creds,
            patch("codemie.service.tools.toolkit_settings_service.get_llm_by_credentials", return_value=_llm()),
        ):
            tools = self._call()
            pool = tools[0].repo_pool
            assert pool._creds_resolver("https://github.com/o/r")["token"] == "tok"
        last = get_creds.call_args.kwargs
        assert last["setting_id"] == "int-1" and last["repo_link"] == "https://github.com/o/r"

    def test_missing_integration_url_yields_no_tools(self):
        with (
            patch(f"{SETTINGS_SERVICE}.get_git_creds", return_value=_creds("")),
            patch(f"{SETTINGS_SERVICE}.retrieve_setting", return_value=None),
            patch("codemie.service.tools.toolkit_settings_service.logger") as logger,
        ):
            assert self._call() == []
        logger.warning.assert_called_once()

    def test_azure_devops_integration_is_raised_for_the_caller_to_report(self):
        with patch(f"{SETTINGS_SERVICE}.get_git_creds", return_value=_creds("https://dev.azure.com/org")):
            with pytest.raises(toolkit_settings_service.AzureDevOpsIntegrationUnsupported):
                self._call()

    def test_gitlab_oauth_integration_url_comes_from_the_setting(self):
        setting = MagicMock()
        setting.credential.return_value = "https://gitlab.com"
        with (
            patch(f"{SETTINGS_SERVICE}.get_git_creds", return_value=_creds("")),
            patch(f"{SETTINGS_SERVICE}.retrieve_setting", return_value=setting),
            patch(f"{SETTINGS_SERVICE}._oauth_provider", return_value="gitlab"),
            patch("codemie.service.tools.toolkit_settings_service.get_llm_by_credentials", return_value=_llm()),
        ):
            tools = self._call()
        assert tools and tools[0].repo_pool.provider == "gitlab"

    def test_self_hosted_host_is_probed(self):
        with (
            patch(f"{SETTINGS_SERVICE}.get_git_creds", return_value=_creds("https://git.corp.example")),
            patch("codemie.service.tools.toolkit_settings_service.get_llm_by_credentials", return_value=_llm()),
            patch.object(CodeRepoType, "from_link_probing", return_value=CodeRepoType.GITLAB) as probe,
        ):
            tools = self._call()
        probe.assert_called_once_with("https://git.corp.example")
        assert tools and tools[0].repo_pool.provider == "gitlab"

    def test_provider_saved_on_the_integration_is_used_without_probing(self):
        with (
            patch(
                f"{SETTINGS_SERVICE}.get_git_creds", return_value=_creds("https://git.corp.example", provider="github")
            ),
            patch("codemie.service.tools.toolkit_settings_service.get_llm_by_credentials", return_value=_llm()),
            patch.object(CodeRepoType, "from_link_probing") as probe,
        ):
            tools = self._call()
        probe.assert_not_called()
        assert tools and tools[0].repo_pool.provider == "github"

    def test_self_hosted_probe_runs_once_per_integration_url(self):
        """CR-002: the resolved provider is cached per URL, so later requests skip the probe."""
        with (
            patch(f"{SETTINGS_SERVICE}.get_git_creds", return_value=_creds("https://git.corp.example")),
            patch("codemie.service.tools.toolkit_settings_service.get_llm_by_credentials", return_value=_llm()),
            patch.object(CodeRepoType, "from_link_probing", return_value=CodeRepoType.GITLAB) as probe,
        ):
            first = self._call()
            second = self._call()
        assert first and second
        probe.assert_called_once_with("https://git.corp.example")

    def test_unresolved_probe_is_not_cached(self):
        """A probe that cannot tell the provider (e.g. transient failure) is retried on the next request."""
        with (
            patch(f"{SETTINGS_SERVICE}.get_git_creds", return_value=_creds("https://git.corp.example")),
            patch("codemie.service.tools.toolkit_settings_service.get_llm_by_credentials", return_value=_llm()),
            patch("codemie.service.tools.toolkit_settings_service.logger"),
            patch.object(
                CodeRepoType, "from_link_probing", side_effect=[CodeRepoType.UNKNOWN, CodeRepoType.GITLAB]
            ) as probe,
        ):
            assert self._call() == []
            assert self._call()
        assert probe.call_count == 2


class TestBuildFailures:
    """CR-004: a broken pinned integration drops the Git tools instead of failing the request."""

    @pytest.mark.parametrize(
        "target",
        [
            f"{SETTINGS_SERVICE}.get_git_creds",
            "codemie.service.tools.toolkit_settings_service.get_llm_by_credentials",
        ],
    )
    def test_errors_while_building_yield_no_tools(self, target):
        with (
            patch(f"{SETTINGS_SERVICE}.get_git_creds", return_value=_creds("https://github.com")),
            patch(target, side_effect=RuntimeError("boom")),
            patch("codemie.service.tools.toolkit_settings_service.logger") as logger,
        ):
            tools = ToolkitSettingService.get_git_tools_for_integration(
                user_id="u", project_name="demo", setting_id="int-1", llm_model="gpt-4", request_uuid="r"
            )
        assert tools == []
        assert "int-1" in logger.warning.call_args[0][0]

    def test_probe_failure_yields_no_tools(self):
        with (
            patch(f"{SETTINGS_SERVICE}.get_git_creds", return_value=_creds("https://git.corp.example")),
            patch.object(CodeRepoType, "from_link_probing", side_effect=OSError("unreachable")),
            patch("codemie.service.tools.toolkit_settings_service.logger"),
        ):
            assert (
                ToolkitSettingService.get_git_tools_for_integration(
                    user_id="u", project_name="demo", setting_id="int-1", llm_model="gpt-4", request_uuid="r"
                )
                == []
            )


def test_code_context_git_tools_identical_to_main():
    """Code data source + a selected Git integration: the data-source tools are exactly main's."""
    from types import SimpleNamespace

    from codemie.agents.tools.code.code_toolkit import CodeToolkit
    from codemie.core.models import GitRepo

    names = ["create_branch", "create_file", "create_pull_request", "list_branches_in_repo", "set_active_branch"]
    assistant = _assistant([_git_toolkit([_tool(name) for name in names], "int-1")], [_code_context()])
    code_fields = MagicMock(repo_name="ds-repo")
    per_call_tools = [MagicMock(metadata=None) for _ in names]
    for tool, name in zip(per_call_tools, names):
        tool.name = name
    tools = []
    with (
        patch.object(ToolkitService, "_get_code_fields", return_value=code_fields),
        patch.object(ToolkitSettingService, "get_git_tools_for_integration", return_value=per_call_tools),
        patch(
            "codemie.service.tools.toolkit_settings_service.get_indexed_repo",
            return_value=MagicMock(
                spec=GitRepo,
                link="https://github.com/ds/repo",
                branch="main",
                get_type=MagicMock(return_value="github"),
            ),
        ),
        patch(f"{SETTINGS_SERVICE}.get_git_creds", return_value=_creds("https://github.com")),
        patch("codemie.service.tools.toolkit_settings_service.get_llm_by_credentials", return_value=_llm()),
        patch("codemie_tools.git.github.github_toolkit.init_github_api_wrapper", return_value=None),
        patch.object(
            ToolkitSettingService, "get_git_tools_with_creds", wraps=ToolkitSettingService.get_git_tools_with_creds
        ) as data_source,
    ):
        ToolkitService._add_git_related_tools(
            tools=tools,
            context=assistant.context[0],
            assistant=assistant,
            user_id="user-1",
            request_uuid="r",
            llm_model="gpt-4",
        )

    assert set(data_source.call_args.kwargs) == {
        "code_fields",
        "project_name",
        "user_id",
        "llm_model",
        "assistant_id",
        "request_uuid",
        "is_react",
        "model_check",
    }
    assert tools
    for tool in tools:
        cls = type(tool)
        assert cls.__module__.startswith("codemie_tools.git.github."), cls
        assert "repo_link" not in (tool.args_schema.model_fields if tool.args_schema else {})
        assert "branch" not in (tool.args_schema.model_fields if tool.args_schema else {})
        default = SimpleNamespace(
            description=cls.model_fields["description"].default,
            react_description=getattr(cls.model_fields.get("react_description"), "default", None),
        )
        assert tool.description == CodeToolkit._tool_description(default, code_fields, True)
