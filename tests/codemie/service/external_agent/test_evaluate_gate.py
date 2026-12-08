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

from unittest.mock import MagicMock, patch

import pytest
from fastapi import BackgroundTasks

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import AssistantEvaluationRequest
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.routers.assistant import execution
from codemie.rest_api.security.user import User
from codemie.service.assistant_service import AssistantService
from codemie.service.assistant_evaluation_service import AssistantEvaluationService
from codemie.service.external_agent.kinds import RunPath
from tests.codemie.service.external_agent.conftest import TEST_KIND_REASON

EXECUTION = "codemie.rest_api.routers.assistant.execution"
EVALUATION = "codemie.service.assistant_evaluation_service"


@pytest.fixture
def user():
    return User(id="user-1", username="tester", name="Tester")


def _assistant(kind):
    assistant = MagicMock(spec=Assistant)
    assistant.id = "assistant-1"
    assistant.project = "p"
    assistant.type = kind.name
    assistant.hedging_config = None
    return assistant


def _evaluate(assistant, user, background_tasks):
    raw_request = MagicMock()
    raw_request.state.uuid = "evaluate-gate-uuid"
    request = AssistantEvaluationRequest(dataset_id="ds", experiment_name="exp")
    with (
        patch(f"{EXECUTION}.get_assistant_by_id_or_raise", return_value=assistant),
        patch(f"{EXECUTION}.check_user_can_access_assistant"),
        patch(f"{EXECUTION}.validate_model_selection"),
        patch(f"{EXECUTION}.AssistantEvaluationService.evaluate_assistant") as service,
    ):
        service.side_effect = lambda **kw: kw["background_tasks"].add_task(lambda: None)
        execution.evaluate_assistant("assistant-1", request, background_tasks, user, raw_request)


def test_a_refused_evaluate_answers_400_with_the_reason_and_schedules_nothing(refusing_kind, user):
    kind = refusing_kind({RunPath.chat})
    background_tasks = BackgroundTasks()

    with pytest.raises(ExtendedHTTPException) as caught:
        _evaluate(_assistant(kind), user, background_tasks)

    assert caught.value.code == 400
    assert caught.value.details == {"reason": TEST_KIND_REASON}
    assert background_tasks.tasks == []


def test_the_evaluation_background_asks_for_evaluate_not_chat(refusing_kind, user):
    kind = refusing_kind({RunPath.evaluate})

    with patch(f"{EVALUATION}.require_langfuse_client") as langfuse:
        langfuse.return_value.get_dataset.return_value.items = []
        AssistantEvaluationService._run_evaluation_task(
            assistant=_assistant(kind),
            dataset_id="ds",
            experiment_name="exp",
            user=user,
            request_uuid="uuid",
            raw_request=MagicMock(),
        )

    langfuse.assert_called_once()


def test_a_refused_evaluate_builds_no_agent(refusing_kind, user):
    kind = refusing_kind(set())
    background_tasks = BackgroundTasks()

    with patch.object(AssistantService, "build_agent_handle") as build, pytest.raises(ExtendedHTTPException) as caught:
        _evaluate(_assistant(kind), user, background_tasks)

    assert caught.value.code == 400
    assert caught.value.details == {"reason": TEST_KIND_REASON}
    assert background_tasks.tasks == []
    build.assert_not_called()
