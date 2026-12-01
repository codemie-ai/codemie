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

"""`MCPConfigResponse` count fields; `usage_count` is removed (EPMCDME-16640)."""

from codemie.rest_api.models.mcp_config import MCPConfig, MCPConfigResponse


def _response_kwargs() -> dict:
    return {
        "id": "cfg-1",
        "name": "cfg",
        "description": None,
        "server_home_url": None,
        "source_url": None,
        "logo_url": None,
        "categories": [],
        "config": None,
        "required_env_vars": [],
        "user_id": "user-1",
        "is_public": False,
        "is_system": False,
        "created_by": None,
        "is_active": True,
        "date": None,
        "update_date": None,
    }


def test_response_linked_counts_default_to_null():
    dumped = MCPConfigResponse(**_response_kwargs()).model_dump()

    assert dumped["linked_assistants_count"] is None
    assert dumped["linked_skills_count"] is None
    assert dumped["linked_workflows_count"] is None


def test_response_linked_counts_can_be_set():
    response = MCPConfigResponse(**_response_kwargs(), linked_assistants_count=3, linked_skills_count=2)

    assert response.linked_assistants_count == 3
    assert response.linked_skills_count == 2


def test_response_workflow_count_can_be_set():
    assert MCPConfigResponse(**_response_kwargs(), linked_workflows_count=4).linked_workflows_count == 4


def test_usage_count_is_gone_from_the_response():
    assert "usage_count" not in MCPConfigResponse.model_fields
    assert "usage_count" not in MCPConfigResponse(**_response_kwargs()).model_dump()
    assert "usage_count" not in MCPConfigResponse.model_json_schema()["properties"]


def test_count_fields_are_nullable_in_the_schema():
    props = MCPConfigResponse.model_json_schema()["properties"]

    for field in ("linked_assistants_count", "linked_skills_count", "linked_workflows_count"):
        assert {"type": "null"} in props[field]["anyOf"]


def test_mcp_configs_table_no_longer_maps_usage_count():
    assert "usage_count" not in MCPConfig.__table__.columns
    assert "usage_count" not in MCPConfig.model_fields
