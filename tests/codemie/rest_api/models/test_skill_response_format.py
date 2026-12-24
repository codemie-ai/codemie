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

"""Tests to verify skill response model JSON field format."""

import json
from datetime import UTC, datetime


from codemie.core.models import CreatedByUser
from codemie.rest_api.models.skill import (
    SkillDetailResponse,
    SkillListResponse,
    SkillVisibility,
)


class TestSkillResponseFieldNaming:
    """Test that response models use snake_case for all fields."""

    def test_skill_list_response_uses_snake_case(self):
        """Verify SkillListResponse serializes fields in snake_case."""
        # Arrange
        created_by = CreatedByUser(id="user-123", username="testuser", name="Test User")
        skill_response = SkillListResponse(
            id="skill-123",
            name="test-skill",
            description="Test description",
            project="test-project",
            visibility=SkillVisibility.PUBLIC,
            created_by=created_by,
            categories=["engineering"],
            created_date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_date=datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC),
            is_attached=True,
            assistants_count=5,
            user_abilities=["read", "write"],
            unique_likes_count=10,
            unique_dislikes_count=2,
        )

        # Act
        json_str = skill_response.model_dump_json()
        json_data = json.loads(json_str)

        # Assert - check snake_case fields exist
        assert "is_attached" in json_data
        assert "assistants_count" in json_data
        assert "unique_likes_count" in json_data
        assert "unique_dislikes_count" in json_data

        # Assert - verify camelCase fields do NOT exist
        assert "isAttached" not in json_data
        assert "assistantsCount" not in json_data
        assert "uniqueLikesCount" not in json_data
        assert "uniqueDislikesCount" not in json_data

        # Assert - verify values
        assert json_data["is_attached"] is True
        assert json_data["assistants_count"] == 5
        assert json_data["unique_likes_count"] == 10
        assert json_data["unique_dislikes_count"] == 2

    def test_skill_detail_response_uses_snake_case(self):
        """Verify SkillDetailResponse serializes fields in snake_case."""
        # Arrange
        created_by = CreatedByUser(id="user-123", username="testuser", name="Test User")
        skill_response = SkillDetailResponse(
            id="skill-123",
            name="test-skill",
            description="Test description",
            content="# Test Content",
            project="test-project",
            visibility=SkillVisibility.PRIVATE,
            created_by=created_by,
            categories=["quality-assurance", "knowledge-management"],
            created_date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_date=None,
            assistants_count=3,
            user_abilities=["read", "write", "delete"],
            unique_likes_count=15,
            unique_dislikes_count=1,
        )

        # Act
        json_str = skill_response.model_dump_json()
        json_data = json.loads(json_str)

        # Assert - check snake_case fields exist
        assert "assistants_count" in json_data
        assert "unique_likes_count" in json_data
        assert "unique_dislikes_count" in json_data

        # Assert - verify camelCase fields do NOT exist
        assert "assistantsCount" not in json_data
        assert "uniqueLikesCount" not in json_data
        assert "uniqueDislikesCount" not in json_data

        # Assert - verify values
        assert json_data["assistants_count"] == 3
        assert json_data["unique_likes_count"] == 15
        assert json_data["unique_dislikes_count"] == 1

    def test_created_updated_dates_use_camel_case_with_by_alias(self):
        """Verify that created_date and updated_date use camelCase when by_alias=True (for backward compatibility)."""
        # Arrange
        created_by = CreatedByUser(id="user-123", username="testuser", name="Test User")
        skill_response = SkillListResponse(
            id="skill-123",
            name="test-skill",
            description="Test description",
            project="test-project",
            visibility=SkillVisibility.PUBLIC,
            created_by=created_by,
            categories=[],
            created_date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_date=datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC),
        )

        # Act - Serialization with by_alias=True
        json_str = skill_response.model_dump_json(by_alias=True)
        json_data = json.loads(json_str)

        # Assert - these fields use camelCase for backward compatibility
        assert "createdDate" in json_data
        assert "updatedDate" in json_data

    def test_snake_case_fields_remain_snake_case_even_with_by_alias(self):
        """Verify that fields without serialization_alias stay snake_case even with by_alias=True."""
        # Arrange
        created_by = CreatedByUser(id="user-123", username="testuser", name="Test User")
        skill_response = SkillListResponse(
            id="skill-123",
            name="test-skill",
            description="Test description",
            project="test-project",
            visibility=SkillVisibility.PUBLIC,
            created_by=created_by,
            categories=[],
            created_date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
            is_attached=True,
            assistants_count=5,
            unique_likes_count=10,
            unique_dislikes_count=2,
        )

        # Act - Use by_alias=True
        json_str = skill_response.model_dump_json(by_alias=True)
        json_data = json.loads(json_str)

        # Assert - these fields should remain snake_case (no serialization_alias)
        assert "is_attached" in json_data
        assert "assistants_count" in json_data
        assert "unique_likes_count" in json_data
        assert "unique_dislikes_count" in json_data

        # Assert - verify camelCase versions do NOT exist
        assert "isAttached" not in json_data
        assert "assistantsCount" not in json_data
        assert "uniqueLikesCount" not in json_data
        assert "uniqueDislikesCount" not in json_data


def _skill_with_secrets():
    from uuid import uuid4

    from codemie.rest_api.models.assistant import MCPServerDetails
    from codemie.rest_api.models.skill import Skill

    server = MCPServerDetails.model_validate(
        {
            "name": "github",
            "config": {
                "url": "https://mcp.example.com/sse",
                "headers": {"Authorization": "Bearer real-token"},
                "env": {"API_KEY": "real-key"},
                "auth_token": "connect-token",
                "auth_config": {"type": "oauth2", "client_id": "public-id", "client_secret": "top-secret"},
            },
        }
    )
    return Skill(
        id=str(uuid4()),
        name="secret-skill",
        description="Skill holding MCP secrets",
        content="# Content",
        project="project-a",
        visibility=SkillVisibility.PRIVATE,
        categories=[],
        mcp_servers=[server],
        created_by=CreatedByUser(id="user-123", username="testuser", name="Test User"),
        created_date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
    )


class TestSkillDetailResponseMasksMcpSecrets:
    def test_detail_response_masks_every_credential_and_keeps_keys(self):
        from codemie.core.constants import SENSITIVE_VALUE_MASK

        skill = _skill_with_secrets()

        config = skill.to_detail_response().mcp_servers[0].config

        assert config.headers == {"Authorization": SENSITIVE_VALUE_MASK}
        assert config.env == {"API_KEY": SENSITIVE_VALUE_MASK}
        assert config.auth_token == SENSITIVE_VALUE_MASK
        assert config.auth_config == {
            "type": "oauth2",
            "client_id": "public-id",
            "client_secret": SENSITIVE_VALUE_MASK,
        }
        assert config.url == "https://mcp.example.com/sse"

    def test_detail_response_leaves_the_entity_with_real_values(self):
        skill = _skill_with_secrets()

        skill.to_detail_response()

        config = skill.mcp_servers[0].config
        assert config.headers == {"Authorization": "Bearer real-token"}
        assert config.env == {"API_KEY": "real-key"}
        assert config.auth_token == "connect-token"
        assert config.auth_config["client_secret"] == "top-secret"

    def test_detail_response_without_servers_returns_empty_list(self):
        skill = _skill_with_secrets()
        skill.mcp_servers = []

        assert skill.to_detail_response().mcp_servers == []


class TestSkillResponseCategories:
    """Responses carry the stored category ids as they are, including ids no list knows (yet or any more)."""

    @staticmethod
    def _skill(categories):
        from codemie.rest_api.models.skill import Skill

        return Skill(
            id="skill-123",
            name="test-skill",
            description="Test description",
            content="# Test Content",
            project="test-project",
            visibility=SkillVisibility.PRIVATE,
            categories=categories,
            created_date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
        )

    def test_list_response_returns_stored_values_in_order(self):
        skill = self._skill(["engineering", "deleted-by-an-admin", "legacy_value"])

        assert skill.to_list_response().categories == ["engineering", "deleted-by-an-admin", "legacy_value"]

    def test_detail_response_returns_stored_values_in_order(self):
        skill = self._skill(["b", "not-on-any-list"])

        detail = skill.to_detail_response()

        assert detail.categories == ["b", "not-on-any-list"]
