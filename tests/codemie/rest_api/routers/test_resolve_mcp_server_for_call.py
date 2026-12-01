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

"""Tests for resolve_mcp_server_for_call across assistant and skill owners."""

from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.assistant import MCPServerDetails
from codemie.rest_api.routers.utils import resolve_mcp_server_for_call

MASK = "********"
ASSISTANT_FIND = "codemie.rest_api.routers.utils.Assistant.find_by_id"
SKILL_FIND = "codemie.rest_api.routers.utils.Skill.find_by_id"
ABILITY = "codemie.rest_api.routers.utils.Ability"


def _server(token: str, url: str = "https://mcp.example.com/sse") -> MCPServerDetails:
    return MCPServerDetails.model_validate({"name": "Remote", "config": {"url": url, "auth_token": token}})


def _owner(servers: list[MCPServerDetails]) -> MagicMock:
    owner = MagicMock()
    owner.mcp_servers = servers
    return owner


def test_skill_id_restores_masked_secret_on_a_copy():
    stored = _server("stored-token")
    with patch(SKILL_FIND, return_value=_owner([stored])), patch(ABILITY) as ability:
        ability.return_value.can.return_value = True

        resolved = resolve_mcp_server_for_call(_server(MASK), None, MagicMock(), skill_id="skill-1")

    assert resolved.config.auth_token == "stored-token"
    assert resolved is not stored


def test_both_ids_is_400_before_any_lookup():
    with patch(SKILL_FIND) as skill_find, patch(ASSISTANT_FIND) as assistant_find:
        with pytest.raises(ExtendedHTTPException) as exc_info:
            resolve_mcp_server_for_call(_server(MASK), "assistant-1", MagicMock(), skill_id="skill-1")

    assert exc_info.value.code == 400
    skill_find.assert_not_called()
    assistant_find.assert_not_called()


def test_no_id_keeps_clear_server_unchanged():
    server = _server("typed-token")

    assert resolve_mcp_server_for_call(server, None, MagicMock()) is server


def test_no_id_masked_value_is_400():
    with pytest.raises(ExtendedHTTPException) as exc_info:
        resolve_mcp_server_for_call(_server(MASK), None, MagicMock())

    assert exc_info.value.code == 400
