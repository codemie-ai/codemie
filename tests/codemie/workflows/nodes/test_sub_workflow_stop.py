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

"""A child that stopped for sign-in stops the parent, and the parent keeps the child reference."""

import json
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import MCPAuthenticationRequiredException, UserTokenRequiredException
from codemie.core.workflow_models import WorkflowExecutionStatusEnum
from codemie.workflows.nodes.sub_workflow_node import SubWorkflowNode


@pytest.fixture
def node():
    return SubWorkflowNode(
        callbacks=[],
        workflow_execution_service=MagicMock(),
        thought_queue=MagicMock(),
        workflow_state=MagicMock(),
        node_name="sub_wf",
        execution_id="parent-exec-id",
        workflow_config=MagicMock(),
    )


def _child(output: str):
    return MagicMock(overall_status=WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED, output=output)


def _handle(node, child):
    parent = MagicMock()
    with patch("codemie.workflows.nodes.sub_workflow_node.WorkflowService") as service:
        service.find_workflow_execution_by_id.side_effect = lambda execution_id: (
            child if execution_id == "child-id" else parent
        )
        try:
            node._handle_child_outcome(MagicMock(execution_id="child-id"), MagicMock())
        finally:
            parent.save.assert_not_called()  # the parent row keeps active_sub_execution_id


def test_child_token_stop_raises_the_token_stop_in_the_parent(node):
    payload = {"error": "authentication_required", "cause": "user_token_required", "step_kind": "provider_tool"}

    with pytest.raises(UserTokenRequiredException) as exc_info:
        _handle(node, _child(json.dumps(payload)))

    assert exc_info.value.payload == payload


def test_child_mcp_stop_raises_the_mcp_stop_in_the_parent(node):
    payload = {"error": "authentication_required", "servers": [{"mcp_config_id": "m"}]}

    with pytest.raises(MCPAuthenticationRequiredException) as exc_info:
        _handle(node, _child(json.dumps(payload)))

    assert not isinstance(exc_info.value, UserTokenRequiredException)
    assert exc_info.value.payload == payload


def test_child_stop_with_unreadable_output_still_stops_the_parent(node):
    with pytest.raises(MCPAuthenticationRequiredException):
        _handle(node, _child("not json"))
