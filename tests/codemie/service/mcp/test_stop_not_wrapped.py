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

"""A run stop raised during MCP tool load or tool execution must reach the caller as it is."""

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import MCPAuthenticationRequiredException, UserTokenRequiredException
from codemie.rest_api.models.assistant import MCPServerDetails
from codemie.service.mcp.client import MCPConnectClient
from codemie.service.mcp.models import MCPServerConfig
from codemie.service.mcp.toolkit import MCPTool, MCPToolExecutionError
from codemie.service.mcp.toolkit_service import MCPToolkitService

STOPS = [
    MCPAuthenticationRequiredException({"error": "authentication_required", "servers": []}),
    UserTokenRequiredException({"error": "authentication_required", "cause": "user_token_required"}),
]


@pytest.mark.parametrize("stop", STOPS, ids=lambda s: type(s).__name__)
def test_stop_during_tool_load_is_not_wrapped(stop):
    server = MCPServerDetails(name="probe", description="probe", config=MCPServerConfig(command="npx", args=[]))
    service = MagicMock()

    with patch.object(MCPToolkitService, "_prepare_server_config", side_effect=stop):
        with pytest.raises(type(stop)) as exc_info:
            MCPToolkitService._process_single_mcp_server(server, service)

    assert exc_info.value is stop


@pytest.mark.parametrize("stop", STOPS, ids=lambda s: type(s).__name__)
def test_stop_during_tool_execution_is_not_wrapped(stop):
    client = MagicMock(spec=MCPConnectClient)

    async def invoke_tool(**_kwargs):
        raise stop

    client.invoke_tool = invoke_tool
    tool = MCPTool(
        name="probe",
        description="probe",
        mcp_client=client,
        mcp_server_config=MCPServerConfig(command="npx", args=[]),
        args_schema=None,
    )

    with pytest.raises(type(stop)) as exc_info:
        asyncio.run(tool._aexecute_with_context(None))

    assert exc_info.value is stop
    assert not isinstance(exc_info.value, MCPToolExecutionError)
