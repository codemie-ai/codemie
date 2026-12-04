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

"""ToolNode hands the run's user input to a tool that asked for it (``pass_user_input``).

The seam under test is the real ``ToolNode._execute_regular_tool``; the tool lookup and the virtual assistant are
replaced, and no LLM is involved.
"""

from unittest.mock import Mock, patch

import pytest

from codemie.core.workflow_models import WorkflowConfig, WorkflowNextState, WorkflowState, WorkflowTool
from codemie.workflows.constants import CONTEXT_STORE_VARIABLE, MESSAGES_VARIABLE, USER_INPUT
from codemie.workflows.nodes.tool_node import ToolNode

SENTINEL = "SECRET-PROMPT-SENTINEL"


class _FakeTool:
    args_schema: dict = {}

    def __init__(self, with_field: bool = True) -> None:
        if with_field:
            self.user_input = None
        self.seen_user_input = "unset"

    def execute(self, **_: object) -> str:
        self.seen_user_input = getattr(self, "user_input", "missing")
        return "ok"


def _node(pass_user_input: bool | None) -> ToolNode:
    kwargs = {} if pass_user_input is None else {"pass_user_input": pass_user_input}
    tool_config = WorkflowTool(id="tool_1", tool="code_executor", tool_args={}, **kwargs)
    workflow_config = Mock(spec=WorkflowConfig)
    workflow_config.project = "p"
    workflow_config.tools = [tool_config]
    workflow_config.is_global = False
    workflow_config.created_by = None
    user = Mock()
    user.id = "user_1"
    state = WorkflowState(id="tool_node", task="t", next=WorkflowNextState(state_id="next"), tool_id="tool_1")
    return ToolNode(
        callbacks=[Mock()],
        workflow_execution_service=Mock(),
        thought_queue=Mock(),
        workflow_state=state,
        workflow_config=workflow_config,
        user=user,
        execution_id="exec_1",
    )


def _run(node: ToolNode, tool: _FakeTool, state_schema: dict) -> None:
    with (
        patch("codemie.workflows.nodes.tool_node.VirtualAssistantService") as assistants,
        patch("codemie.workflows.nodes.tool_node.ToolkitService"),
        patch("codemie.workflows.nodes.tool_node.ToolsService") as tools_service,
        patch("codemie.workflows.nodes.tool_node.process_values", return_value={}),
    ):
        assistants.create_from_tool_config.return_value = Mock(id="va")
        tools_service.find_tool_from_config.return_value = tool
        try:
            node._execute_regular_tool(state_schema)
        finally:
            assistants.delete.assert_called_once_with("va")


def _state(user_input: object = SENTINEL) -> dict:
    state: dict = {CONTEXT_STORE_VARIABLE: {}, MESSAGES_VARIABLE: []}
    if user_input is not None:
        state[USER_INPUT] = user_input
    return state


def test_flag_defaults_to_false() -> None:
    assert WorkflowTool(id="t", tool="code_executor").pass_user_input is False


def test_flag_true_assigns_user_input_to_tool() -> None:
    tool = _FakeTool()
    _run(_node(True), tool, _state("hello"))
    assert tool.seen_user_input == "hello"


def test_flag_false_leaves_user_input_untouched() -> None:
    tool = _FakeTool()
    _run(_node(False), tool, _state("hello"))
    assert tool.seen_user_input is None


def test_missing_user_input_becomes_empty_string() -> None:
    tool = _FakeTool()
    _run(_node(True), tool, _state(None))
    assert tool.seen_user_input == ""


def test_tool_without_field_fails_without_leaking_prompt() -> None:
    tool = _FakeTool(with_field=False)
    with pytest.raises(ValueError) as exc:
        _run(_node(True), tool, _state(SENTINEL))
    assert SENTINEL not in str(exc.value)
    assert tool.seen_user_input == "unset"


def test_flag_in_yaml_schema_is_boolean() -> None:
    from pathlib import Path

    import codemie.workflows as workflows_pkg

    text = (Path(workflows_pkg.__file__).parent / "execution_config_schema.yaml").read_text()
    assert "pass_user_input: {type: boolean}" in text
