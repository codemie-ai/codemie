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

"""EPMCDME-16172: the final answer of a LangGraph run gets the link warning once (stream and generate paths)."""

from unittest.mock import Mock, PropertyMock, patch

from langchain_core.messages import HumanMessage, ToolMessage

from codemie.agents.langgraph_agent import LangGraphAgent
from codemie.service.file_service.link_check import WARNING_LINE, storage_file_exists

TOOL_LINK = "sandbox:/v1/files/abcDEF123456"
ALTERED_LINK = "sandbox:/v1/files/abcDEF123457"


def _make_agent(final_answer):
    agent = object.__new__(LangGraphAgent)
    agent.subagents = []
    agent.tree_requires_confirmation = False
    agent._last_subassistant_answer = None
    agent._event_adapter = Mock()
    agent._checkpointed_messages = Mock(return_value=None)
    agent._consume_stream_chunk = Mock(return_value=(final_answer, False, False))
    agent._finalize_stream_result = Mock()
    agent.agent_executor = Mock()
    agent.agent_executor.stream.return_value = iter([("updates", {})])
    return agent


def _inputs():
    return {
        "messages": [
            HumanMessage(content="make a file"),
            ToolMessage(content=f"created {TOOL_LINK}", tool_call_id="t1"),
        ]
    }


def test_altered_link_gets_warning_in_final_answer():
    agent = _make_agent(f"Here: [file]({ALTERED_LINK})")

    result = agent._stream_graph(_inputs(), config={}, chunks_collector=[])

    assert result.endswith(WARNING_LINE)
    agent._finalize_stream_result.assert_called_once_with(result)


def test_final_answer_check_probes_storage_for_near_matches():
    agent = _make_agent(f"Here: [file]({TOOL_LINK})")

    with patch("codemie.agents.langgraph_agent.append_link_warning", side_effect=lambda a, *_, **__: a) as check:
        agent._stream_graph(_inputs(), config={}, chunks_collector=[])

    assert check.call_args.kwargs["file_exists"] is storage_file_exists


def test_identical_link_leaves_answer_unchanged():
    answer = f"Here: [file]({TOOL_LINK})"
    agent = _make_agent(answer)

    assert agent._stream_graph(_inputs(), config={}, chunks_collector=[]) == answer


def test_generate_and_stream_entry_points_carry_warning():
    agent = _make_agent(f"Here: [file]({ALTERED_LINK})")
    agent._get_run_config = Mock(return_value={})
    agent._get_inputs = Mock(return_value=_inputs())
    agent._build_generation_result = Mock(side_effect=lambda output, **kw: output)
    agent.agent_name = "a"
    agent.user = Mock()
    agent.llm_model = "m"
    agent.assistant = None
    agent._serialize_inputs_for_log = Mock(return_value="")
    agent._serialize_response_for_log = Mock(return_value="")
    with (
        patch("codemie.agents.langgraph_agent.set_llm_context"),
        patch.object(LangGraphAgent, "llm_context_asset", new_callable=PropertyMock, return_value=None),
    ):
        assert agent._invoke_agent(_inputs()).endswith(WARNING_LINE)

        agent.agent_executor.stream.return_value = iter([("updates", {})])
        assert agent._agent_streaming([]).endswith(WARNING_LINE)
