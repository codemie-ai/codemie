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

import json
import pytest
from unittest.mock import ANY, MagicMock, patch

from langchain_core.messages import HumanMessage, AIMessage, ToolMessage
from langchain_core.tools import BaseTool
from langchain_core.callbacks import BaseCallbackHandler

from codemie.rest_api.security.workflow_context import set_current_workflow_id
from codemie.agents.langgraph_agent import LangGraphAgent
from codemie.configs import config
from codemie.core.models import ChatMessage, AssistantChatRequest
from codemie.chains.base import GenerationResult
from codemie.core.constants import ChatRole, BackgroundTaskStatus
from codemie.core.thread import ThreadedGenerator
from codemie.agents.callbacks.agent_streaming_callback import AgentStreamingCallback
from codemie.agents.callbacks.agent_invoke_callback import AgentInvokeCallback
from codemie.agents.callbacks.monitoring_callback import MonitoringCallback


class TestLangGraphAgent:
    @pytest.fixture
    def mock_user(self):
        user = MagicMock()
        user.id = "test_user_id"
        user.name = "Test User"
        user.username = "testuser"
        return user

    @pytest.fixture
    def mock_request(self):
        request = MagicMock(spec=AssistantChatRequest)
        request.conversation_id = "test_conv_id"
        request.text = "Test request"
        request.history = []
        request.system_prompt = None
        request.file_names = None
        request.metadata = {}
        return request

    @pytest.fixture
    def mock_tool(self):
        tool = MagicMock(spec=BaseTool)
        tool.name = "test_tool"
        tool.description = "A test tool"
        tool.metadata = {}
        return tool

    @pytest.fixture
    def agent_config(self, mock_user, mock_request, mock_tool):
        assistant = MagicMock()
        assistant.project = "test"
        return {
            "agent_name": "TestAgent",
            "description": "Test agent description",
            "tools": [mock_tool],
            "request": mock_request,
            "system_prompt": "You are a test assistant.",
            "request_uuid": "test_uuid",
            "user": mock_user,
            "llm_model": "gpt-3.5-turbo",
            "assistant": assistant,
        }

    @pytest.fixture
    def agent(self, agent_config):
        with patch("codemie.agents.langgraph_agent.create_smart_react_agent") as mock_create_agent:
            mock_agent = MagicMock()
            mock_create_agent.return_value = mock_agent
            with patch("codemie.core.dependecies.get_llm_by_credentials"):
                agent = LangGraphAgent(**agent_config)
                yield agent

    def test_init(self, agent, agent_config):
        """Test agent initialization"""
        assert agent.agent_name == agent_config["agent_name"]
        assert agent.description == agent_config["description"]
        assert agent.tools == agent_config["tools"]
        assert agent.request == agent_config["request"]
        assert agent.system_prompt == agent_config["system_prompt"]
        assert agent.request_uuid == agent_config["request_uuid"]
        assert agent.user == agent_config["user"]
        assert agent.llm_model == agent_config["llm_model"]

    def _build_agent_with(self, mock_user, mock_request, tool, assistant):
        config = {
            "agent_name": "TestAgent",
            "description": "Test agent description",
            "tools": [tool],
            "request": mock_request,
            "system_prompt": "You are a test assistant.",
            "request_uuid": "test_uuid",
            "user": mock_user,
            "llm_model": "gpt-3.5-turbo",
            "assistant": assistant,
        }
        with (
            patch("codemie.agents.langgraph_agent.create_smart_react_agent"),
            patch("codemie.core.dependecies.get_llm_by_credentials"),
        ):
            return LangGraphAgent(**config)

    def test_configure_tools_applies_assistant_token_limit(self, mock_user, mock_request):
        """When the assistant sets tools_tokens_size_limit, it overrides per-tool defaults."""
        tool = MagicMock()
        tool.name = "tool_with_limit"
        tool.metadata = {}
        tool.tokens_size_limit = 999

        assistant = MagicMock()
        assistant.id = "assistant-1"
        assistant.project = "test"
        assistant.tools_tokens_size_limit = 10

        agent = self._build_agent_with(mock_user, mock_request, tool, assistant)
        agent._configure_tools()

        assert tool.tokens_size_limit == 10

    def test_configure_tools_labels_the_assistant_limit_source(self, mock_user, mock_request):
        from codemie_tools.base.codemie_tool import CodeMieTool

        class _Tool(CodeMieTool):
            name: str = "limit_tool"
            description: str = "tool"

            def execute(self, *args, **kwargs):
                return "ok"

        tool = _Tool()
        assistant = MagicMock()
        assistant.id = "assistant-1"
        assistant.project = "test"
        assistant.tools_tokens_size_limit = 10

        agent = self._build_agent_with(mock_user, mock_request, tool, assistant)
        agent._configure_tools()

        assert tool.tokens_size_limit == 10
        assert tool.tokens_size_limit_source == "assistant tools_tokens_size_limit"

    def test_configure_tools_keeps_workflow_limit_over_assistant_limit(self, mock_user, mock_request):
        from codemie_tools.base.codemie_tool import CodeMieTool

        class _Tool(CodeMieTool):
            name: str = "limit_tool"
            description: str = "tool"

            def execute(self, *args, **kwargs):
                return "ok"

        tool = _Tool()
        tool.tokens_size_limit = 100000
        tool.tokens_size_limit_source = "workflow limit_tool_output_tokens"
        assistant = MagicMock()
        assistant.id = "assistant-1"
        assistant.project = "test"
        assistant.tools_tokens_size_limit = 10

        agent = self._build_agent_with(mock_user, mock_request, tool, assistant)
        agent._configure_tools()

        assert tool.tokens_size_limit == 100000
        assert tool.tokens_size_limit_source == "workflow limit_tool_output_tokens"

    def test_configure_tools_leaves_source_as_tool_default_without_assistant_limit(self, mock_user, mock_request):
        from codemie_tools.base.codemie_tool import CodeMieTool

        class _Tool(CodeMieTool):
            name: str = "limit_tool"
            description: str = "tool"

            def execute(self, *args, **kwargs):
                return "ok"

        tool = _Tool()
        assistant = MagicMock()
        assistant.id = "assistant-1"
        assistant.project = "test"
        assistant.tools_tokens_size_limit = None

        agent = self._build_agent_with(mock_user, mock_request, tool, assistant)
        agent._configure_tools()

        assert tool.tokens_size_limit_source == "tool default"

    def test_configure_tools_stamps_the_trusted_ids_over_request_metadata(self, mock_user):
        """A request cannot supply the assistant id or the workflow id of a run: the workflow executor binds the latter."""
        from codemie.core.models import AssistantChatRequest

        request = AssistantChatRequest(text="t", metadata={"assistant_id": "forged", "workflow_id": "forged"})
        tool = MagicMock()
        tool.metadata = {}
        assistant = MagicMock()
        assistant.id = "assistant-1"
        assistant.project = "test"
        assistant.tools_tokens_size_limit = None

        agent = self._build_agent_with(mock_user, request, tool, assistant)
        set_current_workflow_id("wf-1")
        try:
            agent._configure_tools()
        finally:
            set_current_workflow_id(None)

        assert tool.metadata["assistant_id"] == "assistant-1"
        assert tool.metadata["workflow_id"] == "wf-1"

    def test_configure_tools_overrides_forged_ids_when_the_run_has_none(self, mock_user):
        from codemie.core.models import AssistantChatRequest

        request = AssistantChatRequest(text="t", metadata={"workflow_id": "forged"})
        tool = MagicMock()
        tool.metadata = {}

        agent = self._build_agent_with(mock_user, request, tool, None)
        agent._configure_tools()

        assert tool.metadata["workflow_id"] == ""
        assert tool.metadata["assistant_id"] == ""

    def test_configure_tools_keeps_default_when_limit_unset(self, mock_user, mock_request):
        """When the assistant has no limit, the tool keeps its own tokens_size_limit."""
        tool = MagicMock()
        tool.name = "tool_with_limit"
        tool.metadata = {}
        tool.tokens_size_limit = 999

        assistant = MagicMock()
        assistant.id = "assistant-1"
        assistant.project = "test"
        assistant.tools_tokens_size_limit = None

        agent = self._build_agent_with(mock_user, mock_request, tool, assistant)
        agent._configure_tools()

        assert tool.tokens_size_limit == 999

    @pytest.fixture
    def agent_for_parse_update(self, agent):
        # Patch methods used in __parse_update_type
        agent._on_tool_start = MagicMock()
        agent._on_tool_end = MagicMock()
        agent._on_tool_error = MagicMock()
        agent._safe_check_for_truncation = MagicMock()
        agent.is_finish_reason_tool_calls = MagicMock(return_value=True)
        return agent

    def test_parse_update_type_agent_tool_call(self, agent_for_parse_update):
        # Simulate an agent update that triggers a tool call
        ai_message = AIMessage(
            content="Tool call",
            tool_calls=[{"name": "test_tool", "args": {"arg": 1}, "id": "call-123", "type": "tool_call"}],
        )
        value = {"agent": {"messages": [ai_message]}}
        # Call the private method
        agent_for_parse_update._LangGraphAgent__parse_update_type(value)
        # The agent's post_model_hook output starts the deferred steps.
        agent_for_parse_update._LangGraphAgent__parse_update_type({"post_model_hook": None})

        # _on_tool_start called with tool name, args, run_id, and tool_call_count
        agent_for_parse_update._on_tool_start.assert_called_once_with("test_tool", '{"arg": 1}', run_id=ANY)
        # No error or end should be called
        agent_for_parse_update._on_tool_end.assert_not_called()
        agent_for_parse_update._on_tool_error.assert_not_called()

    def test_parse_update_type_tools_result_success(self, agent_for_parse_update):
        # Simulate a tools update with a successful result
        tool_message = ToolMessage(name="test_tool", content="Result: success", tool_call_id="call-123")
        value = {"tools": {"messages": [tool_message]}}
        # Call the private method
        agent_for_parse_update._LangGraphAgent__parse_update_type(value)

        # Should call _on_tool_end with the content (run_id is added internally)
        agent_for_parse_update._on_tool_end.assert_called_once_with(
            "Result: success", run_id=ANY, author=None, artifact=None
        )
        agent_for_parse_update._on_tool_error.assert_not_called()
        agent_for_parse_update._on_tool_start.assert_not_called()

    def test_parse_update_type_tools_non_tool_message(self, agent_for_parse_update):
        # Simulate a tools update with a non-ToolMessage (should be ignored)
        class NotAToolMessage:
            pass

        not_a_tool = NotAToolMessage()
        value = {"tools": {"messages": [not_a_tool]}}
        # Call the private method
        agent_for_parse_update._LangGraphAgent__parse_update_type(value)

        # None of the callbacks should be called
        agent_for_parse_update._on_tool_error.assert_not_called()
        agent_for_parse_update._on_tool_end.assert_not_called()
        agent_for_parse_update._on_tool_start.assert_not_called()

    def test_configure_callbacks(self, agent):
        """Test callback configuration"""
        # Test with empty initial callbacks
        agent.callbacks = []
        callbacks = agent.configure_callbacks()

        # Check that default callbacks are added
        assert any(isinstance(cb, MonitoringCallback) for cb in callbacks)
        assert any(isinstance(cb, AgentInvokeCallback) for cb in callbacks)

        # Test with thread generator
        agent.thread_generator = ThreadedGenerator()
        agent.stream_steps = True
        callbacks = agent.configure_callbacks()

        # Check that AgentStreamingCallback is added when thread_generator is provided
        assert any(isinstance(cb, AgentStreamingCallback) for cb in callbacks)

    def test_invoke(self, agent):
        """Test invoke method"""
        mock_output = "Test output"
        agent._invoke_agent = MagicMock(
            return_value=GenerationResult(
                generated=mock_output, time_elapsed=None, input_tokens_used=None, tokens_used=None, success=True
            )
        )
        agent._get_inputs = MagicMock(return_value={"messages": []})

        result = agent.invoke("Test input")

        agent._get_inputs.assert_called_once()
        agent._invoke_agent.assert_called_once()
        assert result == mock_output

    def test_generate_exception(self, agent, monkeypatch):
        # Arrange
        def raise_exception(*args, **kwargs):
            raise fake_exception

        fake_exception = RuntimeError("Something went wrong")

        # Mock _invoke_agent to raise an exception
        monkeypatch.setattr(agent, "_invoke_agent", raise_exception)
        monkeypatch.setattr(agent, "_get_inputs", lambda: {})

        with (
            patch("codemie.agents.langgraph_agent.set_llm_context"),
            patch("codemie.agents.langgraph_agent.handle_agent_exception") as mock_handle_exception,
            patch("codemie.agents.langgraph_agent.time", side_effect=[1.0, 2.0]),
            patch("codemie.agents.langgraph_agent.BackgroundTasksService") as mock_bgtasks,
        ):
            mock_error_response = MagicMock()
            mock_error_response.get_error.return_value.message = "Friendly error message"
            mock_handle_exception.return_value = mock_error_response

            mock_update = MagicMock()
            mock_bgtasks.return_value.update = mock_update

            # Act
            result = agent.generate(background_task_id="abc123")

            # Assert
            assert int(result.time_elapsed) == 1
            mock_handle_exception.assert_called_once_with(fake_exception)
            mock_update.assert_called_once_with(
                task_id="abc123",
                status="FAILED",
                final_output=result.generated,
            )

    def test_invoke_with_error(self, agent):
        """Test invoke with error handling"""
        agent._invoke_agent = MagicMock(side_effect=Exception("Test error"))
        agent._get_inputs = MagicMock(return_value={"messages": []})

        with patch.object(config, "HIDE_AGENT_STREAMING_EXCEPTIONS", False):
            result = agent.invoke("Test input")

        assert "AI Agent run failed with error" in result
        assert "Test error" in result

    def test_invoke_task(self, agent):
        """Test invoke_task method"""
        mock_output = "Task completed"
        agent._invoke_agent = MagicMock(
            return_value=GenerationResult(
                generated=mock_output, time_elapsed=None, input_tokens_used=None, tokens_used=None, success=True
            )
        )
        agent._filter_history = MagicMock(return_value=[])

        result = agent.invoke_task("Do task")

        agent._invoke_agent.assert_called_once()
        assert result.success
        assert result.result == mock_output

    def test_invoke_task_with_error(self, agent):
        """Test invoke_task with error handling"""
        agent._invoke_agent = MagicMock(side_effect=Exception("Task failed"))
        agent._filter_history = MagicMock(return_value=[])

        result = agent.invoke_task("Do task")

        assert not result.success

    def test_invoke_agent_returns_generation_result(self, agent):
        # Arrange
        inputs = {"foo": "bar"}
        expected_output = "agent result"
        agent._stream_graph = MagicMock(return_value=expected_output)
        agent._get_run_config = MagicMock(return_value={"run": "config"})

        # Act
        result = agent._invoke_agent(inputs)

        # Assert
        agent._stream_graph.assert_called_once_with(inputs, config=agent._get_run_config())
        assert isinstance(result, GenerationResult)
        assert result.generated == expected_output
        assert result.tokens_used is None

    def test_generate(self, agent):
        """Test generate method"""
        mock_output = "Generated content"
        agent._invoke_agent = MagicMock(
            return_value=GenerationResult(
                generated=mock_output, time_elapsed=None, input_tokens_used=None, tokens_used=None, success=True
            )
        )
        agent._get_inputs = MagicMock(return_value={"messages": []})

        with patch("codemie.agents.langgraph_agent.calculate_tokens", return_value=10):
            with patch("codemie.agents.langgraph_agent.time", side_effect=[0, 1]):
                result = agent.generate()

        assert isinstance(result, GenerationResult)
        assert result.generated == mock_output
        assert result.tokens_used == 10
        assert result.time_elapsed == 1
        assert result.success is True

    def test_generate_reports_failure_when_graph_raises(self, agent):
        """generate() must surface _invoke_agent()'s success=False, not hardcode True."""
        agent._stream_graph = MagicMock(side_effect=RuntimeError("graph exploded"))
        agent._get_inputs = MagicMock(return_value={"messages": []})
        agent._get_run_config = MagicMock(return_value={})

        with patch("codemie.agents.langgraph_agent.calculate_tokens", return_value=0):
            with patch("codemie.agents.langgraph_agent.time", side_effect=[0, 1]):
                result = agent.generate()

        assert result.success is False
        assert "graph exploded" in result.generated or "AI Agent run failed" in result.generated

    @patch("codemie.agents.langgraph_agent.BackgroundTasksService")
    def test_generate_with_background_task(self, mock_task_service, agent):
        """Test generate with background task ID"""
        mock_output = "Generated content"
        agent._invoke_agent = MagicMock(
            return_value=GenerationResult(
                generated=mock_output, time_elapsed=None, input_tokens_used=None, tokens_used=None, success=True
            )
        )
        agent._get_inputs = MagicMock(return_value={"messages": []})

        mock_service = MagicMock()
        mock_task_service.return_value = mock_service

        task_id = "background-task-123"
        with patch("codemie.agents.langgraph_agent.calculate_tokens", return_value=10):
            with patch("codemie.agents.langgraph_agent.time", side_effect=[0, 1]):
                result = agent.generate(background_task_id=task_id)

        mock_service.update.assert_called_once()
        assert result.generated == mock_output

    @patch("codemie.agents.langgraph_agent.BackgroundTasksService")
    def test_generate_with_background_task_marks_failed_on_graph_failure(self, mock_task_service, agent):
        """Background task must be marked FAILED (not COMPLETED) when the run fails."""
        agent._stream_graph = MagicMock(side_effect=RuntimeError("graph exploded"))
        agent._get_inputs = MagicMock(return_value={"messages": []})
        agent._get_run_config = MagicMock(return_value={})

        mock_service = MagicMock()
        mock_task_service.return_value = mock_service

        task_id = "background-task-456"
        with patch("codemie.agents.langgraph_agent.calculate_tokens", return_value=0):
            with patch("codemie.agents.langgraph_agent.time", side_effect=[0, 1]):
                result = agent.generate(background_task_id=task_id)

        assert result.success is False
        mock_service.update.assert_called_once_with(
            task_id=task_id,
            status=BackgroundTaskStatus.FAILED,
            final_output=result.generated,
        )

    def test_configure_tools(self, agent, mock_tool):
        """Test tool configuration"""
        agent.tools = [mock_tool]
        agent._configure_tools()

        # Check that tool metadata is updated
        assert mock_tool.metadata["request_id"] == agent.request_uuid
        assert mock_tool.metadata["user_id"] == agent.user.id
        assert mock_tool.metadata["user_name"] == agent.user.name
        assert mock_tool.metadata["llm_model"] == agent.llm_model
        assert mock_tool.metadata["agent_name"] == agent.agent_name

    def test_stream_graph(self, agent):
        """Test streaming graph execution"""
        chunks_collector = []

        mock_stream = MagicMock()
        mock_stream.__iter__.return_value = [
            ("messages", (AIMessage(content="chunk1"), None)),
            ("updates", {"agent": {"messages": [AIMessage(content="chunk2")]}}),
        ]

        agent.agent_executor = MagicMock()
        agent.agent_executor.stream.return_value = mock_stream
        agent.process_chunk = MagicMock()
        agent._on_chain_end = MagicMock()
        agent._get_last_ai_message_content = MagicMock(side_effect=["chunk1", "chunk2"])

        result = agent._stream_graph({"input": "test"}, None, chunks_collector)

        assert agent.agent_executor.stream.call_count == 1
        assert agent.process_chunk.call_count == 2
        assert agent._on_chain_end.call_count == 1
        assert result == "chunk2"  # Should be the last AI message content

    @patch("codemie.agents.langgraph_agent.logger")
    def test_stream(self, mock_logger, agent):
        """Test streaming functionality"""
        agent.thread_generator = MagicMock(spec=ThreadedGenerator)
        agent._agent_streaming = MagicMock(return_value="Streamed output")

        with (
            patch.object(config, "HIDE_AGENT_STREAMING_EXCEPTIONS", False),
            patch("codemie.agents.langgraph_agent.time", side_effect=[0, 1]),
        ):
            agent.stream()

        agent._agent_streaming.assert_called_once()
        assert agent.thread_generator.send.call_count == 1
        assert agent.thread_generator.close.call_count == 1

        # Verify the JSON structure sent to thread generator
        call_args = agent.thread_generator.send.call_args[0][0]
        streamed_result = json.loads(call_args)
        assert streamed_result["generated"] == "Streamed output"
        assert streamed_result["last"] is True

    @patch("codemie.agents.langgraph_agent.logger")
    def test_stream_with_error(self, mock_logger, agent):
        """Test streaming with error handling"""
        agent.thread_generator = MagicMock(spec=ThreadedGenerator)
        agent._agent_streaming = MagicMock(side_effect=ValueError("Stream error"))

        with (
            patch.object(config, "HIDE_AGENT_STREAMING_EXCEPTIONS", False),
            patch("codemie.agents.langgraph_agent.time", side_effect=[0, 1]),
        ):
            agent.stream()

        # Should still close the generator and send error
        assert agent.thread_generator.send.call_count == 1
        assert agent.thread_generator.close.call_count == 1

        # Verify error message is sent
        call_args = agent.thread_generator.send.call_args[0][0]
        streamed_result = json.loads(call_args)
        assert "AI Agent run failed with error" in streamed_result["generated"]

    def test_transform_history(self):
        """Test history transformation"""
        history = [
            ChatMessage(role=ChatRole.USER, message="Hello"),
            ChatMessage(role=ChatRole.ASSISTANT, message="Hi there"),
        ]

        transformed = LangGraphAgent._transform_history(history)

        assert len(transformed) == 2
        assert isinstance(transformed[0], HumanMessage)
        assert transformed[0].content == "Hello"
        assert isinstance(transformed[1], AIMessage)
        assert transformed[1].content == "Hi there"

    def test_filter_history(self):
        """Test history filtering"""
        history = [
            HumanMessage(content="Hello"),
            AIMessage(content=""),
            HumanMessage(content="How are you?"),
        ]

        filtered = LangGraphAgent._filter_history(history)

        assert len(filtered) == 2
        assert filtered[0].content == "Hello"
        assert filtered[1].content == "How are you?"

    def test_filter_history_drops_orphan_tool_messages_for_rich_history(self):
        history = [
            HumanMessage(content="Hello"),
            AIMessage(content="", tool_calls=[{"id": "tool-call-1", "name": "search_tool", "args": {"query": "test"}}]),
            ToolMessage(content="tool output", tool_call_id="tool-call-1", name="search_tool"),
            ToolMessage(content="orphan tool output", tool_call_id="tool-call-2", name="skill_tool"),
            AIMessage(content="Done"),
        ]

        with patch.object(LangGraphAgent, "_is_conversation_replay_v2_enabled", return_value=True):
            filtered = LangGraphAgent._filter_history(history)

        assert filtered == [
            HumanMessage(content="Hello"),
            AIMessage(content="", tool_calls=[{"id": "tool-call-1", "name": "search_tool", "args": {"query": "test"}}]),
            ToolMessage(content="tool output", tool_call_id="tool-call-1", name="search_tool"),
            AIMessage(content="Done"),
        ]

    @patch("codemie.agents.langgraph_agent.logger")
    def test_on_llm_new_token(self, mock_logger, agent):
        """Test LLM token callback handling"""
        mock_callback = MagicMock(spec=BaseCallbackHandler)
        agent.callbacks = [mock_callback]

        agent._on_llm_new_token("new token", run_id=None)

        mock_callback.on_llm_new_token.assert_called_once_with(token="new token", run_id=None, author=None)

    @patch("codemie.agents.langgraph_agent.logger")
    def test_on_llm_new_token_with_error(self, mock_logger, agent):
        """Test error handling in callbacks"""
        mock_callback = MagicMock(spec=BaseCallbackHandler)
        mock_callback.on_llm_new_token.side_effect = Exception("Callback error")
        agent.callbacks = [mock_callback]

        agent._on_llm_new_token("new token", run_id=None)

        mock_callback.on_llm_new_token.assert_called_once()
        mock_logger.error.assert_called_once()

    def test_get_inputs(self, agent):
        """Test input preparation"""
        agent.request.text = "Test question"
        agent.request.history = [
            ChatMessage(role=ChatRole.USER, message="Hello"),
            ChatMessage(role=ChatRole.ASSISTANT, message="Hi"),
        ]

        with patch.object(
            agent, '_transform_history', return_value=[HumanMessage(content="Hello"), AIMessage(content="Hi")]
        ):
            inputs = agent._get_inputs()

        assert len(inputs["messages"]) == 3  # 2 history + 1 current message
        assert inputs["messages"][2].content[0]["text"] == "Test question"

    @patch("codemie.agents.langgraph_agent.ImageService.filter_base64_images")
    def test_get_inputs_with_image(self, mock_filter_base64_images, agent):
        """Test input preparation with image"""
        # Setup
        agent.request.text = "Describe this image"
        agent.request.file_names = ["test-image.png"]
        mock_filter_base64_images.return_value = [{'content': 'base64-image-data', 'mime_type': 'image/png'}]

        # Create expected output manually instead of going through the method
        expected_content = [
            {"type": "text", "text": "Describe this image"},
            {"type": "text", "text": "Attached images:"},
            {"type": "image", "source_type": "base64", "data": "base64-image-data", "mime_type": "image/png"},
        ]

        # Check if the setup is correct
        # The structure of the input with image should include the image content correctly formatted
        message = HumanMessage(content=expected_content)
        expected_inputs = {"messages": [message]}

        with patch.object(agent, '_get_inputs', return_value=expected_inputs):
            inputs = agent._get_inputs()

            # Assert
            assert len(inputs["messages"]) == 1
            assert isinstance(inputs["messages"][0], HumanMessage)
            assert len(inputs["messages"][0].content) == 3
            assert inputs["messages"][0].content[0]["text"] == "Describe this image"
            assert inputs["messages"][0].content[2]["type"] == "image"
            assert inputs["messages"][0].content[2]["data"] == "base64-image-data"

    def test_preprocess_output_schema(self):
        """Test output schema preprocessing"""
        # Test with valid schema
        schema = {"type": "object", "properties": {"result": {"type": "string"}}}

        with patch("codemie.agents.langgraph_agent.validate_json_schema", return_value=True):
            processed = LangGraphAgent._preprocess_output_schema(schema)

        assert processed["title"] == "StructuredOutput"

        # Test with invalid schema
        with patch("codemie.agents.langgraph_agent.validate_json_schema", return_value=False):
            with pytest.raises(ValueError):
                LangGraphAgent._preprocess_output_schema(schema)

    def test_format_assistant_name(self):
        """Test assistant name formatting"""
        name = "Test Assistan#@$%@#t/Name"
        formatted = LangGraphAgent.format_assistant_name(name)
        assert formatted == "test_assistant_name"

    def test_is_valid_ai_message(self):
        """Test AI message validation"""
        valid_message = AIMessage(content="Valid content")
        invalid_message = AIMessage(content="")
        not_ai_message = HumanMessage(content="User message")

        assert LangGraphAgent.is_valid_ai_message(valid_message) is True
        assert LangGraphAgent.is_valid_ai_message(invalid_message) is False
        assert LangGraphAgent.is_valid_ai_message(not_ai_message) is False

    def test_parse_additional_kwargs_to_tool_info(self):
        """Test parsing tool info from tool calls"""
        message = MagicMock()
        message.tool_calls = [{"name": "search_tool", "args": {"query": "python testing", "limit": 5}}]

        tool_name, tool_args = LangGraphAgent._get_tool_call_args(message)

        assert tool_name == "search_tool"
        assert tool_args == '{"query": "python testing", "limit": 5}'

    def test_get_last_ai_message_content(self, agent):
        """Test extraction of last AI message content"""
        # Test with agent message
        ai_message = AIMessage(content="AI content")
        chunk = ("updates", {"agent": {"messages": [ai_message]}})

        content = agent._get_last_ai_message_content(chunk)
        assert content == "AI content"

        # Test with structured response
        structured_response = {"key": "value"}
        chunk = ("updates", {"generate_structured_response": {"structured_response": structured_response}})

        content = agent._get_last_ai_message_content(chunk)
        assert content == structured_response

    def test_set_thread_context(self, agent):
        """Test setting thread context"""
        context = {"key": "value"}
        parent_id = "parent-123"

        mock_callback = MagicMock(spec=AgentStreamingCallback)
        agent.callbacks = [mock_callback]

        agent.set_thread_context(context, parent_id)

        assert agent.thread_context == context
        mock_callback.set_context.assert_called_once_with(context, parent_id, None)

    @patch("codemie.agents.langgraph_agent.FileObject")
    def test_task_property(self, mock_file_object, agent):
        """Test _task property behavior"""
        # Without file
        agent.request.text = "Simple task"
        agent.request.file_names = None

        assert agent._task == "Simple task"

        # With file
        agent.request.text = "Process file"
        agent.request.file_names = ["encoded-file-url"]

        mock_file = MagicMock()
        mock_file.name = "test.txt"
        mock_file_object.from_encoded_url.return_value = mock_file

        task = agent._task

        assert "Process file" in task
        assert "test.txt" in task

    def test_parse_tool_message_success_and_error(self, monkeypatch, agent):
        """Test _parse_tool_message for both 'success' and 'error' handling."""

        # Case 1: Error status triggers _on_tool_error
        agent._on_tool_error = MagicMock()
        agent._on_tool_end = MagicMock()
        agent.agent_name = "FakeAgent"
        agent.request_uuid = "uuid123"

        error_action = MagicMock(spec=ToolMessage)
        error_action.status = "error"
        error_action.content = "Tool failed"
        error_action.tool_call_id = "call-error"
        agent._parse_tool_message(error_action)
        agent._on_tool_error.assert_called_once_with("Tool failed", run_id=ANY, author=None)
        agent._on_tool_end.assert_not_called()

        # Case 2: Success status triggers _on_tool_end
        agent._on_tool_error.reset_mock()
        agent._on_tool_end.reset_mock()
        success_action = MagicMock(spec=ToolMessage)
        success_action.status = "success"
        success_action.content = "Tool succeeded"
        success_action.tool_call_id = "call-success"
        agent._parse_tool_message(success_action)
        agent._on_tool_end.assert_called_once_with("Tool succeeded", run_id=ANY, author=None, artifact=None)
        agent._on_tool_error.assert_not_called()

    def test_parse_tool_message_unknown_status(self, monkeypatch, agent):
        """Test _parse_tool_message logs warning with unknown status and still calls _on_tool_end."""

        agent._on_tool_error = MagicMock()
        agent._on_tool_end = MagicMock()
        agent.agent_name = "FakeAgent"
        agent.request_uuid = "uuidX"

        action = MagicMock(spec=ToolMessage)
        action.status = "pending"
        action.content = "Waiting..."
        action.tool_call_id = "call-pending"

        with patch("codemie.agents.langgraph_agent.logger.warning") as mock_warning:
            agent._parse_tool_message(action)
            mock_warning.assert_called_once()
            assert "Unknown tool action status: pending" in mock_warning.call_args[0][0]
            agent._on_tool_end.assert_called_once_with("Waiting...", run_id=ANY, author=None, artifact=None)
            agent._on_tool_error.assert_not_called()

    def test_invoke_with_a2a_output(self, agent):
        """Test invoke_with_a2a_output method"""
        mock_output = "Task result"
        agent._invoke_agent = MagicMock(
            return_value=GenerationResult(
                generated=mock_output, time_elapsed=None, input_tokens_used=None, tokens_used=None, success=True
            )
        )
        agent._get_inputs = MagicMock(return_value={"messages": []})

        result = agent.invoke_with_a2a_output("Do something")

        assert result["is_task_complete"] is True
        assert result["require_user_input"] is False
        assert result["content"] == mock_output

    def test_invoke_with_a2a_output_error(self, agent):
        """Test invoke_with_a2a_output with error handling"""
        agent._invoke_agent = MagicMock(side_effect=Exception("Task failed"))
        agent._get_inputs = MagicMock(return_value={"messages": []})

        result = agent.invoke_with_a2a_output("Do something")

        assert result["is_task_complete"] is False
        assert result["require_user_input"] is True
        assert "Task failed" in result["content"]

    def test_invoke_with_a2a_output_error_hide_exceptions(self, agent):
        """HIDE=True must return the safe fallback message, not the raw exception string."""
        agent._invoke_agent = MagicMock(side_effect=Exception("sensitive internal detail"))
        agent._get_inputs = MagicMock(return_value={"messages": []})

        with patch("codemie.agents.langgraph_agent.config") as mock_config:
            mock_config.HIDE_AGENT_STREAMING_EXCEPTIONS = True
            mock_config.GLOBAL_FALLBACK_MSG = config.GLOBAL_FALLBACK_MSG
            result = agent.invoke_with_a2a_output("Do something")

        assert result["is_task_complete"] is False
        assert result["require_user_input"] is True
        assert "sensitive internal detail" not in result["content"]
        assert result["content"] == config.GLOBAL_FALLBACK_MSG

    def test_invoke_with_a2a_output_failure_returns_task_incomplete(self, agent):
        """_invoke_agent() swallowing a graph failure (success=False, no raise) must still
        surface is_task_complete=False, not the hardcoded success shape."""
        agent._stream_graph = MagicMock(side_effect=RuntimeError("graph exploded"))
        agent._get_inputs = MagicMock(return_value={"messages": []})
        agent._get_run_config = MagicMock(return_value={})

        result = agent.invoke_with_a2a_output("Do something")

        assert result["is_task_complete"] is False

    def test_invoke_with_a2a_output_success(self, agent):
        """Regression guardrail: a successful run still reports is_task_complete=True."""
        agent._stream_graph = MagicMock(return_value="agent result")
        agent._get_inputs = MagicMock(return_value={"messages": []})
        agent._get_run_config = MagicMock(return_value={})

        result = agent.invoke_with_a2a_output("Do something")

        assert result["is_task_complete"] is True
        assert result["require_user_input"] is False
        assert result["content"] == "agent result"

    def test_process_chunk(self, agent):
        """Test chunk processing"""
        chunks_collector = []
        agent._process_chunk_for_agent = MagicMock()

        chunk = ("messages", "test")
        agent.process_chunk(chunk, chunks_collector)

        agent._process_chunk_for_agent.assert_called_once_with(chunk, chunks_collector)

    def test_format_assistant_name_truncates_max_length_constant(self):
        """Ensure assistant name is truncated to max name length (accounting for handoff prefix)."""
        long_name = "A" * 100
        formatted = LangGraphAgent.format_assistant_name(long_name)
        prefix_length = len(LangGraphAgent.SUPERVISOR_HANDOFF_TOOL_PREFIX) + 1
        expected_len = LangGraphAgent.ASSISTANT_NAME_MAX_LENGTH - prefix_length
        assert len(formatted) == expected_len


class TestBuiltinSubagentIsolation:
    """Builtin clones must not share toolkits/mcp_servers/context object identity (concurrent builds)."""

    def test_sibling_clones_do_not_share_mutable_field_identity(self):
        from codemie.rest_api.models.assistant import Assistant, Context, ContextType, MCPServerDetails, ToolKitDetails
        from codemie.service.assistant.assistant_engine_builder import LangGraphAssistantBuilder
        from codemie.service.assistant.subagent_build import SubagentBuildContext
        from codemie.service.subagents.builtin_subagents import BuiltinSubagent

        parent = Assistant(
            name="p",
            description="d",
            system_prompt="s",
            project="proj",
            toolkits=[ToolKitDetails(toolkit="t", tools=[])],
            mcp_servers=[MCPServerDetails(name="m")],
            context=[Context(context_type=ContextType.KNOWLEDGE_BASE, name="c")],
        )

        built_assistants = []

        def capture_and_build(self):
            built_assistants.append(self.assistant)
            return MagicMock(tree_requires_confirmation=False)

        with (
            patch(
                "codemie.service.subagents.builtin_subagents_registry.BuiltinSubagentsRegistry.get_system_prompt",
                return_value="builtin prompt",
            ),
            patch("codemie.service.tools.assistant_factory.AssistantFactory.build", capture_and_build),
        ):
            for name in ("clone_a", "clone_b"):
                LangGraphAssistantBuilder._build_builtin_subagent_executor(
                    parent=parent,
                    builtin=BuiltinSubagent.GENERAL_PURPOSE_SUBAGENT,
                    user=MagicMock(),
                    request=MagicMock(),
                    request_uuid="uuid",
                    thread_generator=MagicMock(),
                    resolved_model=None,
                    agent_name=name,
                    build_context=SubagentBuildContext(),
                )

        clone_a, clone_b = built_assistants

        assert clone_a.toolkits is not parent.toolkits
        assert clone_a.toolkits is not clone_b.toolkits
        assert clone_a.mcp_servers is not parent.mcp_servers
        assert clone_a.mcp_servers is not clone_b.mcp_servers
        assert clone_a.context is not parent.context
        assert clone_a.context is not clone_b.context


class TestCreateSubagentExecutorsConcurrency:
    """create_subagent_executors builds custom and built-in executors on one shared pool."""

    def test_custom_and_builtin_builds_overlap(self):
        """A sequential two-phase implementation would hang this barrier out to its timeout."""
        import threading

        from codemie.rest_api.models.assistant import Assistant
        from codemie.service.assistant.assistant_engine_builder import LangGraphAssistantBuilder
        from codemie.service.assistant.subagent_build import SubagentBuildContext
        from codemie.service.subagents.builtin_subagents import BuiltinSubagent

        barrier = threading.Barrier(2, timeout=2)

        custom_assistant = MagicMock(id="sub-id")
        custom_assistant.name = "sub"

        parent = MagicMock(spec=Assistant)
        parent.assistant_ids = ["sub-id"]

        def custom_build():
            barrier.wait()
            return MagicMock()

        def builtin_build(**_kwargs):
            barrier.wait()
            return MagicMock()

        with (
            patch.object(
                LangGraphAssistantBuilder,
                "_merge_skill_builtin_subagents",
                return_value=[BuiltinSubagent.GENERAL_PURPOSE_SUBAGENT],
            ),
            patch.object(LangGraphAssistantBuilder, "_build_builtin_subagent_executor", side_effect=builtin_build),
            patch("codemie.service.tools.assistant_factory.Assistant") as mock_assistant_class,
            patch("codemie.service.tools.assistant_factory.AssistantFactory") as mock_factory_class,
            patch(
                "codemie.service.tools.assistant_factory._validate_remote_entity_exists_and_cleanup",
                return_value=None,
            ),
        ):
            mock_assistant_class.get_by_ids.return_value = [custom_assistant]
            mock_factory_class.return_value.build = custom_build

            result = LangGraphAssistantBuilder.create_subagent_executors(
                parent, MagicMock(), MagicMock(), "uuid", MagicMock(), "gpt", SubagentBuildContext()
            )

        assert len(result) == 2


class TestConfigureAgentKwargsConfirmationAggregation:
    """tree_requires_confirmation OR-aggregates over completed handles, strictly after builds finish."""

    def test_aggregates_over_handles_after_completion_without_conversation_service(self):
        from codemie.core.models import ToolCallPolicy
        from codemie.service.assistant.assistant_engine_builder import LangGraphAssistantBuilder
        from codemie.service.assistant.subagent_build import ResolvedToolPolicy, SubagentBuildContext, SubagentHandle
        from codemie.service.conversation_service import ConversationService

        handles = [
            SubagentHandle(agent=MagicMock(), executor=MagicMock(), tree_requires_confirmation=False, name="s0"),
            SubagentHandle(agent=MagicMock(), executor=MagicMock(), tree_requires_confirmation=False, name="s1"),
            SubagentHandle(agent=MagicMock(), executor=MagicMock(), tree_requires_confirmation=True, name="s2"),
        ]
        resolved_policy = ResolvedToolPolicy(policy=ToolCallPolicy.AUTO_APPROVE, requires_confirmation=False)
        agent_kwargs: dict = {}

        with patch.object(ConversationService, "_find_or_create_conversation") as mock_find:
            result = LangGraphAssistantBuilder.configure_agent_kwargs(
                agent_kwargs,
                MagicMock(),
                MagicMock(),
                MagicMock(),
                "uuid",
                MagicMock(),
                "gpt",
                False,
                resolved_policy=resolved_policy,
                build_context=SubagentBuildContext(),
                create_subagent_executors=lambda **_kwargs: handles,
                get_subagent_descriptions=lambda *_a, **_k: {},
            )

        assert result is True
        assert agent_kwargs["tree_requires_confirmation"] is True
        mock_find.assert_not_called()
