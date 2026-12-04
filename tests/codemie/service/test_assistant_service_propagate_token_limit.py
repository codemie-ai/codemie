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

"""AssistantService.propagate_token_limit records where a tool's output limit came from."""

from unittest.mock import MagicMock, patch

import pytest

from codemie_tools.base.codemie_tool import CodeMieTool
from codemie_tools.core.project_management.confluence.models import ConfluenceConfig
from codemie_tools.core.project_management.confluence.tools import GenericConfluenceTool
from codemie.service.assistant_service import AssistantService

WORKFLOW_SOURCE = "workflow limit_tool_output_tokens"


class _EchoTool(CodeMieTool):
    name: str = "echo_tool"
    description: str = "Echo tool for tests"

    def execute(self, *args, **kwargs):
        return "ok"


@pytest.fixture
def assistant():
    assistant = MagicMock()
    assistant.name = "wf-assistant"
    return assistant


def test_sets_limit_and_source_on_codemie_tool(assistant):
    tool = _EchoTool()

    AssistantService.propagate_token_limit(assistant, [tool], 100000, source=WORKFLOW_SOURCE)

    assert tool.tokens_size_limit == 100000
    assert tool.tokens_size_limit_source == WORKFLOW_SOURCE


def test_source_defaults_to_tool_default(assistant):
    tool = _EchoTool()

    AssistantService.propagate_token_limit(assistant, [tool], 5000)

    assert tool.tokens_size_limit == 5000
    assert tool.tokens_size_limit_source == "tool default"


def test_skips_objects_without_the_limit_attribute(assistant):
    plain = object()

    AssistantService.propagate_token_limit(assistant, [plain], 100000, source=WORKFLOW_SOURCE)

    assert not hasattr(plain, "tokens_size_limit")
    assert not hasattr(plain, "tokens_size_limit_source")


def test_tool_with_limit_but_no_source_field_keeps_working(assistant):
    class LimitOnly:
        name = "limit_only"
        tokens_size_limit = 1

    tool = LimitOnly()

    AssistantService.propagate_token_limit(assistant, [tool], 7, source=WORKFLOW_SOURCE)

    assert tool.tokens_size_limit == 7


def test_propagated_limit_survives_a_confluence_page_read_and_names_its_source(assistant):
    config = ConfluenceConfig(url="https://confluence.example.com", token="t", username="u", cloud=False)
    tool = GenericConfluenceTool(config=config)
    page = MagicMock(status_code=200, reason="OK")
    page.text = "<h1>Page</h1><p>" + "alpha beta gamma delta " * 8000 + "</p>"

    AssistantService.propagate_token_limit(assistant, [tool], 100000, source=WORKFLOW_SOURCE)
    with (
        patch('codemie_tools.core.project_management.confluence.tools.Confluence') as confluence_class,
        patch('codemie_tools.core.project_management.confluence.tools.validate_creds'),
    ):
        confluence_class.return_value.request.return_value = page
        full = tool._run(method="GET", relative_url="/rest/api/content/1", params="{}")

    assert tool.tokens_size_limit == 100000
    assert "Tool output is truncated." not in full

    AssistantService.propagate_token_limit(assistant, [tool], 100, source=WORKFLOW_SOURCE)
    truncated = tool.apply_tokens_limit(full)
    assert "100 tokens" in truncated
    assert WORKFLOW_SOURCE in truncated
