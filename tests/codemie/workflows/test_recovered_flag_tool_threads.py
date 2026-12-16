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

"""The recovered-run flag must be visible where a tool asks for the user's token.

Each test runs the real code path of one kind (provider tool, broker exchange, MCP forward) from a running event
loop, the way an agent calls a tool. The probe reads is_recovered_run() at the place that needs the token.
"""

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import MCPAuthenticationRequiredException, UserTokenRequiredException
from codemie.rest_api.models.provider import ProviderConfiguration, ProviderToolArgument, ProviderToolkit
from codemie.rest_api.security.user import User
from codemie.rest_api.security.user_context import is_recovered_run, reset_recovered_run, set_recovered_run
from codemie.service.mcp.models import MCPServerConfig
from codemie.service.mcp.toolkit_service import MCPToolkitService
from codemie.service.provider.provider_tool_factory import ProviderToolFactory
from codemie.service.security.principal_token_resolver import PrincipalType
from codemie.service.security.token_providers.broker_token_exchange_provider import BrokerTokenExchangeProvider


@pytest.fixture
def recovered_root_run():
    token = set_recovered_run(True)
    assert is_recovered_run() is True
    yield
    reset_recovered_run(token)
    assert is_recovered_run() is False


def test_flag_visible_in_provider_tool_thread(recovered_root_run):
    seen: list[bool] = []
    provider = MagicMock(
        configuration=MagicMock(spec=ProviderConfiguration, auth_type=ProviderConfiguration.AuthType.BEARER.value),
        service_location_url="http://provider.test",
    )
    tool_config = MagicMock(spec=ProviderToolkit.Tool)
    tool_config.name = "probe"
    tool_config.description = "probe"
    tool_config.args_schema = {"p": ProviderToolArgument(arg_type="String", required=False, description="")}
    toolkit = MagicMock(spec=ProviderToolkit)
    toolkit.name = "kit"
    toolkit.toolkit_id = "kit-id"
    tool_class = ProviderToolFactory(provider, toolkit, tool_config).build()
    tool = tool_class(user=User(id="u", auth_token="t"), project_id="demo", request_uuid="req-1")

    def probe(self):
        seen.append(is_recovered_run())
        raise RuntimeError("stop after the probe")

    async def call_tool():
        # The agent runs a sync tool through the executor of the running loop.
        await tool.ainvoke({"p": "x"})

    with patch("codemie.service.provider.provider_api_client.ProviderAPIClient._get_auth_credentials", probe):
        asyncio.run(call_tool())  # the tool turns the probe error into an error message

    assert seen == [True]


def test_flag_visible_in_broker_exchange_thread(recovered_root_run):
    seen: list[bool] = []

    def probe(user=None):
        seen.append(is_recovered_run())
        return "token", PrincipalType.USER

    async def call_provider():
        # get_token() sees a running loop and moves the work to its own worker thread.
        return BrokerTokenExchangeProvider().get_token()

    with patch(
        "codemie.service.security.token_providers.broker_token_exchange_provider.resolve_current_bearer_token", probe
    ):
        assert asyncio.run(call_provider()) == "token"

    assert seen == [True]


def test_flag_visible_in_mcp_forward_thread(recovered_root_run):
    seen: list[bool] = []

    async def probe(self, *args, **kwargs):
        seen.append(is_recovered_run())
        return MagicMock()

    async def call_service():
        # get_toolkit() sees a running loop and moves the work to its own worker thread.
        return MCPToolkitService(MagicMock()).get_toolkit(MCPServerConfig(command="npx", args=[]))

    with patch.object(MCPToolkitService, "get_toolkit_async", probe):
        asyncio.run(call_service())

    assert seen == [True]


def test_flag_visible_in_mcp_tool_execution_thread(recovered_root_run):
    from codemie.service.mcp.client import MCPConnectClient
    from codemie.service.mcp.toolkit import MCPTool

    seen: list[bool] = []

    async def invoke_tool(**_kwargs):
        seen.append(is_recovered_run())
        return MagicMock(isError=False, content=[])

    client = MagicMock(spec=MCPConnectClient)
    client.invoke_tool = invoke_tool
    tool = MCPTool(
        name="probe",
        description="probe",
        mcp_client=client,
        mcp_server_config=MCPServerConfig(command="npx", args=[]),
        args_schema=None,
    )

    async def call_tool():
        return tool.execute_with_context(None)

    asyncio.run(call_tool())

    assert seen == [True]


def _provider_tool():
    provider = MagicMock(
        configuration=MagicMock(spec=ProviderConfiguration, auth_type=ProviderConfiguration.AuthType.BEARER.value),
        service_location_url="http://provider.test",
    )
    tool_config = MagicMock(spec=ProviderToolkit.Tool)
    tool_config.name = "probe"
    tool_config.description = "probe"
    tool_config.args_schema = {"p": ProviderToolArgument(arg_type="String", required=False, description="")}
    toolkit = MagicMock(spec=ProviderToolkit)
    toolkit.name = "kit"
    toolkit.toolkit_id = "kit-id"
    tool_class = ProviderToolFactory(provider, toolkit, tool_config).build()
    return tool_class(user=User(id="u", auth_token="t"), project_id="demo", request_uuid="req-1")


@pytest.mark.parametrize("exception_class", [UserTokenRequiredException, MCPAuthenticationRequiredException])
def test_provider_tool_lets_a_run_stop_leave_the_tool(exception_class):
    tool = _provider_tool()

    def stop(self):
        raise exception_class({"error": "authentication_required"})

    with (
        patch("codemie.service.provider.provider_api_client.ProviderAPIClient._get_auth_credentials", stop),
        pytest.raises(exception_class),
    ):
        tool.run({"p": "x"})


def test_provider_tool_still_turns_other_errors_into_a_tool_error():
    tool = _provider_tool()

    def fail(self):
        raise RuntimeError("boom")

    with patch("codemie.service.provider.provider_api_client.ProviderAPIClient._get_auth_credentials", fail):
        result = tool.run({"p": "x"})

    assert "boom" in str(result)
