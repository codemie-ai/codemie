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

"""LangGraphAgent reports an empty final answer as a failed turn (EPMCDME-17344)."""

import json
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from codemie.configs import config
from codemie.core.empty_answer import EMPTY_ANSWER_ERROR_CODE
from codemie.core.thread import HedgingCancellationReason
from tests.codemie.agents.test_langgraph_truncation import create_mock_agent

RECORD = "codemie.agents.langgraph_agent.record_empty_answer"


def _stream_agent(final_answer, chunks=None, closed=False):
    agent = create_mock_agent()
    agent.thread_generator.is_closed.return_value = closed
    agent.conversation_id = "conv"
    agent.tree_requires_confirmation = False
    agent._pending_tool_confirmation = False
    agent.thread_context = None
    agent._otel_context = None
    agent._supervisor_coordinator = MagicMock()
    agent._delete_checkpoints_after_run = MagicMock()
    agent._run_messages = [HumanMessage(content="hi")]
    agent._run_input_count = 1

    def fake_streaming(collector):
        collector.extend(chunks or [])
        return final_answer

    agent._agent_streaming = fake_streaming
    return agent


def _run_stream(agent):
    with (
        patch("codemie.agents.langgraph_agent.set_llm_context"),
        patch("codemie.agents.langgraph_agent.request_summary_manager") as summary,
        patch("codemie.agents.langgraph_agent.propagated_span", return_value=nullcontext()),
    ):
        summary.get_summary.return_value = None
        agent.stream()
    return [json.loads(c.args[0]) for c in agent.thread_generator.send.call_args_list]


@pytest.mark.parametrize("answer", ["", "  \n\t"])
def test_stream_empty_answer_is_failed_chunk(answer):
    agent = _stream_agent(answer)
    with patch(RECORD) as record:
        sent = _run_stream(agent)

    assert len(sent) == 1
    final = sent[0]
    assert final["last"] is True
    assert final["success"] is False
    assert final["execution_error"] == EMPTY_ANSWER_ERROR_CODE
    assert final["generated"] == config.AGENT_MSG_EMPTY_ANSWER
    assert final["agent_error"]["error_code"] == EMPTY_ANSWER_ERROR_CODE
    assert final["agent_error"]["message"] == config.AGENT_MSG_EMPTY_ANSWER
    record.assert_called_once()


def test_stream_empty_final_but_streamed_text_is_success():
    agent = _stream_agent("", chunks=["Hello"])
    with patch(RECORD) as record:
        sent = _run_stream(agent)

    assert sent[0]["success"] is True
    record.assert_not_called()


def test_stream_non_empty_answer_unchanged():
    agent = _stream_agent("An answer")
    with patch(RECORD) as record:
        sent = _run_stream(agent)

    assert sent[0]["success"] is True
    assert sent[0]["generated"] == "An answer"
    record.assert_not_called()


def test_stream_structured_answer_is_success():
    agent = _stream_agent({"key": "value"})
    with patch(RECORD) as record:
        sent = _run_stream(agent)

    assert sent[0]["success"] is True
    record.assert_not_called()


def test_stream_truncated_text_answer_stays_success():
    agent = _stream_agent("Partial answer cut at the limi")
    agent._last_truncated = True
    with patch(RECORD) as record:
        sent = _run_stream(agent)

    assert sent[0]["success"] is True
    record.assert_not_called()


def test_stream_stopped_turn_is_not_failed():
    agent = _stream_agent("", closed=True)
    with patch(RECORD) as record:
        sent = _run_stream(agent)

    assert all(c["execution_error"] != EMPTY_ANSWER_ERROR_CODE for c in sent)
    record.assert_not_called()


def test_stream_hedging_cancellation_is_not_failed():
    agent = _stream_agent("", closed=True)
    agent.thread_generator.cancellation_reason = HedgingCancellationReason.FAST_PATH_WON
    with patch(RECORD) as record:
        sent = _run_stream(agent)

    assert all(c["execution_error"] != EMPTY_ANSWER_ERROR_CODE for c in sent)
    record.assert_not_called()


def test_stream_final_message_ending_in_tool_calls_is_failed():
    agent = _stream_agent("")
    agent._run_messages.append(AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "1"}]))
    with patch(RECORD) as record:
        sent = _run_stream(agent)

    assert sent[0]["success"] is False
    assert record.call_args.args[1].content_kind == "tool_calls"


def test_stream_thinking_only_final_message_reports_thinking_only():
    agent = _stream_agent("")
    agent._run_messages.append(AIMessage(content=[{"type": "thinking", "thinking": "hm"}]))
    with patch(RECORD) as record:
        sent = _run_stream(agent)

    assert sent[0]["success"] is False
    assert record.call_args.args[1].content_kind == "thinking_only"


def test_history_ai_message_is_not_described_as_final_message():
    agent = _stream_agent("")
    agent._run_messages = [AIMessage(content="old answer"), HumanMessage(content="hi")]
    agent._run_input_count = 2
    with patch(RECORD) as record:
        _run_stream(agent)

    assert record.call_args.args[1].content_kind == "none"


def _generate_agent(output, closed=False):
    agent = create_mock_agent()
    agent.thread_generator.is_closed.return_value = closed
    agent.conversation_id = "conv"
    agent.tool_error_callback = MagicMock()
    agent._get_inputs = MagicMock(return_value={})
    agent._get_tool_errors = MagicMock(return_value=None)
    agent._persist_generated_workspace_files = MagicMock()
    agent._invoke_agent = MagicMock(return_value=agent._build_generation_result(output, success=True))
    return agent


def _generate(agent, background_task_id=""):
    with (
        patch("codemie.agents.langgraph_agent.set_llm_context"),
        patch("codemie.agents.langgraph_agent.BackgroundTasksService") as tasks,
        patch("codemie.agents.langgraph_agent.calculate_tokens", return_value=1),
    ):
        result = agent.generate(background_task_id=background_task_id)
    return result, tasks


def test_generate_empty_answer_is_failed_result():
    agent = _generate_agent("  ")
    with patch(RECORD) as record:
        result, _ = _generate(agent)

    assert result.success is False
    assert result.generated == config.AGENT_MSG_EMPTY_ANSWER
    assert result.agent_error.error_code.value == EMPTY_ANSWER_ERROR_CODE
    record.assert_called_once()
    agent._persist_generated_workspace_files.assert_not_called()


def test_generate_empty_answer_marks_background_task_failed():
    agent = _generate_agent("")
    with patch(RECORD):
        _, tasks = _generate(agent, background_task_id="task-1")

    kwargs = tasks.return_value.update.call_args.kwargs
    assert kwargs["final_output"] == config.AGENT_MSG_EMPTY_ANSWER
    assert kwargs["status"].name == "FAILED"


def test_generate_non_empty_unchanged():
    agent = _generate_agent("Answer")
    with patch(RECORD) as record:
        result, _ = _generate(agent)

    assert result.success is True
    assert result.generated == "Answer"
    record.assert_not_called()


def test_generate_structured_answer_is_success():
    agent = _generate_agent({"a": 1})
    with patch(RECORD) as record:
        result, _ = _generate(agent)

    assert result.success is True
    record.assert_not_called()


def test_generate_stopped_turn_is_not_declared_empty_failure():
    agent = _generate_agent("", closed=True)
    with patch(RECORD) as record:
        result, _ = _generate(agent)

    record.assert_not_called()
    assert result.agent_error is None


def test_finalize_stream_result_does_not_warn_on_empty_answer():
    agent = create_mock_agent()
    agent._on_chain_end = MagicMock()
    with patch("codemie.agents.langgraph_agent.logger") as logger:
        agent._finalize_stream_result("  ")

    logger.warning.assert_not_called()


def test_thinking_first_final_message_is_not_an_empty_answer():
    """EPMCDME-17346 AC1/AC5: the final answer behind a leading thinking block is extracted."""
    agent = create_mock_agent()
    agent.subagents = []
    agent.is_valid_ai_message = lambda message: True
    message = AIMessage(
        content=[{"type": "thinking", "thinking": "let me think"}, {"type": "text", "text": "The answer"}]
    )

    result = agent._get_last_ai_message_content(("updates", {"agent": {"messages": [message]}}))

    assert result == "The answer"
