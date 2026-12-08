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

import pytest
import typing
from unittest.mock import ANY, MagicMock, Mock, patch
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool
from pydantic import BaseModel

from codemie.rest_api.security.workflow_context import set_current_workflow_id
from codemie.agents.assistant_agent import AIToolsAgent, TaskResult, get_react_json_prompt_template
from codemie.agents.callbacks.agent_streaming_callback import AgentStreamingCallback
from codemie.agents.callbacks.monitoring_callback import MonitoringCallback
from codemie.core.constants import ASSISTANT_ID, ChatRole
from codemie.core.thread import ThreadedGenerator
from codemie.core.models import AssistantChatRequest, ChatMessage, HumanMessage, AIMessage
from codemie.rest_api.security.user import User


class MockTool(BaseTool):
    """Mock tool for testing."""

    name: str = "mock_tool"  # Add type annotation as required by Pydantic
    description: str = "A mock tool for testing purposes"

    def _run(self, *args: typing.Any, **kwargs: typing.Dict[str, typing.Any]) -> str:
        return "Mock tool result"


class OutputSchema(BaseModel):
    example_field: list[str]


@pytest.fixture
def mock_thread_generator():
    return MagicMock(spec=ThreadedGenerator)


@pytest.fixture
def mock_llm():
    class MockLLM:
        def __init__(self):
            self.callbacks = []

    return MockLLM()


@pytest.fixture
def mock_tools():
    return [MockTool()]


@pytest.fixture
def assistant_request():
    return AssistantChatRequest(
        conversation_id="example_conversation_id",
        system_prompt="example_system_prompt",
        history=[],
        text="Test input",
        file_names=["example_file_name"],
    )


@pytest.fixture
def mock_user() -> MagicMock:
    mock_user = MagicMock(spec=User)
    mock_user.id = "example_user_id"
    mock_user.name = "example_user_id"
    mock_user.username = "example_user_id"
    return mock_user


@pytest.fixture
def agent(mock_thread_generator: MagicMock, assistant_request: MagicMock, mock_user: MagicMock) -> AIToolsAgent:
    return AIToolsAgent(
        agent_name="TestAgent",
        description="A test agent",
        tools=[],
        request=assistant_request,
        system_prompt="Test prompt",
        request_uuid="test-uuid",
        user=mock_user,
        llm_model="test-llm-model",
        thread_generator=mock_thread_generator,
    )


@pytest.fixture
def structured_agent(
    mock_thread_generator: MagicMock, assistant_request: MagicMock, mock_user: MagicMock
) -> AIToolsAgent:
    return AIToolsAgent(
        agent_name="TestAgent",
        description="A test agent",
        tools=[],
        request=assistant_request,
        output_schema=OutputSchema,
        system_prompt="Test prompt",
        request_uuid="test-uuid",
        user=mock_user,
        llm_model="test-llm-model",
        thread_generator=mock_thread_generator,
    )


def test_react_prompt_keeps_unescaped_json_in_system_prompt_literal() -> None:
    system_prompt = 'Return {"file_path": "x", "comment": "y"}'
    prompt = get_react_json_prompt_template(system_prompt)

    messages = prompt.format_messages(
        input="hello",
        tools="TOOL_DESCRIPTION_MARKER",
        tool_names="tool_a",
        agent_scratchpad=[],
    )

    system_content = messages[0].content
    assert 'Return {"file_path": "x", "comment": "y"}' in system_content
    assert "TOOL_DESCRIPTION_MARKER" in system_content


def test_react_prompt_substitutes_tools_and_tool_names_placeholders() -> None:
    prompt = get_react_json_prompt_template("Be helpful.")

    messages = prompt.format_messages(
        input="hello",
        tools="TOOL_DESCRIPTION_MARKER",
        tool_names="tool_a, tool_b",
        agent_scratchpad=[],
    )

    system_content = messages[0].content
    assert "{tools}" not in system_content
    assert "{tool_names}" not in system_content
    assert "TOOL_DESCRIPTION_MARKER" in system_content
    assert "The only values that should be in the \"action\" field are: tool_a, tool_b" in system_content
    # The framework's literal JSON examples (escaped as {{ }} in the template) render as single braces.
    assert '"action": "Final Answer"' in system_content


def test_init_agent(
    agent,
    mock_thread_generator: MagicMock,
    assistant_request: AssistantChatRequest,
    mock_user: MagicMock,
    mock_tools: list,
) -> None:
    agent.tools = mock_tools
    with (
        patch("codemie.agents.assistant_agent.create_tool_calling_agent", return_value=MagicMock()),
        patch.object(AIToolsAgent, "get_prompt_template"),
    ):
        agent._configure_tools([])


def test_configure_tools_sends_the_assistant_id_in_the_tool_metadata(
    agent: AIToolsAgent,
    mock_tools: list,
) -> None:
    """The tool-usage metrics need a stable key, and this runtime was the one not sending it.

    `langgraph_agent._configure_tools` has always put `ASSISTANT_ID` in the tool metadata; this path sent
    only `AGENT_NAME`, so the attribute existed for some assistants and not others and a tool-usage table
    had nothing but the mutable name to group on. A rename re-buckets that table's whole history.
    """
    agent.tools = mock_tools
    agent.assistant = MagicMock(id="asst-42", project="test-project")

    with (
        patch("codemie.agents.assistant_agent.create_tool_calling_agent", return_value=MagicMock()),
        patch.object(AIToolsAgent, "get_prompt_template"),
    ):
        agent._configure_tools([])

    assert mock_tools[0].metadata[ASSISTANT_ID] == "asst-42"


def test_configure_tools_sends_no_assistant_id_when_there_is_no_assistant(
    agent: AIToolsAgent,
    mock_tools: list,
) -> None:
    """Empty, not a fabricated string: an ad-hoc run belongs to no assistant, and inventing a key for it
    would create a bucket in the tool-usage table that names nothing."""
    agent.tools = mock_tools
    agent.assistant = None

    with (
        patch("codemie.agents.assistant_agent.create_tool_calling_agent", return_value=MagicMock()),
        patch.object(AIToolsAgent, "get_prompt_template"),
    ):
        agent._configure_tools([])

    assert mock_tools[0].metadata[ASSISTANT_ID] == ""


def test_configure_tools_stamps_the_trusted_ids_over_request_metadata(
    agent: AIToolsAgent, mock_tools: typing.Any
) -> None:
    agent.request.metadata = {"assistant_id": "forged", "workflow_id": "forged"}
    agent.assistant = MagicMock(id="assistant-1", project="proj", tools_tokens_size_limit=None)
    agent.tools = mock_tools

    set_current_workflow_id("wf-1")
    try:
        with (
            patch("codemie.agents.assistant_agent.create_tool_calling_agent", return_value=MagicMock()),
            patch.object(AIToolsAgent, "get_prompt_template"),
        ):
            agent._configure_tools([])
    finally:
        set_current_workflow_id(None)

    assert mock_tools[0].metadata["assistant_id"] == "assistant-1"
    assert mock_tools[0].metadata["workflow_id"] == "wf-1"


@pytest.mark.parametrize(
    ("assistant_limit", "expected_limit", "expected_source"),
    [(10, 10, "assistant tools_tokens_size_limit"), (None, 30000, "tool default")],
)
def test_configure_tools_labels_the_limit_source(
    agent: AIToolsAgent, assistant_limit: typing.Optional[int], expected_limit: int, expected_source: str
) -> None:
    from codemie_tools.base.codemie_tool import CodeMieTool

    class LimitedTool(CodeMieTool):
        name: str = "limited_tool"
        description: str = "tool"
        tokens_size_limit: int = 30000

        def execute(self, *args: typing.Any, **kwargs: typing.Any) -> str:
            return "ok"

    tool = LimitedTool()
    agent.assistant = MagicMock(id="assistant-1", project="proj", tools_tokens_size_limit=assistant_limit)
    agent.tools = [tool]

    with (
        patch("codemie.agents.assistant_agent.create_tool_calling_agent", return_value=MagicMock()),
        patch.object(AIToolsAgent, "get_prompt_template"),
    ):
        agent._configure_tools([])

    assert tool.tokens_size_limit == expected_limit
    assert tool.tokens_size_limit_source == expected_source


def test_configure_tools_keeps_workflow_limit_over_assistant_limit(agent: AIToolsAgent) -> None:
    from codemie_tools.base.codemie_tool import CodeMieTool

    class LimitedTool(CodeMieTool):
        name: str = "limited_tool"
        description: str = "tool"

        def execute(self, *args: typing.Any, **kwargs: typing.Any) -> str:
            return "ok"

    tool = LimitedTool()
    tool.tokens_size_limit = 100000
    tool.tokens_size_limit_source = "workflow limit_tool_output_tokens"
    agent.assistant = MagicMock(id="assistant-1", project="proj", tools_tokens_size_limit=10)
    agent.tools = [tool]

    with (
        patch("codemie.agents.assistant_agent.create_tool_calling_agent", return_value=MagicMock()),
        patch.object(AIToolsAgent, "get_prompt_template"),
    ):
        agent._configure_tools([])

    assert tool.tokens_size_limit == 100000
    assert tool.tokens_size_limit_source == "workflow limit_tool_output_tokens"


def test_configure_callbacks_with_stream_steps(
    agent: AIToolsAgent, mock_llm: typing.Any, mock_thread_generator: MagicMock
) -> None:
    mock_thread_generator.is_closed.return_value = False

    callbacks = agent.configure_callbacks(mock_llm)

    assert any(isinstance(callback, MonitoringCallback) for callback in callbacks), "MonitoringCallback not found"
    assert any(
        isinstance(callback, AgentStreamingCallback) for callback in callbacks
    ), "AgentStreamingCallback not found"
    assert isinstance(callbacks[1], AgentStreamingCallback), "AgentStreamingCallback is not initialized properly"
    assert callbacks[1].gen == mock_thread_generator, "AgentStreamingCallback does not have the correct generator"


def test_configure_callbacks_without_stream_steps(agent: AIToolsAgent, mock_llm: typing.Any) -> None:
    agent.stream_steps = False  # Disable streaming

    callbacks = agent.configure_callbacks(mock_llm)

    assert any(isinstance(callback, MonitoringCallback) for callback in callbacks), "MonitoringCallback not found"
    assert not any(
        isinstance(callback, AgentStreamingCallback) for callback in callbacks
    ), "AgentStreamingCallback should not be initialized"


def test_callbacks_added_to_llm(agent: AIToolsAgent, mock_llm: typing.Any) -> None:
    agent.configure_callbacks(mock_llm)

    assert len(mock_llm.callbacks) > 0, "Callbacks not added to LLM"
    assert any(
        isinstance(callback, MonitoringCallback) for callback in mock_llm.callbacks
    ), "MonitoringCallback not found in LLM callbacks"


def test_unique_callbacks(agent: AIToolsAgent, mock_llm: typing.Any) -> None:
    # Add an existing callback to LLM
    existing_callback = MonitoringCallback()
    mock_llm.callbacks.append(existing_callback)

    callbacks = agent.configure_callbacks(mock_llm)

    # Ensure no duplicate MonitoringCallback is added
    assert (
        len([cb for cb in callbacks if isinstance(cb, MonitoringCallback)]) == 1
    ), "Duplicate MonitoringCallback found"


def test_callbacks_with_no_initial_callbacks(agent: AIToolsAgent, mock_llm: typing.Any) -> None:
    mock_llm.callbacks = []  # Set no initial callbacks

    agent.configure_callbacks(mock_llm)

    assert len(mock_llm.callbacks) > 0, "Callbacks should be initialized when LLM has no initial callbacks"


@pytest.mark.parametrize(
    "input_text,history,file_names,expected_input,expected_history",
    [
        ("", [], None, ANY, []),
        ("Custom Input", [], None, "Custom Input", []),
        ("", [ChatMessage(role=ChatRole.USER, message="Hello")], None, ANY, [HumanMessage(content="Hello")]),
    ],
    ids=["empty_input_no_history", "custom_input_no_history", "empty_input_with_history"],
)
def test_get_inputs(agent, input_text, history, file_names, expected_input, expected_history):
    agent.request = Mock(history=history, file_names=file_names)
    inputs = agent._get_inputs(input_text)

    assert 'input' in inputs
    assert 'chat_history' in inputs
    assert inputs['input'] == expected_input
    assert inputs['chat_history'] == expected_history


def test_output_schema_existence(structured_agent: AIToolsAgent):
    assert issubclass(structured_agent.output_schema, BaseModel)


def test_structured_agent_creation_method(structured_agent: AIToolsAgent, monkeypatch):
    structured_agent.tools = [MagicMock()]

    # Patch only the method you want to test
    structured_agent._create_structured_tool_calling_agent = MagicMock(return_value=MagicMock())
    with patch("codemie.agents.assistant_agent.AgentExecutor"):
        monkeypatch.setattr("codemie.agents.assistant_agent.llm_service.get_react_llms", lambda: ["other-llm-model"])

        structured_agent.init_agent()

    structured_agent._create_structured_tool_calling_agent.assert_called_once()


@patch("codemie.repository.base_file_repository.FileObject.from_encoded_url")
def test_invoke_task_exception(mock_decoded_file, agent):
    mock_decoded_file.return_value = MagicMock()

    agent.is_pure_chain = Mock(return_value=True)
    agent._invoke_agent = Mock(side_effect=Exception("Test error"))
    result = agent.invoke_task("Test input")
    assert isinstance(result, TaskResult)
    assert not result.success
    assert "Test error" in result.result


@pytest.mark.parametrize(
    "history,expected",
    [
        (
            [
                ChatMessage(role=ChatRole.USER, message="Hello"),
                ChatMessage(role=ChatRole.ASSISTANT, message="Hi there"),
                ChatMessage(role=ChatRole.ASSISTANT, message="System message"),
            ],
            [HumanMessage(content="Hello"), AIMessage(content="Hi there"), AIMessage(content="System message")],
        ),
        ([], []),
        ([ChatMessage(role=ChatRole.USER, message="Test")], [HumanMessage(content="Test")]),
        (
            [
                ChatMessage(role=ChatRole.ASSISTANT, message="System message"),
                ChatMessage(role=ChatRole.USER, message="User message"),
                ChatMessage(role=ChatRole.ASSISTANT, message="Assistant message"),
            ],
            [
                AIMessage(content="System message"),
                HumanMessage(content="User message"),
                AIMessage(content="Assistant message"),
            ],
        ),
    ],
    ids=["mixed_messages", "empty_history", "single_user_message", "system_user_assistant_messages"],
)
def test_transform_history(agent, history, expected):
    transformed = agent._transform_history(history)
    assert len(transformed) == len(expected)
    for t, e in zip(transformed, expected):
        assert isinstance(t, type(e))
        assert t.content == e.content
    assert all(isinstance(msg, HumanMessage) for msg in transformed if isinstance(msg, HumanMessage))
    assert all(isinstance(msg, AIMessage) for msg in transformed if isinstance(msg, AIMessage))

    original_order = [msg.role for msg in history if msg.role in (ChatRole.USER, ChatRole.ASSISTANT)]
    transformed_order = [type(msg) for msg in transformed]
    assert len(original_order) == len(transformed_order)
    for orig, trans in zip(original_order, transformed_order):
        if orig == ChatRole.USER:
            assert trans == HumanMessage
        elif orig == ChatRole.ASSISTANT:
            assert trans == AIMessage


@pytest.mark.parametrize(
    "history,expected_length",
    [
        (
            [
                HumanMessage(content="Hello"),
                AIMessage(content=""),
                HumanMessage(content="How are you?"),
                AIMessage(content=""),
                AIMessage(content="I'm good, thanks!"),
            ],
            3,
        ),
        ([], 0),
        ([HumanMessage(content=""), AIMessage(content="")], 0),
        ([HumanMessage(content="Test")], 1),
    ],
    ids=["mixed_content_and_empty_messages", "empty_history", "all_empty_messages", "single_non_empty_message"],
)
def test_filter_history(history, expected_length):
    filtered = AIToolsAgent._filter_history(history)
    assert len(filtered) == expected_length
    assert all(msg.content for msg in filtered)


def test_get_inputs_skips_compaction_when_feature_flag_disabled(agent):
    agent.request = Mock(
        history=[ChatMessage(role=ChatRole.USER, message="Hello")],
        file_names=None,
    )

    with (
        patch("codemie.agents.assistant_agent.DynamicConfigService.get_typed_value", return_value=False),
        patch("codemie.agents.assistant_agent.ConversationHistoryCompactionService.compact_messages") as compact_mock,
    ):
        inputs = agent._get_inputs("Custom Input")

    compact_mock.assert_not_called()
    assert inputs["input"] == "Custom Input"
    assert inputs["chat_history"] == [HumanMessage(content="Hello")]


def test_transform_history_keeps_rich_messages_only_when_feature_flag_enabled():
    history = [
        HumanMessage(content="Hello"),
        AIMessage(content="", tool_calls=[{"id": "tool-call-1", "name": "search_tool", "args": {"query": "test"}}]),
        ToolMessage(content="tool output", tool_call_id="tool-call-1", name="search_tool"),
    ]

    with patch("codemie.agents.assistant_agent.DynamicConfigService.get_typed_value", return_value=True):
        transformed = AIToolsAgent._transform_history(history)
        filtered = AIToolsAgent._filter_history(transformed)

    assert transformed == history
    assert filtered == history


def test_filter_history_drops_orphan_tool_messages_when_rich_history_enabled():
    history = [
        HumanMessage(content="Hello"),
        AIMessage(content="", tool_calls=[{"id": "tool-call-1", "name": "search_tool", "args": {"query": "test"}}]),
        ToolMessage(content="tool output", tool_call_id="tool-call-1", name="search_tool"),
        ToolMessage(content="duplicate tool output", tool_call_id="tool-call-1", name="search_tool"),
        ToolMessage(content="orphan tool output", tool_call_id="tool-call-2", name="skill_tool"),
        AIMessage(content="Done"),
    ]

    with patch.object(AIToolsAgent, "_is_conversation_replay_v2_enabled", return_value=True):
        filtered = AIToolsAgent._filter_history(history)

    assert filtered == [
        HumanMessage(content="Hello"),
        AIMessage(content="", tool_calls=[{"id": "tool-call-1", "name": "search_tool", "args": {"query": "test"}}]),
        ToolMessage(content="tool output", tool_call_id="tool-call-1", name="search_tool"),
        AIMessage(content="Done"),
    ]


def test_filter_history_drops_trailing_unmatched_assistant_tool_call_when_rich_history_enabled():
    history = [
        HumanMessage(content="Hello"),
        AIMessage(content="", tool_calls=[{"id": "tool-call-1", "name": "search_tool", "args": {"query": "test"}}]),
    ]

    with patch.object(AIToolsAgent, "_is_conversation_replay_v2_enabled", return_value=True):
        filtered = AIToolsAgent._filter_history(history)

    assert filtered == [HumanMessage(content="Hello")]


def test_filter_history_drops_earlier_consecutive_unmatched_assistant_tool_call_when_rich_history_enabled():
    first_call = AIMessage(
        content="",
        tool_calls=[{"id": "tool-call-1", "name": "search_tool", "args": {"query": "first"}}],
    )
    second_call = AIMessage(
        content="",
        tool_calls=[{"id": "tool-call-2", "name": "skill_tool", "args": {"skill": "epam-simple-deck"}}],
    )
    history = [
        HumanMessage(content="Hello"),
        first_call,
        second_call,
        ToolMessage(content="skill output", tool_call_id="tool-call-2", name="skill_tool"),
        AIMessage(content="Done"),
    ]

    with patch.object(AIToolsAgent, "_is_conversation_replay_v2_enabled", return_value=True):
        filtered = AIToolsAgent._filter_history(history)

    assert filtered == [
        HumanMessage(content="Hello"),
        second_call,
        ToolMessage(content="skill output", tool_call_id="tool-call-2", name="skill_tool"),
        AIMessage(content="Done"),
    ]
