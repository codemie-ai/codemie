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

"""EPMCDME-16172: the legacy AIToolsAgent warns about an altered file link in its final answer."""

from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from codemie.agents.assistant_agent import AIToolsAgent, _observation_text
from codemie.core.models import AssistantChatRequest
from codemie.core.thread import ThreadedGenerator
from codemie.rest_api.security.user import User
from codemie.service.file_service.link_check import WARNING_LINE
from codemie.service.mcp.models import MCPToolContentItem, MCPToolInvocationResponse
from codemie_tools.base.file_object import FileObject

OWNER = "workspace-7c2d0c4b-4ab7-41c7-850a-154a1b88ef8f"
NAME = "artifacts/03eec3baa68846c39c0e1536395bf4a6/report.json"
TOOL_TOKEN = FileObject(name=NAME, mime_type="application/json", owner=OWNER).to_encoded_url()
ALTERED_TOKEN = FileObject(name=NAME, mime_type="application/json", owner="workspace-other").to_encoded_url()
TOOL_OBSERVATION = f"Created sandbox:/v1/files/{TOOL_TOKEN}"
ALTERED_ANSWER = f"Here you go: [report](sandbox:/v1/files/{ALTERED_TOKEN})"


@pytest.fixture
def agent():
    request = MagicMock(spec=AssistantChatRequest)
    request.text = "Test request"
    request.conversation_id = "conv"
    request.history = []
    request.file_names = []
    request.system_prompt = None
    request.metadata = {}
    request.version = None
    user = MagicMock(spec=User)
    user.id = "user-id"
    user.name = user.username = "Test User"
    generator = MagicMock(spec=ThreadedGenerator)
    generator.is_closed.return_value = False
    generator.cancellation_reason = None
    with (
        patch.object(AIToolsAgent, "init_agent", return_value=MagicMock()),
        patch("codemie.agents.assistant_agent.get_llm_by_credentials", return_value=MagicMock()),
    ):
        return AIToolsAgent(
            agent_name="a",
            description="d",
            tools=[],
            request=request,
            system_prompt="s",
            request_uuid="uuid",
            user=user,
            llm_model="gpt-3.5-turbo",
            thread_generator=generator,
        )


def _stream(agent, answer, observation=TOOL_OBSERVATION, history=(), request_text="x"):
    agent.agent_executor = MagicMock()
    step = MagicMock()
    step.observation = observation
    agent.agent_executor.stream.return_value = [{"steps": [step]}, {"output": answer}]
    agent._get_inputs = MagicMock(return_value={"input": request_text, "chat_history": list(history)})
    chunks: list[str] = []
    agent._agent_streaming(chunks)
    return "".join(chunks)


def _generate(agent, answer, observation=TOOL_OBSERVATION, history=(), request_text="x"):
    agent._get_inputs = MagicMock(return_value={"input": request_text, "chat_history": list(history)})
    agent._invoke_agent = MagicMock(return_value={"output": answer, "intermediate_steps": [(MagicMock(), observation)]})
    with (
        patch.object(AIToolsAgent, "is_pure_chain", return_value=False),
        patch.object(AIToolsAgent, "_persist_generated_workspace_files"),
        patch.object(AIToolsAgent, "_get_tool_errors", return_value=[]),
    ):
        return agent.generate().generated


def test_streaming_altered_link_gets_one_warning_line(agent):
    assert _stream(agent, ALTERED_ANSWER) == ALTERED_ANSWER + "\n\n" + WARNING_LINE


def test_streaming_identical_link_unchanged(agent):
    answer = f"[report](sandbox:/v1/files/{TOOL_TOKEN})"
    assert _stream(agent, answer) == answer


def test_streaming_link_the_user_supplied_unchanged(agent):
    history = [HumanMessage(content=f"use sandbox:/v1/files/{ALTERED_TOKEN}")]
    assert _stream(agent, ALTERED_ANSWER, history=history) == ALTERED_ANSWER


def test_streaming_link_from_a_replayed_tool_message_is_trusted(agent):
    history = [ToolMessage(content=TOOL_OBSERVATION, tool_call_id="earlier")]
    answer = ALTERED_ANSWER
    assert _stream(agent, answer, observation="no files here", history=history) == answer + "\n\n" + WARNING_LINE


def test_streaming_link_pasted_in_the_current_request_unchanged(agent):
    assert _stream(agent, ALTERED_ANSWER, request_text=f"fix sandbox:/v1/files/{ALTERED_TOKEN}") == ALTERED_ANSWER


def test_streaming_without_a_tool_link_unchanged(agent):
    assert _stream(agent, ALTERED_ANSWER, observation="no files here") == ALTERED_ANSWER


def test_generate_altered_link_gets_one_warning_line(agent):
    assert _generate(agent, ALTERED_ANSWER) == ALTERED_ANSWER + "\n\n" + WARNING_LINE


def test_generate_identical_link_unchanged(agent):
    answer = f"[report](sandbox:/v1/files/{TOOL_TOKEN})"
    assert _generate(agent, answer) == answer


def test_generate_link_from_a_replayed_tool_message_is_trusted(agent):
    history = [ToolMessage(content=TOOL_OBSERVATION, tool_call_id="earlier")]
    answer = _generate(agent, ALTERED_ANSWER, observation="no files here", history=history)
    assert answer == ALTERED_ANSWER + "\n\n" + WARNING_LINE


def test_generate_link_pasted_in_the_current_request_unchanged(agent):
    assert _generate(agent, ALTERED_ANSWER, request_text=f"fix sandbox:/v1/files/{ALTERED_TOKEN}") == ALTERED_ANSWER


def test_generate_without_intermediate_steps_unchanged(agent):
    agent._get_inputs = MagicMock(return_value={"input": "x", "chat_history": []})
    agent._invoke_agent = MagicMock(return_value={"output": ALTERED_ANSWER})
    with (
        patch.object(AIToolsAgent, "is_pure_chain", return_value=False),
        patch.object(AIToolsAgent, "_persist_generated_workspace_files"),
        patch.object(AIToolsAgent, "_get_tool_errors", return_value=[]),
    ):
        assert agent.generate().generated == ALTERED_ANSWER


def test_observation_text_reads_strings_and_mcp_text_items():
    mcp = MCPToolInvocationResponse(
        content=[MCPToolContentItem(type="text", text=TOOL_OBSERVATION), MCPToolContentItem(type="image", data="xx")]
    )
    assert _observation_text("plain") == "plain"
    assert TOOL_OBSERVATION in _observation_text(mcp)
    assert _observation_text(None) == "None"
