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

"""save_validation MCP gate: unavailable links reach resource validation for json, stay an early refusal for text."""

from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import ValidationException
from codemie.core.workflow_models import WorkflowAssistant, WorkflowConfig, WorkflowErrorFormat
from codemie.rest_api.models.assistant import MCPServerDetails
from codemie.service.workflow import save_validation


def _config(*servers: MCPServerDetails) -> WorkflowConfig:
    return WorkflowConfig(
        name="w",
        description="d",
        project="demo",
        assistants=[WorkflowAssistant(id="a1", mcp_servers=list(servers))],
        states=[],
    )


def _link(name: str = "gone", config_id: str = "cfg-missing") -> MCPServerDetails:
    return MCPServerDetails(name=name, enabled=True, mcp_config_id=config_id)


@pytest.fixture
def open_mode():
    mode = MagicMock()
    mode.is_component_enabled.return_value = False
    with (
        patch("codemie.service.mcp.access_control.customer_config", mode),
        patch("codemie.service.mcp.access_control.MCPConfig.get_by_ids", return_value=[]),
    ):
        yield


def test_gate_json_returns_unavailable_links_for_resource_validation(open_mode):
    links = save_validation._gate_mcp_servers(_config(_link()), None, WorkflowErrorFormat.JSON)

    assert [(link.address.kind, link.address.index, link.server.name) for link in links] == [("assistant", 0, "gone")]


def test_gate_text_keeps_early_plain_refusal(open_mode):
    with pytest.raises(ValidationException, match="MCP server not available in the catalogue: 'gone'"):
        save_validation._gate_mcp_servers(_config(_link()), None, WorkflowErrorFormat.STRING)


def test_gate_json_duplicates_still_refused_early(open_mode):
    with pytest.raises(ValidationException, match="more than once"):
        save_validation._gate_mcp_servers(_config(_link(), _link()), None, WorkflowErrorFormat.JSON)


def test_gate_json_request_dump_reports_a_link_present_on_both_candidates_once(open_mode):
    config = _config(_link())
    request_dump = config.model_dump()

    links = save_validation._gate_mcp_servers(config, request_dump, WorkflowErrorFormat.JSON)

    assert [link.server.name for link in links] == ["gone"]


def test_gate_json_catalogue_read_failure_is_kept_apart_from_configuration_errors():
    mode = MagicMock()
    mode.is_component_enabled.return_value = False
    with (
        patch("codemie.service.mcp.access_control.customer_config", mode),
        patch("codemie.service.mcp.access_control.MCPConfig.get_by_ids", side_effect=RuntimeError("db down")),
    ):
        with pytest.raises(save_validation.McpCatalogReadError, match="db down"):
            save_validation._gate_mcp_servers(_config(_link()), None, WorkflowErrorFormat.JSON)


def test_validate_workflow_forwards_unavailable_mcp_to_resource_validation():
    from codemie.workflows.workflow import WorkflowExecutor

    config = MagicMock(states=[1], mode="sequential")
    sentinel = [object()]
    with (
        patch("codemie.workflows.workflow.validate_workflow_execution_config_yaml"),
        patch("codemie.workflows.workflow.validate_workflow_config_resources_availability") as avail,
        patch("codemie.workflows.workflow.WorkflowExecutor.create_executor"),
    ):
        WorkflowExecutor.validate_workflow(config, MagicMock(), unavailable_mcp=sentinel)
    assert avail.call_args.kwargs["unavailable_mcp"] is sentinel
