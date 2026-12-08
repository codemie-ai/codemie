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

"""Assistant save routes opt in to the MCP location hint on an unavailable catalogue link (EPMCDME-17255)."""

from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import ValidationException
from codemie.rest_api.models.assistant import AssistantRequest, MCPServerDetails, SubAssistantPublishSettings
from codemie.rest_api.routers.assistant import _sub_assistants as subs
from codemie.rest_api.routers.assistant import management as router
from codemie.service.mcp.access_control import ASSISTANT_MCP_LOCATION_HINT, MCPAccessControlService

_REFUSAL = ValidationException("refused")


def _request() -> AssistantRequest:
    return AssistantRequest(
        name="Helper",
        description="d",
        system_prompt="p",
        project="demo",
        llm_model_type="gpt-4",
        mcp_servers=[MCPServerDetails(name="gone", enabled=True, mcp_config_id="cfg-missing")],
    )


def _open_mode():
    mode = MagicMock()
    mode.is_component_enabled.return_value = False
    return mode


def test_create_assistant_refusal_carries_location_hint():
    with (
        patch.object(router, "project_access_check"),
        patch(
            "codemie.service.llm.model_availability_service.ModelAvailabilityService.validate_model_for_asset_creation"
        ),
        patch.object(router, "_validate_integrations_or_response", return_value=None),
        patch.object(router.MCPAccessControlService, "sanitize_for_save", side_effect=_REFUSAL) as sanitize,
    ):
        with pytest.raises(ValidationException):
            router.create_assistant(_request(), MagicMock())
    assert sanitize.call_args.kwargs["include_location_hint"] is True


def test_update_assistant_refusal_carries_location_hint():
    # A plain, unlisted stored row: the kind and listing checks of the save pass and the MCP refusal is reached.
    stored = MagicMock(is_global=False, marketplace_status=None)
    with (
        patch.object(router, "project_access_check"),
        patch.object(router, "get_assistant_by_id_or_raise", return_value=stored),
        patch.object(router, "check_kind_settings_on_save"),
        patch.object(router, "check_user_can_access_assistant"),
        patch.object(router.AssistantShareService, "ensure_no_personal_integration_if_shared"),
        patch.object(router, "_validate_remote_entities_and_raise"),
        patch.object(router, "_update_validation_response", return_value=None),
        patch.object(router.MCPAccessControlService, "sanitize_for_save", side_effect=_REFUSAL) as sanitize,
    ):
        with pytest.raises(ValidationException):
            router.update_assistant("a-1", _request(), MagicMock(), MagicMock())
    assert sanitize.call_args.kwargs["include_location_hint"] is True


def test_sub_assistant_publish_refusal_ends_with_location_hint():
    settings = SubAssistantPublishSettings(
        assistant_id="sub-1",
        is_global=False,
        mcp_servers=[MCPServerDetails(name="gone", enabled=True, mcp_config_id="cfg-missing")],
    )
    parent = MagicMock(assistant_ids=["sub-1"])
    with (
        patch.object(subs, "_validate_sub_assistant", return_value=("sub-1", MagicMock())),
        patch("codemie.service.mcp.access_control.customer_config", _open_mode()),
        patch("codemie.service.mcp.access_control.MCPConfig.get_by_ids", return_value=[]),
    ):
        with pytest.raises(ValidationException) as exc:
            subs._publish_sub_assistants(parent, [settings], MagicMock(), False, False, None)
    assert str(exc.value).endswith(ASSISTANT_MCP_LOCATION_HINT)
    assert subs.MCPAccessControlService is MCPAccessControlService
