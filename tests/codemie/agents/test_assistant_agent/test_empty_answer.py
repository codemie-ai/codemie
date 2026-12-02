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

"""AIToolsAgent reports an empty final answer as a failed turn (EPMCDME-17344)."""

import json
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from codemie.configs import config
from codemie.core.empty_answer import EMPTY_ANSWER_ERROR_CODE
from codemie.agents.assistant_agent import AIToolsAgent
from codemie.core.models import AssistantChatRequest
from codemie.core.thread import ThreadedGenerator
from codemie.rest_api.security.user import User


@pytest.fixture
def test_setup():
    request = MagicMock(spec=AssistantChatRequest)
    request.text = "Test request"
    request.file_name = None
    request.conversation_id = "conv"
    request.history = []
    request.system_prompt = None
    request.metadata = {}
    request.version = None
    request.file_names = []
    user = MagicMock(spec=User)
    user.id = "uid"
    user.name = "Test User"
    user.username = "Test User"
    generator = MagicMock(spec=ThreadedGenerator)
    generator.is_closed.return_value = False
    generator.cancellation_reason = None
    with (
        patch.object(AIToolsAgent, "init_agent", return_value=MagicMock()),
        patch("codemie.agents.assistant_agent.get_llm_by_credentials", return_value=MagicMock()),
    ):
        agent = AIToolsAgent(
            agent_name="test_agent",
            description="Test agent",
            tools=[],
            request=request,
            system_prompt="Test system prompt",
            request_uuid="test-uuid",
            user=user,
            llm_model="gpt-3.5-turbo",
            thread_generator=generator,
        )
    return {"agent": agent}


RECORD = "codemie.agents.assistant_agent.record_empty_answer"


def _stream(agent, chunks, closed=False):
    agent.thread_generator.is_closed.return_value = closed
    agent.thread_context = None
    agent.is_pure_chain = MagicMock(return_value=False)

    def fake_streaming(collector):
        collector.extend(chunks)

    agent._agent_streaming = fake_streaming
    agent.stream()
    return [json.loads(c.args[0]) for c in agent.thread_generator.send.call_args_list]


def test_stream_empty_answer_is_failed_chunk(test_setup):
    agent = test_setup["agent"]
    with patch(RECORD) as record:
        sent = _stream(agent, ["", "  "])

    assert len(sent) == 1
    assert sent[0]["success"] is False
    assert sent[0]["generated"] == config.AGENT_MSG_EMPTY_ANSWER
    assert sent[0]["execution_error"] == EMPTY_ANSWER_ERROR_CODE
    assert sent[0]["agent_error"]["error_code"] == EMPTY_ANSWER_ERROR_CODE
    info = record.call_args.args[1]
    assert (info.content_kind, info.finish_reason) == ("unknown", "unknown")


def test_stream_non_empty_answer_unchanged(test_setup):
    agent = test_setup["agent"]
    with patch(RECORD) as record:
        sent = _stream(agent, ["Hello"])

    assert sent[0]["success"] is None
    assert sent[0]["generated"] == "Hello"
    record.assert_not_called()


def test_stream_stopped_turn_is_not_failed(test_setup):
    agent = test_setup["agent"]
    with patch(RECORD) as record:
        sent = _stream(agent, [], closed=True)

    assert sent[0]["success"] is None
    record.assert_not_called()


def test_stream_cancelled_with_reason_is_not_failed(test_setup):
    agent = test_setup["agent"]
    agent.thread_generator.cancellation_reason = "user_aborted"
    with patch(RECORD) as record:
        sent = _stream(agent, [])

    assert sent[0]["success"] is None
    record.assert_not_called()


def test_generate_cancelled_empty_output_is_not_failed(test_setup):
    agent = test_setup["agent"]
    agent.thread_generator.cancellation_reason = "user_aborted"
    with patch(RECORD) as record:
        result, _ = _generate(agent, "")

    assert result.success is True
    record.assert_not_called()


def test_generate_closed_generator_empty_output_is_not_failed(test_setup):
    agent = test_setup["agent"]
    agent.thread_generator.is_closed.return_value = True
    with patch(RECORD) as record:
        result, _ = _generate(agent, "")

    assert result.success is True
    record.assert_not_called()


def _generate(agent, output, background_task_id=""):
    agent.is_pure_chain = MagicMock(return_value=False)
    agent._invoke_agent = MagicMock(return_value={"output": output})
    agent._persist_generated_workspace_files = MagicMock()
    agent._get_tool_errors = MagicMock(return_value=None)
    with patch("codemie.agents.assistant_agent.BackgroundTasksService") as tasks:
        return agent.generate(background_task_id=background_task_id), tasks


def test_generate_empty_answer_is_failed_result(test_setup):
    agent = test_setup["agent"]
    with patch(RECORD) as record:
        result, _ = _generate(agent, "  ")

    assert result.success is False
    assert result.generated == config.AGENT_MSG_EMPTY_ANSWER
    assert result.agent_error.error_code.value == EMPTY_ANSWER_ERROR_CODE
    record.assert_called_once()


def test_generate_empty_answer_marks_background_task_failed(test_setup):
    agent = test_setup["agent"]
    with patch(RECORD):
        _, tasks = _generate(agent, "", background_task_id="task-1")

    kwargs = tasks.return_value.update.call_args.kwargs
    assert kwargs["status"].name == "FAILED"
    assert kwargs["final_output"] == config.AGENT_MSG_EMPTY_ANSWER


def test_generate_non_empty_unchanged(test_setup):
    agent = test_setup["agent"]
    with patch(RECORD) as record:
        result, _ = _generate(agent, "Answer")

    assert result.success is True
    assert result.generated == "Answer"
    record.assert_not_called()


def _capture_model_message(agent, message):
    agent.last_model_message_callback.on_llm_end(LLMResult(generations=[[ChatGeneration(message=message)]]))


def test_stream_empty_answer_reports_the_captured_content_kind_and_finish_reason(test_setup):
    agent = test_setup["agent"]
    _capture_model_message(
        agent,
        AIMessage(
            content=[{"type": "thinking", "thinking": "hmm"}],
            response_metadata={"finish_reason": "length"},
        ),
    )
    with patch(RECORD) as record:
        _stream(agent, [""])

    info = record.call_args.args[1]
    assert (info.content_kind, info.finish_reason) == ("thinking_only", "length")


def test_generate_empty_answer_reports_the_captured_content_kind_and_finish_reason(test_setup):
    agent = test_setup["agent"]
    _capture_model_message(
        agent,
        AIMessage(content="", tool_calls=[{"name": "lookup", "args": {}, "id": "call-1"}]),
    )
    with patch(RECORD) as record:
        _generate(agent, "")

    info = record.call_args.args[1]
    assert info.content_kind == "tool_calls"
