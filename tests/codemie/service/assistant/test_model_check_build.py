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

"""Which model an assistant build ends on for a cohort-limited user, the check in get_llm_by_credentials included.

The user's cohort has only "beta". Project "team-p" lists "alpha", project "team-q" lists "gamma".
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from codemie.configs import config
from codemie.configs.llm_config import LLMModel, LLMRouter, ModelStatus, SwitchyardConfig
from codemie.core.constants import REQUEST_ID
from codemie.core.dependecies import litellm_context
from codemie.core.exceptions import CohortAccessUnavailableException
from codemie.core.models import AssistantChatRequest, ToolCallPolicy
from codemie.core.workflow_models import WorkflowAssistant
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie.service.assistant.subagent_build import BuildChannel, SubagentBuildContext
from codemie.service.assistant_service import AssistantService
from codemie.service.cohort.cohort_access_reader import CohortLimit
from codemie.service.llm.model_access_context import model_access_scope
from codemie.service.llm_service.llm_service import LLMService, llm_service
from codemie.service.subagents.builtin_subagents import BuiltinSubagent
from codemie.service.tools.agent_tools_result import AgentToolsResult

LLM = "codemie.service.llm"
SERVICE = "codemie.service.assistant_service"
CONTEXT = "codemie.service.llm_service.utils"
AGENT = "codemie.agents.langgraph_agent"

BUILTIN_NAME = "__builtin__general_purpose_subagent"


def _user() -> User:
    with patch.object(config, "ENV", "dev"):
        return User(id="user-1", username="alice", email="alice@example.com", project_names=["team-p", "team-q"])


def _assistant(name: str, project: str, model: str, **fields) -> Assistant:
    return Assistant(
        id=name,
        name=name,
        description=name,
        system_prompt="prompt",
        project=project,
        llm_model_type=model,
        toolkits=[],
        **fields,
    )


@pytest.fixture
def world() -> Iterator[SimpleNamespace]:
    """Projects, override, cohort read and saved assistants, all of which a test may change."""
    state = SimpleNamespace(
        user=_user(),
        projects={"team-p": ["alpha"], "team-q": ["gamma"], "team-free": None, "team-x": ["alpha"]},
        override=None,
        cohort=MagicMock(return_value=CohortLimit(frozenset({"beta"}), ("beta",))),
        saved={},
        built=[],
    )
    catalog = [
        LLMModel(base_name=name, deployment_name=f"{name}-dep", enabled=True, status=ModelStatus.ENABLED)
        for name in ("beta", "alpha", "gamma", "delta", "strong", "light")
    ]
    switchyard = SwitchyardConfig(capable_model="strong", efficient_model="light", mode="signal")
    features = MagicMock()
    features.is_feature_enabled.return_value = True
    permissions = MagicMock(tool_call_policy=ToolCallPolicy.AUTO_APPROVE)

    def project(name):
        allowed = state.projects[name]
        return SimpleNamespace(id=name, name=name, allowed_models=allowed, default_model=allowed and allowed[0])

    def provider(*, llm_model_details, **_kwargs):
        state.built.append(llm_model_details.base_name)
        return MagicMock(model_name=llm_model_details.base_name)

    settings = MagicMock()
    settings.get_litellm_creds.return_value = None
    settings.get_dial_creds.return_value = None
    with ExitStack() as stack:
        for context in (
            patch(f"{LLM}.model_access.customer_config", features),
            patch(f"{LLM}.model_availability_service.customer_config", features),
            patch(f"{LLM}.model_access_context.customer_config", features),
            patch(f"{LLM}.model_access_context.cohort_list_for_user", state.cohort),
            patch(f"{LLM}.model_access.load_user_override", side_effect=lambda *_: state.override),
            patch("codemie.core.models.Application.get_by_id", side_effect=project),
            patch("codemie.core.models.Application.find_by_id", side_effect=project),
            patch.object(llm_service, "get_all_llm_model_info", return_value=catalog),
            patch.object(llm_service, "get_all_embedding_model_info", return_value=[]),
            patch.object(
                llm_service, "get_llm_routers", return_value=[LLMRouter(base_name="switch", switchyard=switchyard)]
            ),
            patch.object(LLMService, "default_llm_model", new_callable=PropertyMock, return_value="beta"),
            patch("codemie.enterprise.litellm.get_litellm_chat_model", side_effect=provider),
            patch(f"{CONTEXT}.SettingsService", settings),
            patch(f"{SERVICE}.Assistant.get_by_id", side_effect=lambda key: state.saved[key]),
            patch(f"{SERVICE}.Assistant.get_by_ids", side_effect=lambda _user, ids, **_: [state.saved[i] for i in ids]),
            patch(f"{SERVICE}.Conversation.find_by_id", return_value=None),
            patch(f"{SERVICE}.config.ENABLE_LANGGRAPH_AITOOLS_AGENT", True),
            patch(f"{SERVICE}.build_unique_file_objects", return_value={}),
            patch(f"{SERVICE}.build_unique_file_objects_list", return_value=[]),
            patch(f"{SERVICE}.prepare_skill_workspace", return_value=[]),
            patch(f"{SERVICE}.SkillContributionsResolver.resolve_for_assistant"),
            patch(f"{SERVICE}.ToolkitService.collect_agent_tools", return_value=AgentToolsResult(tools=[])),
            patch.object(AssistantService, "drop_missing_context", return_value=[]),
            patch.object(AssistantService, "_apply_marketplace_tool_mappings"),
            patch.object(AssistantService, "get_system_prompt", return_value="prompt"),
            patch(
                "codemie.service.tool_permissions_service.ToolPermissionsService.get_effective_permissions",
                return_value=permissions,
            ),
            patch(f"{AGENT}.LangGraphAgent._is_conversation_replay_v2_enabled", return_value=False),
            patch("codemie.agents.assistant_agent.AIToolsAgent._is_conversation_replay_v2_enabled", return_value=False),
            model_access_scope(state.user),
        ):
            stack.enter_context(context)
        yield state


def _chat(world, assistant: Assistant, pick: str | None = None, **kwargs):
    request = AssistantChatRequest(text="hi", llm_model=pick) if pick else AssistantChatRequest(text="hi")
    return AssistantService.build_agent(
        assistant=assistant, request=request, user=world.user, request_uuid=REQUEST_ID, **kwargs
    )


def _workflow(world, assistant: Assistant, project: str = "team-p", is_global: bool = False):
    world.saved[assistant.id] = assistant
    return AssistantService.build_agent_for_workflow(
        user_input="hi",
        user=world.user,
        request_uuid=REQUEST_ID,
        workflow_assistant=WorkflowAssistant(id="node", assistant_id=assistant.id),
        execution_id="e-1",
        project_name=project,
        is_global=is_global,
    )


def _models_by_agent(build, *args, **kwargs) -> dict[str, str]:
    """The model each agent of the built tree was given, the supervisor under "main"."""
    with (
        patch(f"{AGENT}.create_smart_react_agent") as single,
        patch(f"{AGENT}.create_supervisor") as supervisor,
    ):
        build(*args, **kwargs)
    models = {call.kwargs["name"]: call.kwargs["model"].model_name for call in single.call_args_list}
    for call in supervisor.call_args_list:
        models["main"] = call.kwargs["model"].model_name
    return models


@pytest.fixture(params=[True, False], ids=["langgraph", "aitools"])
def agent_class(request, world):
    with patch(f"{SERVICE}.config.ENABLE_LANGGRAPH_AITOOLS_AGENT", request.param):
        yield


@pytest.mark.usefixtures("agent_class")
class TestChat:
    @pytest.mark.parametrize(
        ("pick", "expected"),
        [
            pytest.param("alpha", "alpha", id="listed_outside_the_cohort_is_kept"),
            pytest.param("beta", "alpha", id="in_the_cohort_but_not_listed_is_replaced"),
        ],
    )
    def test_the_project_list_decides(self, world, pick, expected):
        _chat(world, _assistant("helper", "team-p", "alpha"), pick)

        assert world.built == [expected]

    @pytest.mark.parametrize("pick", ["delta", "alpha", "beta"])
    def test_a_personal_override_decides_alone(self, world, pick):
        world.override = SimpleNamespace(allowed_models=["delta"], default_model="delta")

        _chat(world, _assistant("helper", "team-p", "alpha"), pick)

        assert world.built == ["delta"]

    @pytest.mark.parametrize(
        ("project", "is_global"),
        [
            pytest.param("team-p", True, id="global_assistant"),
            pytest.param("team-free", False, id="project_without_a_list"),
            pytest.param("team-x", False, id="project_without_access"),
        ],
    )
    def test_the_cohort_decides_where_no_list_applies(self, world, project, is_global):
        _chat(world, _assistant("helper", project, "alpha", is_global=is_global))

        assert world.built == ["beta"]

    def test_a_failed_cohort_read_does_not_stop_a_project_with_a_list(self, world):
        world.cohort.side_effect = RuntimeError("db down")

        _chat(world, _assistant("helper", "team-p", "alpha"))

        assert world.built == ["alpha"]

    def test_a_failed_cohort_read_refuses_a_project_without_a_list(self, world):
        world.cohort.side_effect = RuntimeError("db down")

        with pytest.raises(CohortAccessUnavailableException) as caught:
            _chat(world, _assistant("helper", "team-free", "alpha"))

        assert caught.value.code == 503


class TestRouter:
    def test_each_tier_of_a_listed_router_is_built_as_itself(self, world):
        world.projects["team-p"] = ["switch"]
        router = MagicMock()
        router.candidate_models.return_value = ("strong", "light")

        with (
            patch("codemie.service.llm_service.router_factory.create_router", return_value=router),
            patch(f"{AGENT}.create_smart_react_agent") as graph,
        ):
            _chat(world, _assistant("helper", "team-p", "switch"))

        candidates = graph.call_args.kwargs["model"].candidates
        assert {name: model.model_name for name, model in candidates.items()} == {"strong": "strong", "light": "light"}


class TestTree:
    def test_a_custom_sub_assistant_in_a_chat_follows_its_own_project(self, world):
        world.saved["sub"] = _assistant("sub", "team-q", "gamma")
        main = _assistant("main", "team-p", "alpha", assistant_ids=["sub"])

        assert _models_by_agent(_chat, world, main) == {"main": "alpha", "sub": "gamma"}

    def test_a_resumed_chat_follows_the_assistants_project(self, world):
        context = SubagentBuildContext.root(BuildChannel.RESUME)

        models = _models_by_agent(_chat, world, _assistant("helper", "team-p", "alpha"), build_context=context)

        assert models == {"helper": "alpha"}

    @staticmethod
    def _orchestrator_of_team_q(world, model: str) -> Assistant:
        world.saved["sub"] = _assistant("sub", "team-q", model)
        world.saved["shared"] = _assistant("shared", "team-q", model, is_global=True)
        return _assistant(
            "main",
            "team-q",
            model,
            assistant_ids=["sub", "shared"],
            enabled_builtin_subagents=[BuiltinSubagent.GENERAL_PURPOSE_SUBAGENT],
        )

    @pytest.mark.parametrize("model", ["alpha", "gamma"])
    def test_a_workflow_follows_its_own_project_for_everything_it_runs(self, world, model):
        main = self._orchestrator_of_team_q(world, model)

        models = _models_by_agent(_workflow, world, main)

        assert models == {"main": "alpha", "sub": "alpha", "shared": "alpha", BUILTIN_NAME: "alpha"}

    def test_a_global_workflow_follows_the_cohort_for_everything_it_runs(self, world):
        main = self._orchestrator_of_team_q(world, "gamma")

        models = _models_by_agent(_workflow, world, main, is_global=True)

        assert models == {"main": "beta", "sub": "beta", "shared": "beta", BUILTIN_NAME: "beta"}

    def test_a_workflow_without_a_project_follows_the_cohort(self, world):
        assert _models_by_agent(_workflow, world, _assistant("main", "team-q", "gamma"), project=None) == {
            "main": "beta"
        }

    def test_a_workflow_leaves_the_assistants_project_and_the_payer_alone(self, world):
        main = _assistant("main", "team-q", "alpha")

        _models_by_agent(_workflow, world, main)

        assert main.project == "team-q"
        assert litellm_context.get().current_project == "team-q"

    def test_a_workflow_agent_without_langgraph_follows_the_workflows_project(self, world):
        with patch(f"{SERVICE}.config.ENABLE_LANGGRAPH_AITOOLS_AGENT", False):
            _workflow(world, _assistant("main", "team-q", "alpha"))

        assert world.built == ["alpha"]

    def test_the_agent_knows_the_router_its_model_may_be(self, world):
        with patch(f"{AGENT}.create_smart_react_agent"):
            agent = _workflow(world, _assistant("main", "team-q", "alpha"))

        assert (agent.model_check.project, agent.model_check.router) == ("team-p", "alpha")
