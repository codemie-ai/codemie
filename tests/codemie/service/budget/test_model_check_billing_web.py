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

"""Who pays for a web run of a cohort-limited user whose model every source allows (EPMCDME-19241, AC26)."""

from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from codemie.configs import config
from codemie.configs.llm_config import LLMModel, LLMProvider, ModelStatus
from codemie.core.constants import HEADER_CODEMIE_TAGGING_PROJECT
from codemie.core.dependecies import litellm_context
from codemie.core.models import AssistantChatRequest, ToolCallPolicy
from codemie.core.workflow_models import WorkflowAssistant
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.settings import LiteLLMCredentials
from codemie.rest_api.security.user import User
from codemie.service.assistant_service import AssistantService
from codemie.service.budget.budget_enums import BudgetCategory
from codemie.service.cohort.cohort_access_reader import CohortLimit
from codemie.service.llm.model_access_context import model_access_scope
from codemie.service.llm_service.llm_service import LLMService, llm_service
from codemie.service.tools.agent_tools_result import AgentToolsResult
from codemie.service.user.user_by_id_loader import UserLookup

LLM = "codemie.service.llm"
SERVICE = "codemie.service.assistant_service"
CONTEXT = "codemie.service.llm_service.utils"
AGENT = "codemie.agents.langgraph_agent"

MODEL = "gpt-4.1"
USER_ID = "7b0f2c1e-3d5a-4f6b-8c9d-0e1f2a3b4c5d"
OWN_KEY = LiteLLMCredentials(api_key="own-key", url="https://litellm.test")

ASSISTANT_PROJECT_PAYS = {
    "current_project": "team-a",
    "budget_fallback_from": None,
    "budget_fallback_kind": None,
    "credentials": None,
    "tagging_project": "team-a",
}
DEFAULT_PROJECT_PAYS = {
    "current_project": "team-d",
    "budget_fallback_from": "team-a",
    "budget_fallback_kind": "default_project",
    "credentials": None,
    "tagging_project": "team-d",
}
PERSONAL_BUDGET_PAYS = {
    "current_project": "alice@example.com",
    "budget_fallback_from": "team-a",
    "budget_fallback_kind": "personal",
    "credentials": None,
    "tagging_project": "alice@example.com",
}
PERSONAL_KEY_PAYS = {**ASSISTANT_PROJECT_PAYS, "credentials": OWN_KEY}


@pytest.fixture
def user() -> User:
    with patch.object(config, "ENV", "dev"):
        return User(
            id=USER_ID,
            username="alice",
            email="alice@example.com",
            project_names=["team-a", "team-w", "team-d", "alice@example.com"],
            default_project="team-d",
        )


@pytest.fixture(autouse=True)
def model_access(user):
    """A limited user whose cohort and project lists all allow the model."""
    catalog = [
        LLMModel(
            base_name=MODEL,
            deployment_name=MODEL,
            enabled=True,
            status=ModelStatus.ENABLED,
            provider=LLMProvider.AZURE_OPENAI,
        )
    ]
    enabled = MagicMock()
    enabled.is_feature_enabled.return_value = True

    def project(name):
        return SimpleNamespace(name=name, id=name, allowed_models=[MODEL], default_model=MODEL)

    with ExitStack() as stack:
        for context in (
            patch(f"{LLM}.model_access.customer_config", enabled),
            patch(f"{LLM}.model_availability_service.customer_config", enabled),
            patch(f"{LLM}.model_access_context.customer_config", enabled),
            patch(
                f"{LLM}.model_access_context.cohort_list_for_user",
                return_value=CohortLimit(frozenset({MODEL}), (MODEL,)),
            ),
            patch(f"{LLM}.model_access.load_user_override", return_value=None),
            patch(f"{LLM}.model_availability_service.load_user_override", return_value=None),
            patch("codemie.core.models.Application.get_by_id", side_effect=project),
            patch("codemie.service.user.user_by_id_loader.load_user_by_id", return_value=UserLookup(user, True)),
            patch("codemie.clients.postgres.get_session", return_value=MagicMock()),
            patch.object(llm_service, "get_all_llm_model_info", return_value=catalog),
            patch.object(llm_service, "get_all_embedding_model_info", return_value=[]),
            patch.object(llm_service, "get_llm_routers", return_value=[]),
            patch.object(llm_service, "get_all_routers", return_value=[]),
            patch.object(LLMService, "default_llm_model", new_callable=PropertyMock, return_value=MODEL),
            model_access_scope(USER_ID),
        ):
            stack.enter_context(context)
        yield


@pytest.fixture(autouse=True)
def assistant_storage():
    """The saved team-a assistant without tools, skills, files or history."""
    saved = Assistant(
        id="a-1",
        name="helper",
        description="helper",
        system_prompt="prompt",
        project="team-a",
        llm_model_type=MODEL,
        toolkits=[],
    )
    permissions = MagicMock(tool_call_policy=ToolCallPolicy.AUTO_APPROVE)
    with ExitStack() as stack:
        for context in (
            patch(f"{SERVICE}.Assistant.get_by_id", return_value=saved),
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
        ):
            stack.enter_context(context)
        yield saved


def _chat(assistant: Assistant, user: User) -> None:
    AssistantService.build_agent(
        assistant=assistant, request=AssistantChatRequest(text="hi"), user=user, request_uuid="r-1"
    )


def _workflow(_assistant: Assistant, user: User) -> None:
    AssistantService.build_agent_for_workflow(
        user_input="hi",
        user=user,
        request_uuid="r-1",
        workflow_assistant=WorkflowAssistant(id="node", assistant_id="a-1"),
        execution_id="e-1",
        project_name="team-w",
    )


def _global_workflow(_assistant: Assistant, user: User) -> None:
    AssistantService.build_agent_for_workflow(
        user_input="hi",
        user=user,
        request_uuid="r-1",
        workflow_assistant=WorkflowAssistant(id="node", assistant_id="a-1"),
        execution_id="e-1",
        project_name="team-w",
        is_global=True,
    )


def _charge(run, assistant: Assistant, user: User, *, funded: set[str], key_project: str | None) -> tuple[str, dict]:
    """Build the agent of one run; return the model it was given and everything that says who pays."""

    def probe(project, _user_id):
        return {BudgetCategory.PLATFORM} if project in funded else set()

    def own_key(*, project_name, **_kwargs):
        return OWN_KEY if key_project is not None and project_name == key_project else None

    with (
        patch(f"{CONTEXT}.SettingsService") as settings,
        patch(f"{CONTEXT}.config.LLM_PROXY_MODE", "lite_llm"),
        patch("codemie.enterprise.litellm.dependencies.is_litellm_enabled", return_value=True),
        patch("codemie.enterprise.litellm.dependencies.get_premium_username", return_value=None),
        patch("codemie.enterprise.litellm.llm_factory._probe_direct_project_budget_scopes", side_effect=probe),
        patch("codemie.enterprise.litellm.get_litellm_chat_model", return_value=None),
        patch(f"{AGENT}.create_smart_react_agent") as graph,
    ):
        settings.get_litellm_creds.side_effect = own_key
        settings.retrieve_setting.return_value = MagicMock(setting_type="user", is_global=True)
        settings.get_dial_creds.return_value = None
        run(assistant, user)

    model = graph.call_args.kwargs["model"]
    context = litellm_context.get()
    return model.model_name, {
        "current_project": context.current_project,
        "budget_fallback_from": context.budget_fallback_from,
        "budget_fallback_kind": context.budget_fallback_kind,
        "credentials": context.credentials,
        "tagging_project": model.default_headers[HEADER_CODEMIE_TAGGING_PROJECT],
    }


@pytest.mark.parametrize(
    "run",
    [
        pytest.param(_chat, id="chat"),
        pytest.param(_workflow, id="workflow_of_team_w"),
        pytest.param(_global_workflow, id="global_workflow"),
    ],
)
@pytest.mark.parametrize(
    "funded, key_project, expected",
    [
        pytest.param({"team-a", "team-w", "team-d"}, None, ASSISTANT_PROJECT_PAYS, id="all_funded"),
        pytest.param({"team-w", "team-d"}, None, DEFAULT_PROJECT_PAYS, id="assistant_project_unfunded"),
        pytest.param({"team-w"}, None, PERSONAL_BUDGET_PAYS, id="only_workflow_project_funded"),
        pytest.param({"team-a", "team-w"}, "team-a", PERSONAL_KEY_PAYS, id="key_in_assistant_project"),
        pytest.param({"team-a", "team-w"}, "team-w", ASSISTANT_PROJECT_PAYS, id="key_in_workflow_project"),
    ],
)
def test_a_run_of_a_team_a_assistant_is_charged_as_that_assistant(
    run, funded, key_project, expected, assistant_storage, user
):
    model, charge = _charge(run, assistant_storage, user, funded=funded, key_project=key_project)

    assert model == "gpt-4.1"
    assert charge == expected
