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

"""EPMCDME-16490: snapshots keep their MCP JSON, so a config deleted since the snapshot was taken is harmless.

Get, history, compare and `has_configuration_changes` read the snapshot JSON and never look the catalogue
entry up: none of them fails and none of them creates a version.
"""

from unittest.mock import MagicMock, patch

import pytest

from codemie.rest_api.models.assistant import AssistantConfiguration, AssistantRequest, MCPServerDetails
from codemie.service.assistant.assistant_version_compare_service import AssistantVersionCompareService
from codemie.service.assistant.assistant_version_service import AssistantVersionService

DELETED_CONFIG_ID = "cfg-deleted-since-snapshot"


def _entry() -> dict:
    return {"name": "gone", "mcp_config_id": DELETED_CONFIG_ID, "enabled": True, "use_custom_config": False}


def _snapshot(version: int) -> AssistantConfiguration:
    return AssistantConfiguration(
        assistant_id="a-1",
        version_number=version,
        description="d",
        system_prompt="p",
        llm_model_type="gpt-4",
        mcp_servers=[_entry()],
    )


@pytest.fixture(autouse=True)
def catalogue_must_not_be_read():
    with patch("codemie.rest_api.models.mcp_config.MCPConfig.get_by_ids", side_effect=AssertionError("catalogue read")):
        with patch(
            "codemie.rest_api.models.mcp_config.MCPConfig.get_by_id", side_effect=AssertionError("catalogue read")
        ):
            yield


def test_get_and_history_return_snapshot_with_deleted_config():
    snap = _snapshot(1)
    with patch.object(AssistantConfiguration, "get_by_assistant_and_version", return_value=snap):
        assert AssistantVersionService.get_version("a-1", 1).mcp_servers[0].mcp_config_id == DELETED_CONFIG_ID
    with patch.object(AssistantConfiguration, "get_current_version", return_value=snap):
        assert AssistantVersionService.get_current_version("a-1") is snap
    assistant = MagicMock(id="a-1", version_count=1)
    assistant.name = "A"
    with patch.object(AssistantConfiguration, "get_version_history", return_value=[snap]):
        history = AssistantVersionService.get_version_history(assistant)
    assert history.versions == [snap]


def test_compare_versions_with_deleted_config():
    response = AssistantVersionCompareService.compare_versions("a-1", _snapshot(1), _snapshot(2))
    assert response.version1.version_number == 1 and response.version2.version_number == 2


def test_has_configuration_changes_false_for_unchanged_deleted_config_and_creates_no_version():
    request = AssistantRequest(
        name="A",
        description="d",
        system_prompt="p",
        llm_model_type="gpt-4",
        project="p",
        mcp_servers=[MCPServerDetails(**_entry())],
    )
    request_set = request.model_fields_set
    assert "mcp_servers" in request_set
    with (
        patch.object(AssistantConfiguration, "get_current_version", return_value=_snapshot(1)),
        patch.object(AssistantConfiguration, "save") as save,
        patch.object(AssistantVersionService, "create_new_version") as create,
    ):
        changed = AssistantVersionCompareService.has_configuration_changes("a-1", request)
    assert changed is False
    save.assert_not_called()
    create.assert_not_called()
