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

from codemie.core.workflow_models import WorkflowExecutionStatusEnum
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie.service.assistant_service import AssistantService
from codemie.service.external_agent.kinds import ExternalAgentRefused, RunPath
from codemie.workflows.workflow import WorkflowExecutor
from tests.codemie.service.external_agent.conftest import TEST_KIND_REASON

LOADER = "_load_and_configure_workflow_assistant"
OVERRIDE = "codemie.service.llm.model_availability_service.ModelAvailabilityService.resolve_user_override_model"


class GatePassed(Exception):
    """Raised by the patched override resolver: the build got past the gate."""


def _assistant(type_value):
    assistant = MagicMock(spec=Assistant)
    assistant.id = "assistant-1"
    assistant.name = "ext"
    assistant.type = type_value
    assistant.is_global = False
    return assistant


def _build(assistant):
    user = MagicMock(spec=User)
    user.id = "user-1"
    user.name = "tester"
    with patch.object(AssistantService, LOADER, return_value=assistant):
        return AssistantService.build_agent_for_workflow(
            user_input="hi",
            user=user,
            request_uuid="u-1",
            workflow_assistant=MagicMock(assistant_id="assistant-1"),
        )


def test_refused_kind_raises_before_anything_is_built(refusing_kind):
    kind = refusing_kind(paths=set())
    with patch(OVERRIDE) as resolve:
        with pytest.raises(ExternalAgentRefused) as raised:
            _build(_assistant(kind.name))
    assert str(raised.value) == TEST_KIND_REASON
    resolve.assert_not_called()


def test_kind_running_on_workflow_passes_the_gate(refusing_kind):
    kind = refusing_kind(paths={RunPath.workflow})
    with patch(OVERRIDE, side_effect=GatePassed):
        with pytest.raises(GatePassed):
            _build(_assistant(kind.name))


def test_refused_node_fails_the_execution_with_the_reason(refusing_kind):
    kind = refusing_kind(paths=set())
    with pytest.raises(ExternalAgentRefused) as raised:
        _build(_assistant(kind.name))

    workflow = WorkflowExecutor.__new__(WorkflowExecutor)
    workflow.workflow_execution_service = MagicMock()
    workflow.workflow_execution_service.start_state.return_value = "state-1"
    workflow.thought_queue = MagicMock()
    chunks = []

    workflow._handle_task_exception(raised.value, chunks)

    workflow.workflow_execution_service.finish_state.assert_called_once_with(
        execution_state_id="state-1", output=TEST_KIND_REASON, status=WorkflowExecutionStatusEnum.FAILED
    )
    workflow.workflow_execution_service.fail.assert_called_once_with(
        error_class="ExternalAgentRefused", error_message=TEST_KIND_REASON
    )
