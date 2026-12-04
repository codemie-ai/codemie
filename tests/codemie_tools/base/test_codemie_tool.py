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
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools.base import ToolException

from codemie_tools.base.codemie_tool import ASSISTANT_LIMIT_SOURCE, CodeMieTool, apply_assistant_tokens_limit
from codemie_tools.base.errors import TruncatedOutputError

EXECUTION_RESULT = "Execution Result"


class MockCodeMieTool(CodeMieTool):
    """Mock implementation of CodeMieTool for testing."""

    name: str = "ConcreteTool"
    description: str = "A concrete implementation of CodeMieTool for testing"

    def execute(self, *args, **kwargs):
        return EXECUTION_RESULT


@pytest.fixture
def mock_tool():
    """Fixture to create a mock CodeMieTool instance."""
    tool = MockCodeMieTool()
    tool.name = "TestTool"
    tool.base_llm_model_name = "gpt-4.1-mini"
    tool.tokens_size_limit = 100
    tool.throw_truncated_error = True
    tool.truncate_message = "Tool output is truncated."
    return tool


def test_run_success(mock_tool):
    with patch.object(mock_tool.__class__, 'execute', return_value=EXECUTION_RESULT) as mock_execute:
        result = mock_tool._run('arg1', kwarg1='value1')
        mock_execute.assert_called_once_with('arg1', kwarg1='value1')
        assert result == EXECUTION_RESULT


def test_run_exception(mock_tool):
    with patch.object(mock_tool.__class__, 'execute', side_effect=Exception("Test Exception")) as mock_execute:
        with pytest.raises(ToolException) as excinfo:
            mock_tool._run('arg1', kwarg1='value1')
        assert mock_execute.call_count == 1
        assert (
            str(excinfo.value)
            == "Error calling tool: TestTool with: \nArguments: {'kwarg1': 'value1'}. \nThe root cause is: 'Test Exception'"
        )
        mock_execute.assert_any_call('arg1', kwarg1='value1')


def test_run_exception_sanitized(mock_tool):
    with patch.object(mock_tool.__class__, 'execute', side_effect=Exception("Test Exception: PASSWORD: Secret123")):
        result = mock_tool.run('arg1', kwarg1='value1')
        assert (
            "Error calling tool: TestTool with: \nArguments: {}. \nThe root cause is: 'Test Exception: PASSWORD: ***'"
            in result
        )


def test_run_truncates_output_to_token_limit(mock_tool):
    """End-to-end: a tool whose output exceeds tokens_size_limit is actually truncated
    to that many tokens (uses the real tiktoken encoding, no mocks)."""
    from codemie_tools.base.utils import get_encoding

    large_output = "word " * 500
    encoding = get_encoding(mock_tool.base_llm_model_name)
    assert len(encoding.encode(large_output)) > 10  # sanity: there is something to truncate

    mock_tool.throw_truncated_error = False
    mock_tool.tokens_size_limit = 10

    with patch.object(mock_tool.__class__, 'execute', return_value=large_output):
        result = mock_tool._run()

    assert "Tool output is truncated." in result
    truncated_data = result.split("Tool output: ", 1)[1].split("\n\n[Output INCOMPLETE", 1)[0]
    # the surfaced tool data is cut down to the configured limit
    assert len(encoding.encode(truncated_data)) <= 10
    assert len(truncated_data) < len(large_output)


def test_run_does_not_truncate_when_within_limit(mock_tool):
    """A tool whose output fits within tokens_size_limit passes through unchanged."""
    from codemie_tools.base.utils import get_encoding

    output = "short tool output"
    encoding = get_encoding(mock_tool.base_llm_model_name)

    mock_tool.throw_truncated_error = False
    mock_tool.tokens_size_limit = len(encoding.encode(output)) + 50

    with patch.object(mock_tool.__class__, 'execute', return_value=output):
        result = mock_tool._run()

    assert result == output


@patch("codemie_tools.base.codemie_tool.get_encoding")
def test_output_within_token_limit(mock_encoding, mock_tool):
    """Test case where output is within the token limit."""
    mock_encoding.return_value.encode = MagicMock(return_value=["token"] * 50)
    mock_encoding.return_value.decode = MagicMock()

    output = "a" * 50
    result, token_count = mock_tool._limit_output_content(output)

    assert result == output
    assert token_count == 50
    mock_encoding.return_value.encode.assert_called_once_with(str(output))


@patch("codemie_tools.base.codemie_tool.get_encoding")
def test_output_exceeds_token_limit_no_error(mock_encoding, mock_tool):
    """Test case where output exceeds token limit but no error is raised."""
    mock_tool.throw_truncated_error = False
    mock_encoding.return_value.encode = MagicMock(return_value=["token"] * 150)
    mock_encoding.return_value.decode = MagicMock(return_value="truncated_data")

    output = "a" * 150
    result, token_count = mock_tool._limit_output_content(output)

    assert "Tool output is truncated." in result
    assert "Ratio limit/used_tokens: 0.666" in result
    assert token_count == 150
    mock_encoding.return_value.encode.assert_called_once_with(str(output))
    mock_encoding.return_value.decode.assert_called_once_with(["token"] * 100)


@patch("codemie_tools.base.codemie_tool.get_encoding")
def test_output_exceeds_token_limit_with_error(mock_encoding, mock_tool):
    """Test case where output exceeds token limit and an error is raised."""
    mock_encoding.return_value.encode = MagicMock(return_value=["token"] * 150)
    mock_encoding.return_value.decode = MagicMock(return_value="truncated_data")

    output = "a" * 150

    with pytest.raises(TruncatedOutputError) as exc_info:
        mock_tool._limit_output_content(output)

    assert "Tool output is truncated." in str(exc_info.value)
    assert "Ratio limit/used_tokens: 0.666" in str(exc_info.value)
    mock_encoding.return_value.encode.assert_called_once_with(str(output))
    mock_encoding.return_value.decode.assert_called_once_with(["token"] * 100)


@patch("codemie_tools.base.codemie_tool.get_encoding")
def test_empty_output(mock_encoding, mock_tool):
    """Test case with empty output."""
    mock_encoding.return_value.encode = MagicMock(return_value=[])
    mock_encoding.return_value.decode = MagicMock()

    output = ""
    result, token_count = mock_tool._limit_output_content(output)

    assert result == output
    assert token_count == 0
    mock_encoding.return_value.encode.assert_called_once_with(str(output))


@patch("codemie_tools.base.codemie_tool.get_encoding")
def test_large_output_truncation(mock_encoding, mock_tool):
    """Test case with large output that triggers truncation."""
    mock_encoding.return_value.encode = MagicMock(return_value=["token"] * 1000)
    mock_encoding.return_value.decode = MagicMock(return_value="truncated_large_output")

    output = "a" * 1000
    mock_tool.throw_truncated_error = False
    result, token_count = mock_tool._limit_output_content(output)

    assert "Tool output is truncated." in result
    assert "truncated_large_output" in result
    assert token_count == 1000
    mock_encoding.return_value.encode.assert_called_once_with(str(output))
    mock_encoding.return_value.decode.assert_called_once_with(["token"] * 100)


@patch("codemie_tools.base.codemie_tool.logger")
@patch("codemie_tools.base.codemie_tool.get_encoding")
def test_logging_when_output_exceeds_limit(mock_encoding, mock_logger, mock_tool):
    """
    Test case to ensure a logging statement appears when output exceeds token limit.
    """
    # Mock tiktoken encoding behavior
    mock_encoding.return_value.encode = MagicMock(return_value=["token"] * 150)
    mock_encoding.return_value.decode = MagicMock(return_value="truncated_data")

    output = "a" * 150
    mock_tool.throw_truncated_error = False

    mock_tool._limit_output_content(output)

    # Check that the error message was logged
    mock_logger.error.assert_called_once()
    error_call_args = mock_logger.error.call_args[0][0]
    assert "TestTool output is too long: 150 tokens." in error_call_args
    assert "Ratio limit/used_tokens:" in error_call_args


@patch("codemie_tools.base.codemie_tool.get_encoding")
def test_truncated_output_error_raised(mock_encoding, mock_tool):
    """
    Test case to ensure TruncatedOutputError is raised when throw_truncated_error is True.
    """
    # Mock tiktoken encoding behavior
    mock_encoding.return_value.encode = MagicMock(return_value=["token"] * 150)
    mock_encoding.return_value.decode = MagicMock(return_value="truncated_data")

    output = "a" * 150

    with pytest.raises(TruncatedOutputError) as exc_info:
        mock_tool._limit_output_content(output)

    # Check the error message
    assert "Tool output is truncated." in str(exc_info.value)
    assert "Ratio limit/used_tokens: 0.666" in str(exc_info.value)


class TestTruncationNotice:
    """The truncation text names the limit, its source and warns the output is incomplete."""

    @pytest.fixture
    def tool(self):
        tool = MockCodeMieTool()
        tool.tokens_size_limit = 5
        tool.throw_truncated_error = False
        return tool

    def test_default_source_is_tool_default(self, tool):
        assert tool.tokens_size_limit_source == "tool default"

    def test_truncated_output_names_limit_source_and_incomplete(self, tool):
        tool.tokens_size_limit_source = "workflow limit_tool_output_tokens"

        result, _ = tool._limit_output_content("word " * 500)

        assert result.startswith("Tool output is truncated. Ratio limit/used_tokens: ")
        assert "Tool output: " in result
        assert "5 tokens" in result
        assert "workflow limit_tool_output_tokens" in result
        assert "INCOMPLETE" in result
        assert "write back" in result

    def test_truncated_error_carries_same_text(self, tool):
        tool.throw_truncated_error = True
        tool.tokens_size_limit_source = "assistant tools_tokens_size_limit"

        with pytest.raises(TruncatedOutputError) as exc_info:
            tool._limit_output_content("word " * 500)

        assert "assistant tools_tokens_size_limit" in str(exc_info.value)
        assert "INCOMPLETE" in str(exc_info.value)
        assert "Ratio limit/used_tokens:" in str(exc_info.value)

    def test_tool_default_source_names_the_settings_to_raise(self, tool):
        result, _ = tool._limit_output_content("word " * 500)

        assert "tools_tokens_size_limit" in result
        assert "limit_tool_output_tokens" in result
        assert "Raising tool default" not in result

    def test_configured_source_is_named_as_the_setting_to_raise(self, tool):
        tool.tokens_size_limit_source = "workflow limit_tool_output_tokens"

        result, _ = tool._limit_output_content("word " * 500)

        assert "Raising workflow limit_tool_output_tokens lifts the limit." in result

    def test_log_line_names_source(self, tool):
        tool.tokens_size_limit_source = "tool default"
        with patch("codemie_tools.base.codemie_tool.logger") as mock_logger:
            tool._limit_output_content("word " * 500)

        assert "tool default" in mock_logger.error.call_args[0][0]

    def test_apply_tokens_limit_truncates_over_limit_output(self, tool):
        result = tool.apply_tokens_limit("word " * 500)

        assert isinstance(result, str)
        assert result.startswith("Tool output is truncated.")
        assert "INCOMPLETE" in result

    def test_apply_tokens_limit_passes_through_under_limit_output(self, tool):
        tool.tokens_size_limit = 1000

        assert tool.apply_tokens_limit("short output") == "short output"


class TestApplyAssistantTokensLimit:
    """An assistant-level limit overrides tool defaults but never a limit propagated by the workflow."""

    @pytest.fixture
    def tool(self):
        return MockCodeMieTool()

    def test_sets_limit_and_source_on_tool_default(self, tool):
        apply_assistant_tokens_limit(tool, 3000)

        assert tool.tokens_size_limit == 3000
        assert tool.tokens_size_limit_source == ASSISTANT_LIMIT_SOURCE == "assistant tools_tokens_size_limit"

    @pytest.mark.parametrize(
        "workflow_source",
        ["workflow limit_tool_output_tokens", "workflow tool step tokens_size_limit"],
    )
    def test_keeps_a_workflow_limit(self, tool, workflow_source):
        tool.tokens_size_limit = 100000
        tool.tokens_size_limit_source = workflow_source

        apply_assistant_tokens_limit(tool, 3000)

        assert tool.tokens_size_limit == 100000
        assert tool.tokens_size_limit_source == workflow_source

    @pytest.mark.parametrize("limit", [None, 0])
    def test_unset_limit_changes_nothing(self, tool, limit):
        original_limit = tool.tokens_size_limit

        apply_assistant_tokens_limit(tool, limit)

        assert tool.tokens_size_limit == original_limit
        assert tool.tokens_size_limit_source == "tool default"

    def test_tool_without_a_limit_attribute_is_left_alone(self):
        plain_tool = SimpleNamespace(name="plain")

        apply_assistant_tokens_limit(plain_tool, 3000)

        assert not hasattr(plain_tool, "tokens_size_limit")
        assert not hasattr(plain_tool, "tokens_size_limit_source")

    def test_tool_with_a_limit_but_no_source_field_gets_only_the_limit(self):
        legacy_tool = SimpleNamespace(tokens_size_limit=30000)

        apply_assistant_tokens_limit(legacy_tool, 3000)

        assert legacy_tool.tokens_size_limit == 3000
        assert not hasattr(legacy_tool, "tokens_size_limit_source")

    def test_a_later_assistant_limit_replaces_an_earlier_one(self, tool):
        apply_assistant_tokens_limit(tool, 3000)

        apply_assistant_tokens_limit(tool, 8000)

        assert tool.tokens_size_limit == 8000
        assert tool.tokens_size_limit_source == ASSISTANT_LIMIT_SOURCE


class TestPostProcessOutputContent:
    """Tests for _post_process_output_content ensuring tool outputs are always strings.

    Background: LangChain >= 0.3.77 added "file" to TOOL_MESSAGE_BLOCK_TYPES.
    When a tool returns a list of dicts with "type": "file" (e.g. GitHub Contents API
    directory listing), LangChain/LangGraph treat it as valid content blocks and pass
    it through to the LLM without JSON-serialization. Azure OpenAI rejects "file"
    content blocks, causing a 400 error.
    """

    @pytest.fixture
    def tool(self):
        return MockCodeMieTool()

    def test_string_output_returned_as_is(self, tool):
        """String output should pass through unchanged."""
        output = "some text result"
        result = tool._post_process_output_content(output)
        assert result == "some text result"
        assert isinstance(result, str)

    def test_dict_output_serialized_to_json(self, tool):
        """Dict output (e.g. single GitHub file response) must be JSON-serialized."""
        output = {"type": "file", "name": "README.md", "size": 100}
        result = tool._post_process_output_content(output)
        assert isinstance(result, str)
        assert json.loads(result) == output

    def test_list_of_file_dicts_serialized_to_json(self, tool):
        """List of dicts with type=file (GitHub directory listing) must be JSON-serialized.

        This is the exact scenario that causes the Azure OpenAI 400 error:
        LangChain treats [{"type": "file", ...}] as valid content blocks
        and sends them to the API without serialization.
        """
        output = [
            {"type": "file", "name": "README.md", "path": "README.md", "size": 100},
            {"type": "file", "name": "main.py", "path": "main.py", "size": 200},
        ]
        result = tool._post_process_output_content(output)
        assert isinstance(result, str)
        assert json.loads(result) == output

    def test_list_of_mixed_dicts_serialized_to_json(self, tool):
        """Mixed list of dicts (files + dirs) must also be JSON-serialized."""
        output = [
            {"type": "file", "name": "README.md"},
            {"type": "dir", "name": "src"},
        ]
        result = tool._post_process_output_content(output)
        assert isinstance(result, str)
        assert json.loads(result) == output

    def test_list_of_strings_serialized_to_json(self, tool):
        """List of strings (e.g. file tree) must be JSON-serialized."""
        output = ["src/main.py", "src/utils.py", "README.md"]
        result = tool._post_process_output_content(output)
        assert isinstance(result, str)
        assert json.loads(result) == output

    def test_nested_dict_serialized_to_json(self, tool):
        """Nested dict structures must be JSON-serialized."""
        output = {"data": {"items": [1, 2, 3]}, "total": 3}
        result = tool._post_process_output_content(output)
        assert isinstance(result, str)
        assert json.loads(result) == output

    def test_empty_string_returned_as_is(self, tool):
        """Empty string should pass through unchanged."""
        result = tool._post_process_output_content("")
        assert result == ""
        assert isinstance(result, str)


class TestRunOutputAlwaysString:
    """Tests that _run() always returns a string regardless of execute() return type.

    This ensures tool outputs are never misinterpreted as LLM content blocks.
    """

    @pytest.fixture
    def tool(self):
        tool = MockCodeMieTool()
        tool.tokens_size_limit = 100_000
        tool.throw_truncated_error = False
        return tool

    @patch("codemie_tools.base.codemie_tool.get_encoding")
    def test_run_with_dict_execute_returns_string(self, mock_encoding, tool):
        """When execute() returns a dict, _run() must return a JSON string."""
        mock_encoding.return_value.encode = MagicMock(return_value=["t"] * 50)

        github_response = {"type": "file", "name": "README.md", "content": "decoded"}
        with patch.object(tool.__class__, "execute", return_value=github_response):
            result = tool._run()
        assert isinstance(result, str)
        assert json.loads(result) == github_response

    @patch("codemie_tools.base.codemie_tool.get_encoding")
    def test_run_with_file_list_execute_returns_string(self, mock_encoding, tool):
        """When execute() returns a list of file dicts, _run() must return a JSON string.

        This is the root cause of the Azure OpenAI 400 error.
        """
        mock_encoding.return_value.encode = MagicMock(return_value=["t"] * 50)

        github_dir_listing = [
            {"type": "file", "name": "README.md", "size": 100},
            {"type": "file", "name": "setup.py", "size": 200},
        ]
        with patch.object(tool.__class__, "execute", return_value=github_dir_listing):
            result = tool._run()
        assert isinstance(result, str)
        assert json.loads(result) == github_dir_listing
