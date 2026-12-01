# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

from codemie.rest_api.models.mcp_restore import DisabledMcpServer, message_with_disabled


def test_message_names_location_when_address_known() -> None:
    disabled = [
        DisabledMcpServer(name="srv", mcp_config_id="c", reason="missing", address="assistants[0].mcp_servers[1]")
    ]

    message = message_with_disabled("Done.", disabled)

    assert message == "Done. Disabled MCP servers that are unavailable: srv (assistants[0].mcp_servers[1])."


def test_message_names_server_only_when_address_is_none() -> None:
    disabled = [DisabledMcpServer(name="srv", mcp_config_id="c", reason="missing", address=None)]

    message = message_with_disabled("Done.", disabled)

    assert message == "Done. Disabled MCP servers that are unavailable: srv."


def test_message_without_disabled_is_unchanged() -> None:
    assert message_with_disabled("Done.", []) == "Done."
