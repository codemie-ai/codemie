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

"""Version history, single version and compare responses never carry inline MCP secrets."""

import json
from unittest.mock import MagicMock, patch

from fastapi.encoders import jsonable_encoder

from codemie.rest_api.models.assistant import AssistantConfiguration, AssistantVersionHistoryResponse, MCPServerDetails
from codemie.rest_api.routers.assistant import versions
from codemie.rest_api.security.user import User

MASK = "********"
_VERSIONS = "codemie.rest_api.routers.assistant.versions"
_VERSION_SERVICE = "codemie.service.assistant.assistant_version_service.AssistantVersionService"
OLD_HEADER = "Bearer old-header-value"
NEW_HEADER = "Bearer new-header-value"
OLD_ENV = "old-env-value"
NEW_ENV = "new-env-value"
REAL_VALUES = (OLD_HEADER, NEW_HEADER, OLD_ENV, NEW_ENV)


def _config(version_number: int, header: str, env: str) -> AssistantConfiguration:
    server = MCPServerDetails.model_validate(
        {
            "name": "srv",
            "config": {
                "url": "https://mcp.example.com/sse",
                "headers": {"Authorization": header},
                "env": {"API_KEY": env},
            },
        }
    )
    return AssistantConfiguration(
        id=f"cfg-{version_number}",
        assistant_id="a-1",
        version_number=version_number,
        description="desc",
        system_prompt="prompt",
        mcp_servers=[server],
    )


def _assert_no_real_values(payload) -> None:
    serialized = json.dumps(jsonable_encoder(payload))
    for value in REAL_VALUES:
        assert value not in serialized


def _user() -> User:
    return User(id="user-1", username="u", name="U")


def test_history_masks_inline_secrets_in_every_version() -> None:
    history = AssistantVersionHistoryResponse(
        versions=[_config(2, NEW_HEADER, NEW_ENV), _config(1, OLD_HEADER, OLD_ENV)],
        total_versions=2,
        assistant_name="Assistant",
        assistant_id="a-1",
    )

    with (
        patch(f"{_VERSIONS}.get_assistant_by_id_or_raise", return_value=MagicMock()),
        patch(f"{_VERSIONS}.check_user_can_access_assistant"),
        patch(f"{_VERSION_SERVICE}.get_version_history", return_value=history),
    ):
        result = versions.get_assistant_versions(assistant_id="a-1", user=_user())

    _assert_no_real_values(result)
    for entry in result.versions:
        assert entry.mcp_servers[0].config.headers["Authorization"] == MASK
        assert entry.mcp_servers[0].config.env["API_KEY"] == MASK
        assert entry.mcp_servers[0].config.url == "https://mcp.example.com/sse"
    assert result.total_versions == 2
    assert result.assistant_id == "a-1"


def test_history_does_not_mutate_the_stored_configurations() -> None:
    stored = _config(1, OLD_HEADER, OLD_ENV)
    history = AssistantVersionHistoryResponse(
        versions=[stored], total_versions=1, assistant_name="Assistant", assistant_id="a-1"
    )

    with (
        patch(f"{_VERSIONS}.get_assistant_by_id_or_raise", return_value=MagicMock()),
        patch(f"{_VERSIONS}.check_user_can_access_assistant"),
        patch(f"{_VERSION_SERVICE}.get_version_history", return_value=history),
    ):
        versions.get_assistant_versions(assistant_id="a-1", user=_user())

    assert stored.mcp_servers[0].config.headers["Authorization"] == OLD_HEADER
    assert stored.mcp_servers[0].config.env["API_KEY"] == OLD_ENV


def test_single_version_masks_inline_secrets() -> None:
    with (
        patch(f"{_VERSIONS}.get_assistant_by_id_or_raise", return_value=MagicMock()),
        patch(f"{_VERSIONS}.check_user_can_access_assistant"),
        patch(f"{_VERSION_SERVICE}.get_version", return_value=_config(1, OLD_HEADER, OLD_ENV)),
    ):
        result = versions.get_assistant_version(assistant_id="a-1", version_number=1, user=_user())

    _assert_no_real_values(result)
    assert result.mcp_servers[0].config.headers["Authorization"] == MASK
    assert result.mcp_servers[0].config.env["API_KEY"] == MASK
    assert result.version_number == 1


def test_compare_masks_both_versions_and_the_differences() -> None:
    configs = {1: _config(1, OLD_HEADER, OLD_ENV), 2: _config(2, NEW_HEADER, NEW_ENV)}

    with (
        patch(f"{_VERSIONS}.get_assistant_by_id_or_raise", return_value=MagicMock()),
        patch(f"{_VERSIONS}.check_user_can_access_assistant"),
        patch(f"{_VERSION_SERVICE}.get_version", side_effect=lambda _assistant_id, number: configs[number]),
    ):
        result = versions.compare_assistant_versions(assistant_id="a-1", version1=1, version2=2, user=_user())

    _assert_no_real_values(result)
    assert result.version1.mcp_servers[0].config.headers["Authorization"] == MASK
    assert result.version2.mcp_servers[0].config.env["API_KEY"] == MASK
    assert "mcp_servers" not in json.dumps(result.differences)
