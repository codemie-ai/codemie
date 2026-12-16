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

"""The stop payload is cleared from the output of a resumed run, also when it was serialised again."""

from unittest.mock import MagicMock, patch

from codemie.core.workflow_models import WorkflowExecutionStatusEnum
from codemie.service.workflow_execution.stop_output import clear_output_of_resolved_stop

PAYLOAD = '{"error": "authentication_required", "cause": "user_token_required"}'


def _clear(output: str, state_output: str, state_status=WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED):
    execution = MagicMock(output=output)
    state = MagicMock(status=state_status, output=state_output)
    with patch(
        "codemie.service.workflow_execution.stop_output.WorkflowExecutionState.get_all_by_fields",
        return_value=[state],
    ):
        clear_output_of_resolved_stop(execution, "exec-1")
    return execution.output


def test_same_text_is_cleared():
    assert _clear(PAYLOAD, PAYLOAD) is None


def test_reserialised_payload_is_cleared():
    assert _clear('{"cause":"user_token_required","error":"authentication_required"}', PAYLOAD) is None


def test_other_output_is_kept():
    assert _clear("edited", PAYLOAD) == "edited"


MCP_PAYLOAD = '{"error": "authentication_required", "servers": []}'


def test_mcp_payload_without_cause_is_cleared_when_a_stop_state_holds_it():
    assert _clear(MCP_PAYLOAD, MCP_PAYLOAD) is None


def test_mcp_shaped_output_of_a_state_that_is_not_a_stop_is_kept():
    assert _clear(MCP_PAYLOAD, MCP_PAYLOAD, WorkflowExecutionStatusEnum.SUCCEEDED) == MCP_PAYLOAD


def test_token_payload_is_cleared_by_its_cause():
    assert _clear(PAYLOAD, "other", WorkflowExecutionStatusEnum.SUCCEEDED) is None
