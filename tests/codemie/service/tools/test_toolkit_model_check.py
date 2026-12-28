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

"""Which model the tools of a cohort-limited user are built on, the check in get_llm_by_credentials included.

The user's cohort has only "beta". Project "team-p" lists "alpha" and "text", project "team-q" lists "gamma", and
project "team-x" lists "alpha" but the user has no access to it. All models but "text" and "light" read images.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from codemie_tools.base.models import ToolSet
from codemie_tools.data_management.workspace.tools_vars import (
    EXECUTE_WORKSPACE_SCRIPT_TOOL,
    GENERATE_WORKSPACE_IMAGE_TOOL_V2,
)
from codemie_tools.git.toolkit import GitToolkit
from codemie_tools.ms_exchange.models import ExchangeToolConfig
from codemie_tools.ms_exchange.tools_vars import EXCHANGE_ENRICH_BODY_TOOL
from codemie_tools.sharepoint.models import SharePointConfig
from codemie_tools.sharepoint.tools_vars import SHAREPOINT_TOOL
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.tools import BaseTool, ToolException

from codemie.configs import config
from codemie.configs.llm_config import LLMModel, LLMRouter, ModelStatus, SwitchyardConfig
from codemie.core.constants import REQUEST_ID
from codemie.core.exceptions import CohortAccessUnavailableException, ModelNotWhitelistedException
from codemie.core.models import AssistantChatRequest, CodeRepoType
from codemie.core.workflow_models import WorkflowConfig, WorkflowNextState, WorkflowState, WorkflowTool
from codemie.rest_api.models.assistant import Assistant, Context, ContextType, ToolDetails, ToolKitDetails
from codemie.rest_api.models.settings import SettingsBase
from codemie.rest_api.models.tool import ToolInvokeRequest
from codemie.rest_api.security.user import User
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.cohort.cohort_access_reader import CohortLimit
from codemie.service.llm.model_access_context import model_access_scope
from codemie.service.llm.model_check import ModelCheck
from codemie.service.llm_service.llm_service import LLMService, llm_service
from codemie.service.tools import ToolkitService, ToolsService
from codemie.service.tools.tool_execution_service import ToolExecutionService
from codemie.service.tools.toolkit_settings_service import ToolkitSettingService
from codemie.workflows.nodes.tool_node import ToolNode

LLM = "codemie.service.llm"
TOOLKITS = "codemie.service.tools.toolkit_service"
BUILDERS = "codemie.service.tools.toolkit_settings_service"

EXCHANGE = ExchangeToolConfig(
    auth_type="ntlm",
    mailbox="a@b.c",
    ews_url="https://ews.example/EWS/Exchange.asmx",
    service_account_username="svc",
    service_account_password="pw",
)
SHAREPOINT = SharePointConfig(url="https://sp.example", tenant_id="t", client_id="c", client_secret="s")


class NamedChatModel(FakeListChatModel):
    """Has a model name, as the provider's chat models do: the GitLab tools read it to build their own model."""

    model_name: str


@pytest.fixture
def world() -> Iterator[SimpleNamespace]:
    """Projects, override, cohort read and default model, all of which a test may change."""
    with patch.object(config, "ENV", "dev"):
        user = User(id="user-1", username="alice", project_names=["team-p", "team-q", "team-r"])
    state = SimpleNamespace(
        user=user,
        projects={"team-p": ["alpha", "text"], "team-q": ["gamma"], "team-r": ["switch"], "team-x": ["alpha"]},
        override=None,
        cohort=MagicMock(return_value=CohortLimit(frozenset({"beta"}), ("beta",))),
        default="beta",
        built=[],
        settings=MagicMock(),
    )
    configs = {ExchangeToolConfig: EXCHANGE, SharePointConfig: SHAREPOINT}
    state.settings.get_config.side_effect = lambda *, config_class, **_: configs.get(config_class)
    state.settings.get_file_system_config.return_value = None
    state.git_toolkit = MagicMock()
    state.git_toolkit.get_toolkit.return_value.get_tools.return_value = []
    state.git_toolkit.get_per_call_toolkit.return_value.get_tools.return_value = []
    state.git_integration = MagicMock(return_value=({}, "https://git.example", CodeRepoType.GITLAB, MagicMock()))
    catalog = [
        LLMModel(
            base_name=name,
            deployment_name=f"{name}-dep",
            enabled=True,
            status=ModelStatus.ENABLED,
            multimodal=name not in ("text", "light"),
        )
        for name in ("alpha", "beta", "gamma", "text", "strong", "light")
    ]
    switchyard = SwitchyardConfig(capable_model="strong", efficient_model="light", mode="signal")
    features = MagicMock()
    features.is_feature_enabled.return_value = True

    def project(name):
        allowed = state.projects[name]
        return SimpleNamespace(id=name, name=name, allowed_models=allowed, default_model=allowed and allowed[0])

    def provider(*, llm_model_details, **_kwargs):
        state.built.append(llm_model_details.base_name)
        name = llm_model_details.base_name
        return NamedChatModel(responses=["ok"], metadata={"model": name}, model_name=name)

    with ExitStack() as stack:
        for context in (
            patch(f"{LLM}.model_access.customer_config", features),
            patch(f"{LLM}.model_availability_service.customer_config", features),
            patch(f"{LLM}.model_access_context.customer_config", features),
            patch(f"{LLM}.model_access_context.cohort_list_for_user", state.cohort),
            patch(f"{LLM}.model_access_context.BaseMonitoringService.send_count_metric"),
            patch(f"{LLM}.model_access.load_user_override", side_effect=lambda *_: state.override),
            patch(f"{LLM}.model_availability_service.load_user_override", side_effect=lambda *_: state.override),
            patch("codemie.core.models.Application.get_by_id", side_effect=project),
            patch("codemie.core.models.Application.find_by_id", side_effect=project),
            patch.object(llm_service, "get_all_llm_model_info", return_value=catalog),
            patch.object(llm_service, "get_all_embedding_model_info", return_value=[]),
            patch.object(
                llm_service, "get_llm_routers", return_value=[LLMRouter(base_name="switch", switchyard=switchyard)]
            ),
            patch.object(LLMService, "default_llm_model", new_callable=PropertyMock, side_effect=lambda: state.default),
            patch("codemie.enterprise.litellm.get_litellm_chat_model", side_effect=provider),
            patch("codemie.core.dependecies._should_wrap_llm_client", return_value=False),
            patch("codemie.service.settings.settings.SettingsService", state.settings),
            patch(f"{BUILDERS}.GitToolkit", state.git_toolkit),
            patch(f"{BUILDERS}.get_indexed_repo", return_value=MagicMock(link="https://git.example/r")),
            patch(f"{BUILDERS}.FileRepositoryFactory"),
            patch.object(AgentWorkspaceService, "create_workspace", return_value=SimpleNamespace(id="ws-1")),
            patch.object(ToolkitSettingService, "_resolve_git_integration", state.git_integration),
            patch(f"{TOOLKITS}.mcp_connect_available", return_value=False),
            patch.object(ToolkitService, "get_provider_toolkits_methods", return_value={}),
            patch.object(ToolkitService, "_ensure_context_retrieval_available"),
            patch.object(ToolkitService, "_get_code_fields"),
            patch.object(ToolkitService, "_add_code_tools"),
            patch.object(config, "IMAGE_GENERATION_MODEL", ""),
            model_access_scope(state.user),
        ):
            stack.enter_context(context)
        yield state


def _toolkit(toolkit: str, *tools: str, setting_id: str | None = None) -> ToolKitDetails:
    settings = SettingsBase.model_construct(id=setting_id) if setting_id else None
    details = ToolKitDetails(toolkit=toolkit, tools=[ToolDetails(name=name) for name in tools])
    details.settings = settings
    return details


def _assistant(*toolkits: ToolKitDetails, project: str = "team-p", **fields) -> Assistant:
    return Assistant(
        id="a-1", name="helper", description="d", system_prompt="p", project=project, toolkits=list(toolkits), **fields
    )


def _collect(world, assistant: Assistant, model: str = "alpha", **kwargs) -> list[BaseTool]:
    request = AssistantChatRequest(text="hi", conversation_id="conv-1")
    return ToolkitService.collect_agent_tools(assistant, request, world.user, model, REQUEST_ID, **kwargs).tools


def _refusal(build: Callable[[str], object], model: str) -> str:
    with pytest.raises(ModelNotWhitelistedException) as caught:
        build(model)
    return caught.value.message


def _tool(tools: list[BaseTool], name: str) -> BaseTool:
    return next(tool for tool in tools if tool.name == name)


FILE_SYSTEM = _toolkit(ToolSet.FILE_SYSTEM, "generate_image_tool")
EXCHANGE_TOOLKIT = _toolkit(ToolSet.MS_EXCHANGE, EXCHANGE_ENRICH_BODY_TOOL.name)
SHAREPOINT_TOOLKIT = _toolkit(ToolSet.SHAREPOINT, SHAREPOINT_TOOL.name)
FILE_ANALYSIS = _toolkit(ToolSet.FILE_ANALYSIS)
GIT_PER_CALL = _toolkit(ToolSet.GIT, "create_branch", setting_id="int-1")
CODE_CONTEXT = [Context(context_type=ContextType.CODE, name="repo")]

TOOLS_ON_THE_AGENTS_MODEL = [
    pytest.param(_assistant(FILE_SYSTEM), id="file_system"),
    pytest.param(_assistant(_toolkit(ToolSet.GIT, "create_branch"), context=CODE_CONTEXT), id="git_data_source"),
    pytest.param(_assistant(GIT_PER_CALL), id="git_per_call"),
]


class TestToolsOnTheAgentsModel:
    @pytest.mark.parametrize("assistant", TOOLS_ON_THE_AGENTS_MODEL)
    def test_cohorts_without_a_common_model_do_not_stop_a_model_the_project_lists(self, world, assistant):
        world.cohort.return_value = CohortLimit(frozenset(), ())

        _collect(world, assistant)

        assert world.built == ["alpha"]

    @pytest.mark.parametrize("assistant", TOOLS_ON_THE_AGENTS_MODEL)
    def test_a_workflow_decides_for_an_assistant_of_another_project(self, world, assistant):
        _collect(world, assistant.model_copy(update={"project": "team-q"}), model_check=ModelCheck("team-p"))

        assert world.built == ["alpha"]

    @pytest.mark.parametrize("assistant", TOOLS_ON_THE_AGENTS_MODEL)
    def test_the_cohort_decides_for_a_global_assistant(self, world, assistant):
        _collect(world, assistant.model_copy(update={"is_global": True}))

        assert world.built == ["beta"]

    def test_credentials_are_looked_up_in_the_assistants_project(self, world):
        for toolkit, context in ((FILE_SYSTEM, []), (EXCHANGE_TOOLKIT, []), (_toolkit(ToolSet.GIT), CODE_CONTEXT)):
            _collect(world, _assistant(toolkit, project="team-q", context=context), model_check=ModelCheck("team-p"))
        _collect(world, _assistant(GIT_PER_CALL, project="team-q"), model_check=ModelCheck("team-p"))

        settings = world.settings
        assert settings.get_file_system_config.call_args.kwargs["project_name"] == "team-q"
        assert settings.get_git_creds.call_args.kwargs["project_name"] == "team-q"
        assert {call.kwargs["project_name"] for call in settings.get_config.call_args_list} == {"team-q"}
        assert world.git_integration.call_args.args[1] == "team-q"


class TestOcr:
    def _factory(self, world, **kwargs):
        assistant = _assistant(EXCHANGE_TOOLKIT, project=kwargs.pop("project", "team-p"), **kwargs.pop("fields", {}))
        tool = _tool(_collect(world, assistant, **kwargs), EXCHANGE_ENRICH_BODY_TOOL.name)
        world.built.clear()
        return tool.ocr_model_factory

    def test_a_listed_model_outside_the_cohort_is_accepted(self, world):
        self._factory(world)("alpha")

        assert world.built == ["alpha"]

    def test_a_model_off_the_list_is_refused(self, world):
        assert _refusal(self._factory(world), "beta") == "Model 'beta' is not allowed for project 'team-p'"
        assert world.built == []

    def test_a_dead_override_is_ignored(self, world):
        world.override = SimpleNamespace(allowed_models=["gone"], default_model="gone")

        self._factory(world)("alpha")

        assert world.built == ["alpha"]

    def test_the_cohort_decides_for_a_global_assistant(self, world):
        factory = self._factory(world, fields={"is_global": True})

        factory("beta")

        assert _refusal(factory, "alpha") == "Model 'alpha' is not allowed by your cohort"
        assert world.built == ["beta"]

    def test_a_workflow_decides_for_an_assistant_of_another_project(self, world):
        factory = self._factory(world, project="team-q", model_check=ModelCheck("team-p"))

        factory("alpha")

        assert _refusal(factory, "gamma") == "Model 'gamma' is not allowed for project 'team-p'"
        assert world.built == ["alpha"]

    def test_an_unreadable_cohort_is_a_503_only_where_the_cohort_decides(self, world):
        world.cohort.side_effect = RuntimeError("db down")

        self._factory(world)("alpha")
        assert world.built == ["alpha"]

        with pytest.raises(CohortAccessUnavailableException):
            self._factory(world, fields={"is_global": True})("beta")

    def test_the_default_ocr_model_is_picked_by_the_platform_and_held_to_the_cohort(self, world):
        _collect(world, _assistant(EXCHANGE_TOOLKIT))

        assert world.built == ["beta"]

    def test_without_an_image_model_in_the_catalog_the_tool_gets_the_agents_own(self, world):
        with patch.object(llm_service, "get_multimodal_llms", return_value=[]):
            _collect(world, _assistant(EXCHANGE_TOOLKIT))

        assert world.built == ["alpha"]


class TestSharePointVision:
    def _build(self, world, assistant: Assistant, **kwargs):
        tool = _tool(_collect(world, assistant, **kwargs), SHAREPOINT_TOOL.name)
        world.built.clear()
        return tool._vision_model()

    @pytest.mark.parametrize("model", ["alpha", "text"])
    def test_a_listed_model_that_reads_images_is_used(self, world, model):
        self._build(world, _assistant(SHAREPOINT_TOOLKIT), model=model)

        assert world.built == ["alpha"]

    def test_the_cohort_decides_for_a_global_assistant(self, world):
        self._build(world, _assistant(SHAREPOINT_TOOLKIT, is_global=True))

        assert world.built == ["beta"]

    def test_a_workflow_decides_for_an_assistant_of_another_project(self, world):
        self._build(
            world, _assistant(SHAREPOINT_TOOLKIT, project="team-q"), model="text", model_check=ModelCheck("team-p")
        )

        assert world.built == ["alpha"]

    @pytest.mark.parametrize("allowed", [["text"], []], ids=["none_reads_images", "empty_list"])
    def test_a_project_without_a_model_that_reads_images_says_so(self, world, allowed):
        world.projects["team-p"] = allowed

        with pytest.raises(ToolException, match="No permitted multimodal model"):
            self._build(world, _assistant(SHAREPOINT_TOOLKIT))


class TestFileReadingModel:
    @pytest.mark.parametrize(
        ("agent_model", "expected"),
        [
            pytest.param("alpha", "alpha", id="the_agents_own_follows_the_project"),
            pytest.param("text", "beta", id="one_picked_by_the_platform_follows_the_cohort"),
        ],
    )
    def test_who_picked_the_model_decides_what_it_is_held_to(self, world, agent_model, expected):
        _collect(world, _assistant(FILE_ANALYSIS), agent_model)

        assert world.built == [expected]

    def test_a_workflow_decides_for_a_global_assistant(self, world):
        assistant = _assistant(FILE_ANALYSIS, project="team-q", is_global=True)

        _collect(world, assistant, model_check=ModelCheck("team-p"))

        assert world.built == ["alpha"]

    def test_a_tier_of_the_agents_router_is_kept(self, world):
        world.default = "strong"

        _collect(world, _assistant(FILE_ANALYSIS, project="team-r"), "switch")

        assert world.built == ["strong"]


class TestUnreadableCohort:
    def test_image_tools_are_left_out_and_the_build_goes_on(self, world):
        world.cohort.side_effect = RuntimeError("db down")
        assistant = _assistant(FILE_SYSTEM, FILE_ANALYSIS, enable_image_generation=True)

        with patch.object(config, "IMAGE_GENERATION_MODEL", "beta"):
            tools = _collect(world, assistant, "text")

        assert GENERATE_WORKSPACE_IMAGE_TOOL_V2.name not in {tool.name for tool in tools}
        assert _tool(tools, "generate_image_tool").image_generator is None
        assert _tool(tools, "email_analysis_tool").config.chat_model is None
        assert world.built == ["text"]


class TestDirectToolCalls:
    @staticmethod
    def _workflow_step_tool(world, tool: str, is_global: bool, **fields) -> BaseTool:
        node = ToolNode(
            callbacks=[],
            workflow_execution_service=MagicMock(),
            thought_queue=MagicMock(),
            workflow_state=WorkflowState(id="s", tool_id="step", next=WorkflowNextState(state_id="end")),
            workflow_config=WorkflowConfig(
                id="wf",
                name="wf",
                description="d",
                project="team-p",
                is_global=is_global,
                tools=[WorkflowTool(id="step", tool=tool, **fields)],
            ),
            user=world.user,
            execution_id="exec-1",
        )
        toolkits = {
            EXCHANGE_ENRICH_BODY_TOOL.name: EXCHANGE_TOOLKIT,
            "generate_image_tool": FILE_SYSTEM,
            "update_file": _toolkit(ToolSet.GIT, "update_file", setting_id="int-1"),
        }
        script_toolkit = _toolkit("AgentWorkspace", tool)
        with (
            patch.object(
                ToolsService, "get_toolkit", side_effect=lambda name, *_, **__: toolkits.get(name, script_toolkit)
            ),
            patch.object(ToolNode, "_execute_tool_with_args", side_effect=lambda built, _state: built),
            patch("codemie.service.tools.tool_service.can_be_listed_for", return_value=True),
            patch("codemie.service.script_tool_calls.binding.is_excluded_from_script_calls", return_value=False),
        ):
            return node._execute_regular_tool({})

    def test_a_workflow_step_follows_the_workflows_project(self, world):
        self._workflow_step_tool(world, EXCHANGE_ENRICH_BODY_TOOL.name, is_global=False).ocr_model_factory("alpha")

        assert world.built == ["alpha"]

    def test_a_step_of_a_global_workflow_follows_the_cohort(self, world):
        tool = self._workflow_step_tool(world, EXCHANGE_ENRICH_BODY_TOOL.name, is_global=True)

        tool.ocr_model_factory("beta")

        assert _refusal(tool.ocr_model_factory, "alpha") == "Model 'alpha' is not allowed by your cohort"
        assert world.built == ["beta"]

    @pytest.mark.parametrize(("is_global", "allowed"), [(False, "alpha"), (True, "beta")])
    def test_a_tool_listed_for_a_script_step_follows_the_workflow(self, world, is_global, allowed):
        script = self._workflow_step_tool(
            world,
            EXECUTE_WORKSPACE_SCRIPT_TOOL.name,
            is_global,
            tool_access=[{"name": EXCHANGE_ENRICH_BODY_TOOL.name}],
        )
        world.built.clear()

        listed = script.script_registry.context().scope.resolve(EXCHANGE_ENRICH_BODY_TOOL.name)
        listed.ocr_model_factory(allowed)

        assert world.built == [allowed]

    @pytest.mark.parametrize("cohort", [["beta"], []], ids=["cohort_of_beta", "cohorts_without_a_common_model"])
    @pytest.mark.parametrize("tool", ["generate_image_tool", "update_file"])
    def test_a_file_system_or_git_step_is_built_on_the_projects_model(self, world, tool, cohort):
        world.cohort.return_value = CohortLimit(frozenset(cohort), tuple(cohort))

        with patch(f"{BUILDERS}.GitToolkit", GitToolkit):
            self._workflow_step_tool(world, tool, is_global=False)

        assert world.built == ["alpha"]

    @pytest.mark.parametrize("tool", ["generate_image_tool", "update_file"])
    def test_a_file_system_or_git_step_of_a_global_workflow_is_built_on_the_cohorts_model(self, world, tool):
        with patch(f"{BUILDERS}.GitToolkit", GitToolkit):
            self._workflow_step_tool(world, tool, is_global=True)

        assert world.built == ["beta"]

    @pytest.mark.parametrize(("is_global", "expected"), [(False, "alpha"), (True, "beta")])
    @pytest.mark.parametrize("in_script", [False, True], ids=["own_step", "listed_for_a_script"])
    def test_a_gitlab_update_runs_on_the_model_its_step_was_built_on(self, world, is_global, expected, in_script):
        with patch(f"{BUILDERS}.GitToolkit", GitToolkit):
            if in_script:
                script = self._workflow_step_tool(
                    world, EXECUTE_WORKSPACE_SCRIPT_TOOL.name, is_global, tool_access=[{"name": "update_file"}]
                )
                tool = script.script_registry.context().scope.resolve("update_file")
            else:
                tool = self._workflow_step_tool(world, "update_file", is_global)
        world.built.clear()

        tool.update_content("old", "task")

        assert world.built == [expected]

    def test_an_invoke_naming_a_project_without_access_is_held_to_the_cohort(self, world):
        def invoke(ocr_model: str) -> None:
            ToolExecutionService.invoke(
                ToolInvokeRequest(project="team-x", tool_args={"message_id": "m", "ocr_model": ocr_model}),
                EXCHANGE_ENRICH_BODY_TOOL.name,
                world.user,
            )

        with (
            patch.object(ToolsService, "find_toolkit_for_tool", return_value=EXCHANGE_TOOLKIT.model_dump()),
            patch.object(
                ToolExecutionService,
                "execute_tool",
                side_effect=lambda tool, args: tool.ocr_model_factory(args["ocr_model"]),
            ),
        ):
            invoke("beta")
            refusal = _refusal(invoke, "alpha")

        assert refusal == "Model 'alpha' is not allowed by your cohort"
        assert world.built == ["beta"]
        assert world.settings.get_config.call_args.kwargs["project_name"] == "team-x"
