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


"""Regression tests: the user model override receives the user id on every assistant execution path."""

from unittest.mock import MagicMock, patch

import pytest

from codemie.service.cohort.cohort_access_reader import CohortLimit
from codemie.agents.assistant_agent import AIToolsAgent
from codemie.core.models import AssistantChatRequest
from codemie.rest_api.routers.assistant.catalog import _resolve_effective_llm_model
from codemie.service.assistant_service import AssistantService
from codemie.service.llm.model_check import ModelCheck

RESOLVER = "codemie.service.llm.model_availability_service.ModelAvailabilityService.resolve_user_override_model"
POLICY_RESOLVER = "codemie.service.assistant_service.resolve_assistant_model"
SERVICE_MOD = "codemie.service.assistant_service"
EXECUTION_MOD = "codemie.rest_api.routers.assistant.execution"


class _Stop(Exception):
    pass


def _assistant(**kwargs):
    assistant = MagicMock()
    assistant.id = "a1"
    assistant.project = "proj"
    assistant.is_global = False
    assistant.llm_model_type = "gpt-4"
    assistant.tool_permissions = None
    for key, value in kwargs.items():
        setattr(assistant, key, value)
    return assistant


def test_build_agent_override_replaces_project_enforcement_and_receives_user_id():
    assistant = _assistant()
    user = MagicMock(id="user-1")
    request = AssistantChatRequest(text="hi", conversation_id="c1")

    with (
        patch(RESOLVER, return_value="override-model") as resolver,
        patch(POLICY_RESOLVER) as policy_resolver,
        patch(f"{SERVICE_MOD}.BedrockOrchestratorService.is_bedrock_assistant", return_value=False),
        patch(f"{SERVICE_MOD}.build_unique_file_objects", return_value={}),
        patch(f"{SERVICE_MOD}.set_llm_context") as set_context,
        patch.object(AssistantService, "_apply_conversation_runtime_overrides", return_value=None),
        patch.object(AssistantService, "drop_missing_context", return_value=[]),
        patch(f"{SERVICE_MOD}.llm_service") as llm,
    ):
        llm.resolve_disabled_model.side_effect = lambda model, *args, **kwargs: model
        llm.get_react_llms.side_effect = _Stop
        with pytest.raises(_Stop):
            AssistantService.build_agent(assistant, request, user, "uuid")

    resolver.assert_called_once_with("gpt-4", "user-1", "proj", is_global=False, report=True)
    policy_resolver.assert_not_called()
    assert set_context.call_args.args[3] == "override-model"


def test_build_agent_without_override_falls_back_to_project_enforcement():
    assistant = _assistant()
    request = AssistantChatRequest(text="hi", conversation_id="c1")

    with (
        patch(RESOLVER, return_value=None),
        patch(POLICY_RESOLVER, return_value="project-model") as policy_resolver,
        patch(f"{SERVICE_MOD}.BedrockOrchestratorService.is_bedrock_assistant", return_value=False),
        patch(f"{SERVICE_MOD}.build_unique_file_objects", return_value={}),
        patch(f"{SERVICE_MOD}.set_llm_context") as set_context,
        patch.object(AssistantService, "_apply_conversation_runtime_overrides", return_value=None),
        patch.object(AssistantService, "drop_missing_context", return_value=[]),
        patch(f"{SERVICE_MOD}.llm_service") as llm,
    ):
        llm.resolve_disabled_model.side_effect = lambda model, *args, **kwargs: model
        llm.get_react_llms.side_effect = _Stop
        with pytest.raises(_Stop):
            AssistantService.build_agent(assistant, request, MagicMock(id="user-1"), "uuid")

    policy_resolver.assert_called_once()
    assert set_context.call_args.args[3] == "project-model"


def test_workflow_assistant_builder_applies_override_with_user_id():
    assistant = _assistant()
    user = MagicMock(id="user-2")

    with (
        patch.object(AssistantService, "_load_and_configure_workflow_assistant", return_value=assistant),
        patch(RESOLVER, return_value="override-model") as resolver,
        patch(f"{SERVICE_MOD}.logger") as log,
    ):
        log.info.side_effect = _Stop
        with pytest.raises(_Stop):
            AssistantService.build_agent_for_workflow(
                user_input="x",
                user=user,
                request_uuid="uuid",
                workflow_assistant=MagicMock(),
                project_name="proj",
                is_global=False,
            )

    resolver.assert_called_once_with("gpt-4", "user-2", "proj", is_global=False)
    assert assistant.llm_model_type == "override-model"


def _agent(user, llm_model="gpt-4"):
    agent = AIToolsAgent.__new__(AIToolsAgent)
    agent.assistant = _assistant()
    agent.llm_model = llm_model
    agent.user = user
    agent.tools = []
    agent._resolved_llm_model = None
    agent.thread_generator = None  # real __init__ always sets this (default None)
    return agent


def test_agent_resolved_model_prefers_user_override():
    agent = _agent(MagicMock(id="user-3"))
    with (
        patch(RESOLVER, return_value="override-model") as resolver,
        patch("codemie.service.llm.model_availability_service.ProjectModelPolicy.for_project") as project_resolver,
    ):
        assert agent._resolve_llm_model() == "override-model"

    resolver.assert_called_once_with(requested_model="gpt-4", user_id="user-3", project_name="proj", is_global=False)
    project_resolver.assert_not_called()


def test_agent_resolved_model_uses_project_rules_without_override():
    agent = _agent(MagicMock(id="user-3"))
    with (
        patch(RESOLVER, return_value=None),
        patch(
            "codemie.service.llm.model_availability_service.ProjectModelPolicy.for_project",
            return_value=MagicMock(choose=MagicMock(return_value="project-model")),
        ),
    ):
        assert agent._resolve_llm_model() == "project-model"


def test_effective_llm_model_passes_user_id():
    assistant = _assistant()
    with patch(RESOLVER, return_value="override-model") as resolver:
        model, source = _resolve_effective_llm_model(assistant, {}, MagicMock(id="user-5"))

    assert (model, source) == ("override-model", "project_default")
    # Display-only: the detail view does not log or count a substitution.
    resolver.assert_called_once_with("gpt-4", "user-5", "proj", is_global=False, report=False)


def _cohort_scope(cohort, catalog=("haiku", "sonnet", "gpt-4"), no_tools=(), listed=None, override=None):
    """A model-access scope for user-1 limited to `cohort`, with no user override and an unrestricted project
    unless `override` or `listed` name their models.

    Models named in `no_tools` cannot call tools."""
    from contextlib import ExitStack
    from unittest.mock import PropertyMock

    from codemie.configs.llm_config import LLMFeatures, LLMModel, ModelStatus
    from codemie.service.llm.model_access_context import model_access_scope
    from codemie.service.llm_service.llm_service import LLMService, llm_service

    models = [
        LLMModel(
            base_name=n,
            deployment_name=f"{n}-dep",
            enabled=True,
            status=ModelStatus.ENABLED,
            features=LLMFeatures(tools=n not in no_tools),
        )
        for n in catalog
    ]
    stack = ExitStack()
    ctx_config = stack.enter_context(patch("codemie.service.llm.model_access_context.customer_config"))
    ctx_config.is_feature_enabled.return_value = True
    stack.enter_context(
        patch(
            "codemie.service.llm.model_access_context.cohort_list_for_user", return_value=CohortLimit(frozenset(cohort))
        )
    )
    stack.enter_context(patch("codemie.service.llm.model_access.has_project_access", return_value=True))
    row = None if override is None else MagicMock(allowed_models=override, default_model=None)
    stack.enter_context(patch("codemie.service.llm.model_access.load_user_override", return_value=row))
    stack.enter_context(patch("codemie.service.llm.model_availability_service.load_user_override", return_value=row))
    if listed is not None or override is not None:
        for module in ("model_access", "model_availability_service"):
            flags = stack.enter_context(patch(f"codemie.service.llm.{module}.customer_config"))
            flags.is_feature_enabled.return_value = True
    stack.enter_context(patch("codemie.service.llm.model_access.BaseMonitoringService.send_count_metric"))
    stack.enter_context(
        patch(
            "codemie.service.llm.model_availability_service.Application.get_by_id",
            return_value=MagicMock(allowed_models=listed, default_model=None),
        )
    )
    stack.enter_context(patch.object(llm_service, "get_all_llm_model_info", return_value=models))
    stack.enter_context(patch.object(llm_service, "get_llm_routers", return_value=[]))
    stack.enter_context(patch.object(llm_service, "resolve_disabled_model", side_effect=lambda m, *a, **k: m))
    stack.enter_context(patch.object(LLMService, "default_llm_model", new_callable=PropertyMock, return_value="sonnet"))
    stack.enter_context(model_access_scope("user-1"))
    return stack


def test_agent_resolved_model_outside_the_cohort_is_swapped():
    agent = _agent(MagicMock(id="user-1"), llm_model="gpt-4")
    with _cohort_scope({"haiku"}):
        assert agent._resolve_llm_model() == "haiku"


def test_agent_with_tools_is_swapped_only_to_a_model_that_calls_tools():
    """CR-010: a tool-calling agent never lands on a model without tool support."""
    agent = _agent(MagicMock(id="user-1"), llm_model="haiku")
    agent.tools = [MagicMock()]
    with _cohort_scope({"haiku", "sonnet"}, no_tools=("haiku",)):
        assert agent._resolve_llm_model() == "sonnet"


def test_react_agent_keeps_its_model_without_function_calling():
    from codemie.service.llm_service.llm_service import llm_service

    agent = _agent(MagicMock(id="user-1"), llm_model="haiku")
    agent.tools = [MagicMock()]
    with (
        _cohort_scope({"haiku", "sonnet"}, no_tools=("haiku",)),
        patch.object(llm_service, "get_react_llms", return_value=["haiku"]),
    ):
        assert agent._resolve_llm_model() == "haiku"


def test_agent_with_tools_is_refused_naming_the_allowed_models_when_none_calls_tools():
    from codemie.core.exceptions import ModelNotWhitelistedException

    agent = _agent(MagicMock(id="user-1"), llm_model="gpt-4")
    agent.tools = [MagicMock()]
    with (
        _cohort_scope({"haiku"}, no_tools=("haiku",)),
        pytest.raises(ModelNotWhitelistedException) as caught,
    ):
        agent._resolve_llm_model()

    assert "haiku" in str(caught.value.details)


def test_agent_refusal_says_the_assistant_needs_tools_when_only_that_rules_the_model_out():
    from codemie.core.exceptions import ModelNotWhitelistedException

    agent = _agent(MagicMock(id="user-1"), llm_model="haiku")
    agent.tools = [MagicMock()]
    with _cohort_scope({"haiku"}, no_tools=("haiku",)), pytest.raises(ModelNotWhitelistedException) as caught:
        agent._resolve_llm_model()

    assert caught.value.message == "Model 'haiku' cannot call tools, which this assistant needs"


def test_agent_without_tools_may_land_on_a_model_without_tool_support():
    agent = _agent(MagicMock(id="user-1"), llm_model="haiku")
    with _cohort_scope({"haiku", "sonnet"}, no_tools=("haiku",)):
        assert agent._resolve_llm_model() == "haiku"


def test_execution_model_outside_the_cohort_is_swapped():
    request = AssistantChatRequest(text="hi", llm_model="sonnet")
    with _cohort_scope({"haiku"}):
        assert AssistantService.resolve_execution_model(_assistant(), request, MagicMock(id="user-1")) == "haiku"


def test_build_agent_pick_outside_the_cohort_runs_on_an_allowed_model():
    request = AssistantChatRequest(text="hi", llm_model="sonnet")
    with (
        _cohort_scope({"haiku"}),
        patch(f"{SERVICE_MOD}.BedrockOrchestratorService.is_bedrock_assistant", return_value=False),
        patch(f"{SERVICE_MOD}.build_unique_file_objects", return_value={}),
        patch(f"{SERVICE_MOD}.set_llm_context") as set_context,
        patch.object(AssistantService, "_apply_conversation_runtime_overrides", return_value=None),
        patch.object(AssistantService, "drop_missing_context", return_value=[]),
        patch(f"{SERVICE_MOD}.llm_service.get_react_llms", side_effect=_Stop),
    ):
        with pytest.raises(_Stop):
            AssistantService.build_agent(_assistant(), request, MagicMock(id="user-1"), "uuid")

    assert set_context.call_args.args[3] == "haiku"


def test_workflow_assistant_outside_the_cohort_is_swapped():
    assistant = _assistant()
    with (
        _cohort_scope({"haiku"}),
        patch.object(AssistantService, "_load_and_configure_workflow_assistant", return_value=assistant),
        patch(f"{SERVICE_MOD}.logger") as log,
    ):
        log.info.side_effect = _Stop
        with pytest.raises(_Stop):
            AssistantService.build_agent_for_workflow(
                user_input="x",
                user=MagicMock(id="user-1"),
                request_uuid="uuid",
                workflow_assistant=MagicMock(),
                project_name="proj",
                is_global=False,
            )

    assert assistant.llm_model_type == "haiku"


def test_effective_llm_model_outside_the_cohort_shows_the_allowed_model():
    response: dict = {}
    with _cohort_scope({"haiku"}):
        model, source = _resolve_effective_llm_model(_assistant(), response, MagicMock(id="user-1"))

    assert (model, source) == ("haiku", "project_default")
    assert response["llm_model_type"] == "haiku"


def test_effective_llm_model_is_unavailable_when_the_cohort_leaves_no_model():
    response: dict = {}
    with _cohort_scope({"retired"}):
        model, source = _resolve_effective_llm_model(_assistant(), response, MagicMock(id="user-1"))

    assert (model, source) == (None, "unavailable")
    assert response == {
        "effective_llm_model_reason": "None of your cohort's models can be used. "
        "Ask an administrator to update your cohort's models."
    }


def test_ocr_model_outside_the_cohort_is_refused_naming_the_allowed_models():
    from codemie.core.exceptions import ModelNotWhitelistedException
    from codemie.service.tools.toolkit_service import ToolkitService

    with (
        _cohort_scope({"haiku"}),
        patch("codemie.service.tools.toolkit_service.llm_service.get_multimodal_llm_names", return_value=["sonnet"]),
        patch("codemie.service.tools.toolkit_service.get_llm_by_credentials") as build,
    ):
        with pytest.raises(ModelNotWhitelistedException) as exc:
            ToolkitService._build_ocr_model("sonnet", "uuid", project_name="proj", user_id="user-1")

    assert "haiku" in exc.value.details
    build.assert_not_called()


def test_ocr_model_in_the_cohort_is_built():
    from codemie.service.tools.toolkit_service import ToolkitService

    with (
        _cohort_scope({"haiku"}),
        patch("codemie.service.tools.toolkit_service.llm_service.get_multimodal_llm_names", return_value=["haiku"]),
        patch("codemie.service.tools.toolkit_service.get_llm_by_credentials") as build,
    ):
        ToolkitService._build_ocr_model("haiku", "uuid", project_name="proj", user_id="user-1")

    build.assert_called_once()


TOOLS = f"{SERVICE_MOD}.ToolkitService.collect_agent_tools"


def test_chat_tools_are_checked_in_the_assistants_project_and_the_agents_router():
    request = AssistantChatRequest(text="hi", conversation_id="c1")
    with (
        _cohort_scope({"haiku"}),
        patch(f"{SERVICE_MOD}.BedrockOrchestratorService.is_bedrock_assistant", return_value=False),
        patch(f"{SERVICE_MOD}.build_unique_file_objects", return_value={}),
        patch(f"{SERVICE_MOD}.set_llm_context"),
        patch(f"{SERVICE_MOD}.SkillContributionsResolver"),
        patch(f"{SERVICE_MOD}.prepare_skill_workspace"),
        patch.object(AssistantService, "_apply_conversation_runtime_overrides", return_value=None),
        patch.object(AssistantService, "_apply_marketplace_tool_mappings"),
        patch.object(AssistantService, "drop_missing_context", return_value=[]),
        patch(TOOLS, side_effect=_Stop) as tools,
        pytest.raises(_Stop),
    ):
        AssistantService.build_agent(_assistant(), request, MagicMock(id="user-1"), "uuid")

    assert tools.call_args.kwargs["model_check"] == ModelCheck("proj", router="haiku")


@pytest.mark.parametrize(("is_global", "project"), [(False, "workflow-proj"), (True, None)])
def test_workflow_tools_are_checked_in_the_workflows_project(is_global, project):
    assistant = _assistant(tools_tokens_size_limit=None)
    assistant.model_copy.return_value = assistant
    with (
        _cohort_scope({"haiku"}),
        patch.object(AssistantService, "_load_and_configure_workflow_assistant", return_value=assistant),
        patch.object(AssistantService, "prepare_tools_config_from_toolkits", return_value=[]),
        patch.object(AssistantService, "_apply_marketplace_tool_mappings"),
        patch(f"{SERVICE_MOD}.ensure_runs"),
        patch(f"{SERVICE_MOD}.set_llm_context"),
        patch(f"{SERVICE_MOD}.build_unique_file_objects_list", return_value=[]),
        patch(f"{SERVICE_MOD}.prepare_skill_workspace"),
        patch(TOOLS, side_effect=_Stop) as tools,
        pytest.raises(_Stop),
    ):
        AssistantService.build_agent_for_workflow(
            user_input="x",
            user=MagicMock(id="user-1"),
            request_uuid="uuid",
            workflow_assistant=MagicMock(),
            execution_id="e-1",
            project_name="workflow-proj",
            is_global=is_global,
        )

    assert tools.call_args.kwargs["model_check"] == ModelCheck(project, router="haiku")


@pytest.mark.parametrize(
    ("configured", "lists", "reason"),
    [
        pytest.param("retired", {}, "is disabled", id="platform"),
        pytest.param("gpt-4", {"override": ["haiku"]}, "not in your personal model list", id="personal-list"),
        pytest.param("gpt-4", {"listed": ["haiku"]}, "not available in this project", id="project"),
        pytest.param("gpt-4", {}, "not allowed by your cohort", id="cohort"),
    ],
)
def test_effective_llm_model_reason_names_what_refused_the_configured_model(configured, lists, reason):
    response: dict = {}
    with _cohort_scope({"haiku"}, **lists):
        model, _ = _resolve_effective_llm_model(_assistant(llm_model_type=configured), response, MagicMock(id="user-1"))

    assert model == "haiku"
    assert reason in response["effective_llm_model_reason"]
