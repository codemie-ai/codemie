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

"""find_unavailable_mcp_links: extra-candidate links keep their node kind; one link on two candidates is reported once."""

from unittest.mock import MagicMock, patch

import pytest

from codemie.core.workflow_models import WorkflowAssistant, WorkflowConfig, WorkflowTool
from codemie.rest_api.models.assistant import MCPServerDetails
from codemie.service.workflow_mcp_links import find_unavailable_mcp_links


def _link(name: str = "gone", config_id: str = "cfg-missing") -> MCPServerDetails:
    return MCPServerDetails(name=name, enabled=True, mcp_config_id=config_id)


def _with_assistant(assistant_id: str | None, *servers: MCPServerDetails) -> WorkflowConfig:
    return WorkflowConfig(
        name="w",
        description="d",
        project="demo",
        assistants=[WorkflowAssistant(id=assistant_id, mcp_servers=list(servers))],
        states=[],
    )


def _with_tool(tool_id: str, server: MCPServerDetails) -> WorkflowConfig:
    return WorkflowConfig(
        name="w",
        description="d",
        project="demo",
        tools=[WorkflowTool(id=tool_id, tool="some_tool", mcp_server=server)],
        states=[],
    )


@pytest.fixture(autouse=True)
def open_mode():
    mode = MagicMock()
    mode.is_component_enabled.return_value = False
    with (
        patch("codemie.service.mcp.access_control.customer_config", mode),
        patch("codemie.service.mcp.access_control.MCPConfig.get_by_ids", return_value=[]),
    ):
        yield


def test_extra_candidate_tool_link_keeps_its_kind():
    result = find_unavailable_mcp_links(_with_assistant("a1"), _with_tool("t1", _link()))
    assert [(link.address.kind, link.address.node_id) for link in result] == [("tool", "t1")]


def test_link_on_both_candidates_reported_once():
    result = find_unavailable_mcp_links(_with_assistant("a1", _link()), _with_assistant("a1", _link()))
    assert len(result) == 1


def test_link_on_both_candidates_without_ids_reported_once():
    result = find_unavailable_mcp_links(_with_assistant(None, _link()), _with_assistant(None, _link()))
    assert len(result) == 1
