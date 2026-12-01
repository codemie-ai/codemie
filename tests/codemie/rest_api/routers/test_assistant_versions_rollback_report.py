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

"""The assistant rollback endpoint passes the disabled MCP report through to its response."""

from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.assistant import AssistantConfiguration, MCPServerDetails
from codemie.rest_api.models.mcp_restore import DisabledMcpResponse, DisabledMcpServer
from codemie.rest_api.routers.assistant import versions
from codemie.rest_api.security.user import User
from codemie.service.mcp.access_control import CatalogLookupError

_VERSIONS = "codemie.rest_api.routers.assistant.versions"
_SERVICE = "codemie.service.assistant.assistant_version_service"
_MASK = "********"
_TOKEN = "stored-token-value"
_HEADER = "Bearer stored-header-value"
_ENV = "stored-env-value"


def test_rollback_returns_disabled_mcp_report() -> None:
    report = [DisabledMcpServer(name="srv", mcp_config_id="cfg-1", reason="inactive")]
    new_config = MagicMock()
    new_config.version_number = 5
    user = User(id="user-1", username="u", name="U")

    with (
        patch(f"{_VERSIONS}.get_assistant_by_id_or_raise", return_value=MagicMock()),
        patch(f"{_VERSIONS}.check_user_can_access_assistant"),
        patch(f"{_VERSIONS}._validate_remote_entities_and_raise"),
        patch(f"{_VERSIONS}._track_assistant_management_metric"),
        patch(
            "codemie.service.assistant.assistant_version_service.AssistantVersionService.rollback_to_version",
            return_value=(new_config, report),
        ),
    ):
        result = versions.rollback_assistant_version(assistant_id="a-1", version_number=2, user=user)

    assert isinstance(result, DisabledMcpResponse)
    assert result.disabled_mcp_servers == report
    assert "version 5" in result.message
    assert "srv" in result.message


def test_rollback_without_disabled_servers_keeps_plain_message() -> None:
    new_config = MagicMock()
    new_config.version_number = 5
    user = User(id="user-1", username="u", name="U")

    with (
        patch(f"{_VERSIONS}.get_assistant_by_id_or_raise", return_value=MagicMock()),
        patch(f"{_VERSIONS}.check_user_can_access_assistant"),
        patch(f"{_VERSIONS}._validate_remote_entities_and_raise"),
        patch(f"{_VERSIONS}._track_assistant_management_metric"),
        patch(
            "codemie.service.assistant.assistant_version_service.AssistantVersionService.rollback_to_version",
            return_value=(new_config, []),
        ),
    ):
        result = versions.rollback_assistant_version(assistant_id="a-1", version_number=2, user=user)

    assert result.message == "Rolled back to version 2. Created new version 5."


def test_rollback_catalogue_read_failure_maps_to_503() -> None:
    user = User(id="user-1", username="u", name="U")

    with (
        patch(f"{_VERSIONS}.get_assistant_by_id_or_raise", return_value=MagicMock()),
        patch(f"{_VERSIONS}.check_user_can_access_assistant"),
        patch(f"{_VERSIONS}._validate_remote_entities_and_raise"),
        patch(f"{_VERSIONS}._track_assistant_management_metric"),
        patch(
            "codemie.service.assistant.assistant_version_service.AssistantVersionService.rollback_to_version",
            side_effect=CatalogLookupError("db down"),
        ),
    ):
        with pytest.raises(ExtendedHTTPException) as exc_info:
            versions.rollback_assistant_version(assistant_id="a-1", version_number=2, user=user)

    assert exc_info.value.code == 503


def _stored_version() -> AssistantConfiguration:
    server = MCPServerDetails.model_validate(
        {
            "name": "srv",
            "config": {
                "url": "https://mcp.example.com/sse",
                "headers": {"Authorization": _HEADER},
                "env": {"API_KEY": _ENV},
                "auth_token": _TOKEN,
            },
        }
    )
    return AssistantConfiguration(
        assistant_id="a-1",
        version_number=2,
        description="d",
        system_prompt="p",
        llm_model_type="gpt-4",
        mcp_servers=[server],
    )


def _real_values(servers: list[MCPServerDetails]) -> tuple[str, str, str]:
    config = servers[0].config
    return config.auth_token, config.headers["Authorization"], config.env["API_KEY"]


def test_rollback_after_masked_reads_stores_the_real_secret_values() -> None:
    stored = _stored_version()
    assistant = MagicMock()
    assistant.id = "a-1"
    assistant.version_count = 3
    user = User(id="user-1", username="u", name="U")

    with (
        patch(f"{_VERSIONS}.get_assistant_by_id_or_raise", return_value=assistant),
        patch(f"{_VERSIONS}.check_user_can_access_assistant"),
        patch(f"{_VERSIONS}._validate_remote_entities_and_raise"),
        patch(f"{_VERSIONS}._track_assistant_management_metric"),
        patch(f"{_SERVICE}.AssistantVersionService.get_version", return_value=stored),
        patch(f"{_SERVICE}.MCPAccessControlService.validate_on_restore"),
        patch(f"{_SERVICE}.AssistantShareService.ensure_no_personal_integration_if_shared"),
        patch(f"{_SERVICE}.AssistantConfiguration") as new_config_class,
        patch(f"{_SERVICE}.AssistantVersionService.update_assistant_config_fields") as update_fields,
    ):
        masked_read = versions.get_assistant_version(assistant_id="a-1", version_number=2, user=user)
        assert _real_values(masked_read.mcp_servers) == (_MASK, _MASK, _MASK)

        result = versions.rollback_assistant_version(assistant_id="a-1", version_number=2, user=user)

    assert isinstance(result, DisabledMcpResponse)
    assert _real_values(stored.mcp_servers) == (_TOKEN, _HEADER, _ENV)
    saved_servers = new_config_class.call_args.kwargs["mcp_servers"]
    assert _real_values(saved_servers) == (_TOKEN, _HEADER, _ENV)
    master_update = update_fields.call_args.args[1]
    assert _real_values(master_update.mcp_servers) == (_TOKEN, _HEADER, _ENV)
    new_config_class.return_value.save.assert_called_once()
