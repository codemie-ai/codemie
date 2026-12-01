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

import json
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage

from codemie.core.workflow_models import WorkflowExecutionStatusEnum
from codemie.workflows.constants import (
    CONTEXT_STORE_VARIABLE,
    FIRST_STATE_IN_ITERATION,
    ITERATION_NODE_NUMBER_KEY,
    PREVIOUS_EXECUTION_STATE_ID,
    TASK_KEY,
)
from codemie.workflows.exceptions import ContractViolationError
from codemie.workflows.nodes.agent_node import AgentNode
from codemie.workflows.nodes.base_node import BaseNode
from codemie.workflows.nodes.summarize_conversation_node import SummarizeConversationCommandNode
from codemie.workflows.nodes.supervisor_node import SupervisorNode
from codemie.workflows.nodes.tool_node import ToolNode
from codemie.workflows.nodes.transform_node import TransformNode

FLAG = "codemie.workflows.nodes.base_node.runtime_checks_enabled"
INPUT_SCHEMA = json.dumps({"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]})
OUTPUT_SCHEMA = json.dumps({"type": "object", "properties": {"b": {"type": "string"}}, "required": ["b"]})


class _Node(BaseNode):
    def execute(self, state_schema, execution_context):
        return "out"

    def get_task(self, state_schema, *args, **kwargs):
        return "task"


def _make_node(
    input_schema=INPUT_SCHEMA, output_schema=OUTPUT_SCHEMA, aborted=False, output='{"b": "x"}', node_class=_Node
):
    node = node_class.__new__(node_class)
    node.workflow_execution_service = MagicMock()
    node.callbacks = [MagicMock()]
    node.args = ()
    node.kwargs = {}
    node.node_name = "n"
    node.workflow_state = MagicMock(id="s1", input_schema=input_schema, output_schema=output_schema)
    node.execute = MagicMock(return_value="out")
    node.post_process_output = MagicMock(return_value=output)
    node._is_execution_aborted = MagicMock(return_value=aborted)
    node.finalize_and_update_state = MagicMock(return_value={})
    node.checker = MagicMock()
    node._runtime_checker = MagicMock(return_value=node.checker)
    return node


def _run(node, state=None):
    state = {CONTEXT_STORE_VARIABLE: {"k": 1}, **(state or {})}
    return node._run_success_path(state, {}, "es-1", "task", "n")


def test_checks_run_with_context_and_identity():
    node = _make_node()
    state = {PREVIOUS_EXECUTION_STATE_ID: "prev", ITERATION_NODE_NUMBER_KEY: 3}
    with patch(FLAG, return_value=True):
        _run(node, state)
    node.checker.check_input.assert_called_once()
    args = node.checker.check_input.call_args.args
    assert args[1] == {"k": 1}
    assert args[2:] == ("es-1", "prev|0|3")
    node.checker.check_output.assert_called_once()
    assert node.checker.check_output.call_args.args[1] == {"b": "x"}
    assert node.checker.check_output.call_args.args[3] == "prev|0|3"


def test_flag_off_makes_no_checker_calls():
    node = _make_node()
    with patch(FLAG, return_value=False):
        _run(node)
    node._runtime_checker.assert_not_called()


def test_input_check_skipped_without_input_contract_and_output_without_schema():
    node = _make_node(input_schema=None, output_schema="free text")
    with patch(FLAG, return_value=True):
        _run(node)
    node.checker.check_input.assert_not_called()
    node.checker.check_output.assert_not_called()


def test_strict_input_failure_never_executes():
    node = _make_node()
    node.checker.check_input.side_effect = ContractViolationError("input", "s1", [{"field": "a", "message": "m"}])
    with patch(FLAG, return_value=True), pytest.raises(ContractViolationError):
        _run(node)
    node.execute.assert_not_called()
    node.workflow_execution_service.finish_state.assert_not_called()


def test_strict_output_failure_never_finishes_succeeded():
    node = _make_node()
    node.checker.check_output.side_effect = ContractViolationError("output", "s1", [{"field": "b", "message": "m"}])
    with patch(FLAG, return_value=True), pytest.raises(ContractViolationError):
        _run(node)
    node.workflow_execution_service.finish_state.assert_not_called()


def test_strict_output_failure_records_failed_once_with_one_on_node_fail():
    node = _make_node()
    exc = ContractViolationError("output", "s1", [{"field": "b", "message": "m"}])
    node.checker.check_output.side_effect = exc
    node.handle_execution_failure = MagicMock()
    with patch(FLAG, return_value=True):
        try:
            _run(node)
        except ContractViolationError as e:
            # __call__ routes any exception from the success path here
            with pytest.raises(ContractViolationError):
                node._handle_execution_exception(e, "es-1")
    finish = node.workflow_execution_service.finish_state
    assert finish.call_count == 1
    assert finish.call_args.kwargs["status"] == WorkflowExecutionStatusEnum.FAILED
    node.callbacks[0].on_node_fail.assert_called_once()


def test_aborted_execution_skips_output_check():
    node = _make_node(aborted=False)
    node._is_execution_aborted = MagicMock(side_effect=[False, True, True])
    node.checker.check_output.side_effect = ContractViolationError("output", "s1", [])
    with patch(FLAG, return_value=True):
        _run(node)
    node.checker.check_output.assert_not_called()
    assert (
        node.workflow_execution_service.finish_state.call_args.kwargs["status"] == WorkflowExecutionStatusEnum.ABORTED
    )


def _state_with_item():
    return {CONTEXT_STORE_VARIABLE: {"root": 1}, FIRST_STATE_IN_ITERATION: True, TASK_KEY: {"item_field": 2}}


def test_default_context_overlays_item_without_mutating_store():
    node = _make_node()
    state = _state_with_item()
    assert node._readable_input_context(state) == {"root": 1, "item_field": 2}
    assert state[CONTEXT_STORE_VARIABLE] == {"root": 1}


def test_default_context_without_first_state_has_no_item():
    node = _make_node()
    state = _state_with_item()
    state[FIRST_STATE_IN_ITERATION] = False
    assert node._readable_input_context(state) == {"root": 1}


def test_tool_node_ignores_input_key_and_overlays_item():
    node = ToolNode.__new__(ToolNode)
    node._tool_config = MagicMock(input_key="ns")
    assert node._readable_input_context(_state_with_item()) == {"root": 1, "item_field": 2}


def test_agent_node_overlays_item_whatever_placeholder_resolution_says():
    node = AgentNode.__new__(AgentNode)
    node.current_task_key = TASK_KEY
    node.workflow_state = MagicMock(resolve_dynamic_values_in_prompt=True)
    assert node._readable_input_context(_state_with_item()) == {"root": 1, "item_field": 2}
    node.workflow_state = MagicMock(resolve_dynamic_values_in_prompt=False)
    assert node._readable_input_context(_state_with_item()) == {"root": 1, "item_field": 2}


def test_transform_node_never_overlays_item():
    node = TransformNode.__new__(TransformNode)
    assert node._readable_input_context(_state_with_item()) == {"root": 1}


@pytest.mark.parametrize("input_source", ["messages", "user_input", "state_schema"])
def test_transform_input_contract_describes_the_context_whatever_the_transform_reads(input_source):
    """Save-time validation checks a declared input contract against the context for every transform, and rejects a
    field nobody upstream produces; the runtime check reads the same context so the two never disagree."""
    node = TransformNode.__new__(TransformNode)
    node.custom_node = MagicMock(id="t1", config={"input_source": input_source})
    state = {
        CONTEXT_STORE_VARIABLE: {"customer": "from upstream"},
        "messages": [AIMessage(content='{"other": 1}')],
        "user_input": '{"other": 1}',
    }
    assert node._readable_input_context(state) == {"customer": "from upstream"}


def test_preparation_errors_are_skipped_not_raised():
    node = _make_node()
    node._readable_input_context = MagicMock(side_effect=RuntimeError("boom"))
    with patch(FLAG, return_value=True):
        _run(node)
    node.checker.check_input.assert_not_called()
    node.execute.assert_called_once()


def test_output_parse_errors_are_skipped_not_raised():
    node = _make_node()
    with (
        patch(FLAG, return_value=True),
        patch("codemie.workflows.nodes.base_node.parse_from_string_representation", side_effect=RuntimeError("boom")),
    ):
        _run(node)
    node.checker.check_output.assert_not_called()


def test_output_check_sees_the_list_of_dicts_merged_like_the_context_write():
    node = _make_node(output='[{"b": "x"}, {"c": 1}]')
    with patch(FLAG, return_value=True):
        _run(node)
    assert node.checker.check_output.call_args.args[1] == {"b": "x", "c": 1}


def test_output_check_keeps_a_list_without_dicts_as_not_an_object():
    node = _make_node(output="[1]")
    with patch(FLAG, return_value=True):
        _run(node)
    assert node.checker.check_output.call_args.args[1] == [1]


def test_abort_is_read_once_after_post_processing():
    node = _make_node()
    with patch(FLAG, return_value=True):
        _run(node)
    assert node._is_execution_aborted.call_count == 2  # before the run and once after the output


@pytest.mark.parametrize("node_class", [SupervisorNode, SummarizeConversationCommandNode])
def test_a_fixed_output_node_never_checks_its_declared_output_contract(node_class):
    """Save-time validation ignores an output contract on these kinds, so a run must not judge their text by it."""
    node = _make_node(node_class=node_class, output="Supervisor decision: - Next action: FINISH")
    with patch(FLAG, return_value=True):
        _run(node)
    node.checker.check_output.assert_not_called()


def test_a_node_with_the_same_text_output_still_checks_its_declared_output_contract():
    node = _make_node(output="Supervisor decision: - Next action: FINISH")
    with patch(FLAG, return_value=True):
        _run(node)
    node.checker.check_output.assert_called_once()
