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

"""Where the saved checkpoint stands after a step stops the run for authentication.

Real BaseNode, real routing (evaluate_conditional_route, as _handle_single_state wires it), real CheckpointSaver.
"""

from unittest.mock import MagicMock

import pytest
from langchain_core.messages import HumanMessage
from langgraph.graph import END, StateGraph

from codemie.core.exceptions import MCPAuthenticationRequiredException
from codemie.core.workflow_models import WorkflowNextState, WorkflowState
from codemie.workflows.checkpoint_saver import CheckpointSaver
from codemie.workflows.models import AgentMessages
from codemie.workflows.nodes.base_node import BaseNode
from codemie.workflows.utils.utils import evaluate_conditional_route
from tests.codemie.workflows.test_checkpoint_execution import (  # noqa: F401
    config_for,
    create_execution,
    memory_workflow_db,
)

NAMES = ["step_1", "step_2", "step_3"]


def _service():
    service = MagicMock()
    service.start_state.return_value = "state-1"
    service.ownership.stopped = False
    return service


def _node_class(calls, needs_token):
    class _Node(BaseNode[AgentMessages]):
        def execute(self, state_schema, execution_context):
            calls.append(self.node_name)
            if self.node_name == "step_2" and needs_token["active"]:
                raise MCPAuthenticationRequiredException({"error": "authentication_required", "servers": []})
            return f"out-{self.node_name}"

        def get_task(self, state_schema, *args, **kwargs):
            return f"task {self.node_name}"

    return _Node


def _graph(execution_id, calls, needs_token):
    builder = StateGraph(AgentMessages)
    node_cls = _node_class(calls, needs_token)
    for index, name in enumerate(NAMES):
        following = NAMES[index + 1] if index + 1 < len(NAMES) else "end"
        state = WorkflowState(id=name, custom_node_id="x", next=WorkflowNextState(state_id=following))
        builder.add_node(
            name,
            node_cls(
                callbacks=[],
                workflow_execution_service=_service(),
                thought_queue=MagicMock(),
                node_name=name,
                execution_id=execution_id,
                workflow_state=state,
            ),
        )
        target = following if following != "end" else END
        builder.add_conditional_edges(
            name,
            lambda s, _st=state: evaluate_conditional_route(s, _st, False),
            {target: target, name: name},
        )
    builder.set_entry_point("step_1")
    return builder.compile(checkpointer=CheckpointSaver())


def test_mcp_stop_keeps_the_step_next_and_resume_runs_only_the_rest(memory_workflow_db):  # noqa: F811
    """The MCP stop leaves the node: the graph stops, step_2 stays next, step_3 does not run."""
    execution_id = create_execution()
    calls: list[str] = []
    needs_token = {"active": True}
    graph = _graph(execution_id, calls, needs_token)
    config = config_for(execution_id)

    with pytest.raises(MCPAuthenticationRequiredException):
        list(graph.stream({"messages": [HumanMessage(content="seed")], "context_store": {}}, config, durability="sync"))

    assert calls == ["step_1", "step_2"]
    assert graph.get_state(config).next == ("step_2",)

    needs_token["active"] = False
    calls.clear()
    list(graph.stream(None, config, durability="sync"))

    assert calls == ["step_2", "step_3"]
    assert graph.get_state(config).next == ()
