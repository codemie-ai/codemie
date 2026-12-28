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

"""User model override resolution in state processor, summarize and result finalizer nodes."""

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

import pytest

from codemie.configs.llm_config import LLMModel, ModelStatus
from codemie.core.exceptions import CohortAccessUnavailableException, NoAllowedModelException
from codemie.core.workflow_models import WorkflowAssistant
from codemie.service.cohort.cohort_access_reader import CohortLimit
from codemie.service.llm.model_access_context import model_access_scope
from codemie.service.llm.model_check import ModelCheck
from codemie.service.llm_service.llm_service import LLMService, llm_service
from codemie.workflows.nodes.agent_node import AgentNode
from codemie.workflows.nodes.result_finalizer_node import ResultFinalizerNode
from codemie.workflows.nodes.state_processor_node import StateProcessorNode
from codemie.workflows.nodes.summarize_conversation_node import (
    SummarizeConversationCommandNode,
    SummarizeConversationNode,
)

SERVICE = "codemie.workflows.nodes.base_node.ModelAvailabilityService"


def _node(cls, is_global=False, user_id="user-1"):
    node = object.__new__(cls)
    node.workflow_config = Mock(project="demo", is_global=is_global, default_model="cfg-model")
    node.kwargs = {"user": Mock(id=user_id)} if user_id else {}
    node.execution_id = "exec"
    node.node_name = "n"
    node.thought_queue = Mock()
    return node


def test_user_override_model_passes_user_project_and_global_flag():
    node = _node(StateProcessorNode, is_global=True)
    with patch(SERVICE) as service:
        service.resolve_user_override_model.return_value = "m"
        assert node.resolve_user_override_model("req") == "m"
    service.resolve_user_override_model.assert_called_once_with(
        requested_model="req", user_id="user-1", project_name="demo", is_global=True
    )


def test_user_override_model_is_none_without_workflow_config():
    node = _node(StateProcessorNode)
    node.workflow_config = None
    assert node.resolve_user_override_model("req") is None


def test_state_processor_uses_user_override_model():
    node = _node(StateProcessorNode)
    with patch(SERVICE) as service:
        service.resolve_user_override_model.return_value = "user-model"
        assert node._resolve_actual_model(Mock(model="gpt-4")) == "user-model"
        service.resolve_model_for_execution.assert_not_called()


def test_state_processor_falls_back_to_project_logic_without_override():
    node = _node(StateProcessorNode)
    with patch(SERVICE) as service:
        service.resolve_user_override_model.return_value = None
        service.resolve_model_for_execution.return_value = ("project-model", True)
        assert node._resolve_actual_model(Mock(model="gpt-4")) == "project-model"


def test_finalizer_uses_user_override_model():
    node = _node(ResultFinalizerNode)
    node.node_name = "result_finalizer"
    node.request_id = "req"
    with (
        patch(SERVICE) as service,
        patch("codemie.workflows.nodes.result_finalizer_node.get_messages_from_state_schema", return_value=[]),
        patch("codemie.workflows.nodes.result_finalizer_node.get_llm_by_credentials") as get_llm,
    ):
        service.resolve_user_override_model.return_value = "user-model"
        get_llm.return_value.invoke.return_value = Mock(content="done")
        node.execute({}, {})
    assert get_llm.call_args.kwargs["llm_model"] == "user-model"
    service.resolve_user_override_model.assert_called_once_with(
        requested_model="cfg-model", user_id="user-1", project_name="demo", is_global=False
    )
    service.resolve_model_for_execution.assert_not_called()


def test_finalizer_without_override_uses_project_resolution():
    node = _node(ResultFinalizerNode)
    node.node_name = "result_finalizer"
    node.request_id = "req"
    with (
        patch(SERVICE) as service,
        patch("codemie.workflows.nodes.result_finalizer_node.get_messages_from_state_schema", return_value=[]),
        patch("codemie.workflows.nodes.result_finalizer_node.get_llm_by_credentials") as get_llm,
    ):
        service.resolve_user_override_model.return_value = None
        service.resolve_model_for_execution.return_value = ("project-model", False)
        get_llm.return_value.invoke.return_value = Mock(content="done")
        node.execute({}, {})
    assert get_llm.call_args.kwargs["llm_model"] == "project-model"


@pytest.mark.parametrize("override_model,expected", [("user-model", "user-model"), (None, "project-model")])
def test_summarize_resolution_prefers_user_override_model(override_model, expected):
    node = _node(SummarizeConversationCommandNode)
    with patch(SERVICE) as service:
        service.resolve_user_override_model.return_value = override_model
        service.resolve_model_for_execution.return_value = ("project-model", False)
        assert node._resolve_model_for_summarization("requested") == expected
    service.resolve_user_override_model.assert_called_once_with(
        requested_model="requested", user_id="user-1", project_name="demo", is_global=False
    )


def _execute_summarize_conversation_node(node):
    with (
        patch("codemie.workflows.nodes.summarize_conversation_node.get_messages_from_state_schema", return_value=[]),
        patch("codemie.workflows.nodes.summarize_conversation_node.get_llm_by_credentials") as get_llm,
    ):
        get_llm.return_value.invoke.return_value = Mock(content="summary")
        node.execute({}, {})
    return get_llm.call_args.kwargs["llm_model"]


def test_summarize_conversation_node_uses_user_override_model_over_project_resolution():
    node = _node(SummarizeConversationNode)
    node.request_id = "req"
    with patch(SERVICE) as service:
        service.resolve_user_override_model.return_value = "user-model"
        llm_model = _execute_summarize_conversation_node(node)

    assert llm_model == "user-model"
    service.resolve_user_override_model.assert_called_once_with(
        requested_model="cfg-model", user_id="user-1", project_name="demo", is_global=False
    )
    service.resolve_model_for_execution.assert_not_called()


def test_summarize_conversation_node_without_override_uses_project_resolution():
    node = _node(SummarizeConversationNode)
    node.request_id = "req"
    with patch(SERVICE) as service:
        service.resolve_user_override_model.return_value = None
        service.resolve_model_for_execution.return_value = ("project-model", False)
        llm_model = _execute_summarize_conversation_node(node)

    assert llm_model == "project-model"
    assert service.resolve_model_for_execution.call_args.kwargs["requested_model"] == "cfg-model"


MA = "codemie.service.llm.model_access"
MAS = "codemie.service.llm.model_availability_service"
CTX = "codemie.service.llm.model_access_context"


@pytest.fixture
def demo():
    """Project "demo" and a user whose cohort has only haiku; the test sets the list, the override and the cohort."""
    state = SimpleNamespace(allowed=None, default=None, override=None, cohort={"haiku"}, broken=False)
    catalog = [
        LLMModel(base_name=name, deployment_name=f"{name}-dep", enabled=True, status=ModelStatus.ENABLED)
        for name in ("haiku", "sonnet", "opus")
    ]

    def project(name):
        if state.broken:
            raise RuntimeError("db down")
        return SimpleNamespace(id=name, name=name, allowed_models=state.allowed, default_model=state.default)

    def cohort(_user_id):
        if state.cohort == "unreadable":
            raise RuntimeError("db down")
        return CohortLimit(frozenset(state.cohort)) if state.cohort is not None else None

    with ExitStack() as stack:
        for context in (
            patch(f"{MA}.customer_config", is_feature_enabled=Mock(return_value=True)),
            patch(f"{MAS}.customer_config", is_feature_enabled=Mock(return_value=True)),
            patch(f"{CTX}.customer_config", is_feature_enabled=Mock(return_value=True)),
            patch(f"{CTX}.cohort_list_for_user", side_effect=cohort),
            patch(f"{MA}.has_project_access", return_value=True),
            patch(f"{MA}.load_user_override", side_effect=lambda *_: state.override),
            patch(f"{MAS}.load_user_override", side_effect=lambda *_: state.override),
            patch(f"{MA}.BaseMonitoringService.send_count_metric"),
            patch(f"{MAS}.BaseMonitoringService.send_count_metric"),
            patch(f"{MAS}.Application.get_by_id", side_effect=project),
            patch.object(llm_service, "get_all_llm_model_info", return_value=catalog),
            patch.object(llm_service, "get_llm_routers", return_value=[]),
            patch.object(LLMService, "default_llm_model", new_callable=PropertyMock, return_value="haiku"),
            model_access_scope("user-1"),
        ):
            stack.enter_context(context)
        yield state


def _state_processor_model(requested, **node_fields):
    return _node(StateProcessorNode, **node_fields)._resolve_actual_model(Mock(model=requested))


def _agent_node_model(requested):
    """The agent node resolves with fail_open: a failed resolution keeps the requested model."""
    assistant = WorkflowAssistant(id="a", assistant_id="a-1", model=requested)
    return _node(AgentNode)._resolve_workflow_assistant_model(assistant).model


class TestCohortBackstopInNodes:
    """For a cohort-limited user a node takes the model the workflow's project allows, in one resolution."""

    @pytest.mark.parametrize("resolve", [_state_processor_model, _agent_node_model])
    def test_a_listed_model_outside_the_cohort_is_kept(self, demo, resolve):
        demo.allowed, demo.default = ["sonnet", "opus"], "sonnet"

        assert resolve("opus") == "opus"

    @pytest.mark.parametrize("resolve", [_state_processor_model, _agent_node_model])
    def test_a_model_outside_the_list_gets_the_project_default(self, demo, resolve):
        demo.allowed, demo.default = ["opus", "sonnet"], "sonnet"

        assert resolve("haiku") == "sonnet"

    def test_a_personal_override_decides_alone(self, demo):
        demo.allowed, demo.default = ["sonnet"], "sonnet"
        demo.override = SimpleNamespace(allowed_models=["opus"], default_model="opus")

        assert _state_processor_model("sonnet") == "opus"

    def test_an_override_with_only_dead_models_is_ignored(self, demo):
        demo.allowed, demo.default = ["sonnet"], "sonnet"
        demo.override = SimpleNamespace(allowed_models=["retired"], default_model="retired")

        assert _state_processor_model("haiku") == "sonnet"

    def test_a_global_workflow_uses_the_cohort(self, demo):
        demo.allowed, demo.default = ["sonnet"], "sonnet"

        assert _state_processor_model("sonnet", is_global=True) == "haiku"

    def test_no_cohort_limit_leaves_the_result_unchanged(self, demo):
        demo.cohort = None
        demo.allowed, demo.default = ["sonnet"], "sonnet"
        project_model = _state_processor_model("opus")
        demo.override = SimpleNamespace(allowed_models=["opus"], default_model="opus")

        assert (project_model, _state_processor_model("sonnet")) == ("sonnet", "opus")

    @pytest.mark.parametrize("resolve", [_state_processor_model, _agent_node_model])
    @pytest.mark.parametrize(
        ("allowed", "message"),
        [
            ([], "Project 'demo' allows no models: its model list is empty"),
            (
                ["retired"],
                "Project 'demo' allows no models: every model on its list is disabled or no longer available",
            ),
        ],
        ids=["empty_list", "dead_models"],
    )
    def test_a_project_without_a_usable_model_stops_the_node(self, demo, resolve, allowed, message):
        demo.allowed, demo.default = allowed, "retired"

        with pytest.raises(NoAllowedModelException) as caught:
            resolve("haiku")

        assert caught.value.message == message

    @pytest.mark.parametrize("resolve", [_state_processor_model, _agent_node_model])
    def test_an_unreadable_cohort_does_not_matter_where_the_project_list_decides(self, demo, resolve):
        demo.cohort = "unreadable"
        demo.allowed, demo.default = ["sonnet", "opus"], "sonnet"

        assert resolve("opus") == "opus"

    def test_an_unreadable_cohort_is_a_retryable_refusal_where_it_decides(self, demo):
        demo.cohort = "unreadable"

        with pytest.raises(CohortAccessUnavailableException) as caught:
            _state_processor_model("opus")

        assert caught.value.code == 503

    def test_a_broken_project_is_a_retryable_refusal(self, demo):
        demo.broken = True

        with pytest.raises(CohortAccessUnavailableException) as caught:
            _state_processor_model("sonnet")

        assert caught.value.code == 503

    def test_a_broken_project_keeps_the_requested_model_where_the_node_continues(self, demo):
        demo.broken = True

        assert _agent_node_model("sonnet") == "sonnet"

    def test_the_final_check_keeps_the_model_a_state_processor_resolved(self, demo):
        demo.allowed, demo.default = ["sonnet", "opus"], "sonnet"
        node = _node(StateProcessorNode)
        node.request_id = "req"
        custom_node = SimpleNamespace(model="opus", config={"output_template": ""})
        with (
            patch.object(node, "_fetch_states", return_value=[]),
            patch("codemie.enterprise.litellm.get_litellm_chat_model") as provider,
        ):
            node.execute({}, {"custom_node": custom_node})

        assert provider.call_args.kwargs["llm_model_details"].base_name == "opus"


class TestModelCheck:
    @pytest.mark.parametrize(("is_global", "expected"), [(False, ModelCheck("demo")), (True, ModelCheck())])
    def test_a_node_checks_models_in_the_workflows_project(self, is_global, expected):
        assert _node(StateProcessorNode, is_global=is_global).model_check == expected

    def test_a_node_without_a_workflow_config_has_no_check(self):
        node = _node(StateProcessorNode)
        node.workflow_config = None

        assert node.model_check is None

    @pytest.mark.parametrize("summarize", ["_summarize_single", "_summarize_in_batches"])
    def test_a_history_summary_is_built_with_the_workflows_project(self, summarize):
        node = _node(SummarizeConversationCommandNode)
        node.request_id = "req"
        with patch("codemie.workflows.nodes.summarize_conversation_node.get_llm_by_credentials") as get_llm:
            getattr(node, summarize)([], "opus")

        get_llm.assert_called_once_with(request_id="req", llm_model="opus", model_check=ModelCheck("demo"))
