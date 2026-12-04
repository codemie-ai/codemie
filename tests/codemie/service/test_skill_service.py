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

"""
Unit tests for SkillService.

Tests business logic for skill management including:
- Access control validation
- CRUD operations
- Frontmatter parsing
- Import/export operations
- Assistant-skill associations
- Marketplace operations
"""

import base64
import hashlib
from contextlib import ExitStack
from datetime import datetime, UTC
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import status

from codemie.core.ability import Ability, Action
from codemie.core.exceptions import ExtendedHTTPException, ValidationException
from codemie.core.models import CreatedByUser
from codemie.repository.skill_repository import SkillRepository, SkillListResult
from codemie.rest_api.models.skill import (
    MarketplaceFilter,
    Skill,
    SkillCategory,
    SkillCompanionFilePayload,
    SkillCreateRequest,
    SkillSortBy,
    SkillUpdateRequest,
    SkillVisibility,
)
from codemie.rest_api.security.user import User
from codemie.service.file_service.blob_ref_rules import CONTENT_KEY_HEX_LENGTH
from codemie.service.skill_service import SkillService, SkillErrors
from codemie_tools.base.file_object import FileObject


# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture(autouse=True)
def _non_local_env(monkeypatch):
    """Access-control tests need real (non-admin) users; ENV=local makes every User an admin."""
    from codemie.configs import config

    monkeypatch.setattr(config, "ENV", "dev")


@pytest.fixture
def mock_repository():
    """Mock SkillRepository for all tests"""
    return MagicMock(spec=SkillRepository)


@pytest.fixture
def owner_user():
    """User who owns skills"""
    return User(
        id="owner-123",
        username="owner",
        name="Owner User",
        project_names=["project-a", "project-b"],
        admin_project_names=[],
    )


@pytest.fixture
def other_user():
    """Different user without ownership"""
    return User(
        id="other-456",
        username="other",
        name="Other User",
        project_names=["project-b", "project-c"],
        admin_project_names=[],
    )


@pytest.fixture
def admin_user():
    """Admin user with elevated privileges"""
    user = User(
        id="admin-789",
        username="admin",
        name="Admin User",
        project_names=["project-a"],
        admin_project_names=[],
    )
    # Admin check happens via config.ENV == "local" or roles
    return user


@pytest.fixture
def project_manager_user():
    """Project manager user with elevated privileges for their project"""
    return User(
        id="manager-999",
        username="manager",
        name="Project Manager",
        project_names=["project-a", "project-b"],
        admin_project_names=["project-a"],  # Manager of project-a
    )


@pytest.fixture
def sample_skill(owner_user):
    """Sample skill owned by owner_user"""
    return Skill(
        id=str(uuid4()),
        name="test-skill",
        description="Test skill description",
        content="# Test Skill\n\nTest content with sufficient length to pass validation." * 10,
        project="project-a",
        visibility=SkillVisibility.PRIVATE,
        categories=["development"],
        created_by=CreatedByUser(
            id=owner_user.id,
            name=owner_user.name,
            username=owner_user.username,
        ),
        created_date=datetime.now(UTC),
        updated_date=None,
        unique_likes_count=0,
        unique_dislikes_count=0,
    )


def create_assistant_mock(created_by: CreatedByUser, skill_ids: list[str] = None, project: str = "project-a"):
    """
    Create a proper assistant mock that implements the Owned interface.

    This is required because the Ability framework checks if objects inherit from Owned.
    """
    from codemie.core.ability import Owned, Role

    class MockAssistant(Owned):
        def __init__(self, created_by, skill_ids, project):
            self.created_by = created_by
            self.skill_ids = skill_ids or []
            self.project = project
            self.name = "Test Assistant"
            self.updated_date = None
            self._update_called = False

        def is_owned_by(self, user: User) -> bool:
            return self.created_by and self.created_by.id == user.id

        def is_managed_by(self, user: User) -> bool:
            return self.project in user.applications_admin

        def is_shared_with(self, user: User) -> bool:
            return self.project in user.applications

        def update(self, validate=True):
            self._update_called = True

    # Register permissions for MockAssistant (same as Assistant)
    if "MockAssistant" not in Ability.PERMISSIONS:
        Ability.PERMISSIONS["MockAssistant"] = {
            Action.READ: [Role.SHARED_WITH, Role.OWNED_BY, Role.MANAGED_BY, Role.ADMIN],
            Action.WRITE: [Role.OWNED_BY, Role.MANAGED_BY, Role.ADMIN],
            Action.DELETE: [Role.OWNED_BY, Role.MANAGED_BY, Role.ADMIN],
        }

    return MockAssistant(created_by, skill_ids, project)


@pytest.fixture
def public_skill():
    """Public skill accessible to all"""
    return Skill(
        id=str(uuid4()),
        name="public-skill",
        description="Public skill description",
        content="Public content " * 20,
        project="project-a",
        visibility=SkillVisibility.PUBLIC,
        categories=["documentation"],
        created_by=CreatedByUser(id="creator-999", name="Creator", username="creator"),
        created_date=datetime.now(UTC),
        updated_date=None,
        unique_likes_count=5,
        unique_dislikes_count=1,
    )


@pytest.fixture
def project_skill(other_user):
    """Project-level skill"""
    return Skill(
        id=str(uuid4()),
        name="project-skill",
        description="Project skill description",
        content="Project content " * 20,
        project="project-b",
        visibility=SkillVisibility.PROJECT,
        categories=["testing"],
        created_by=CreatedByUser(
            id=other_user.id,
            name=other_user.name,
            username=other_user.username,
        ),
        created_date=datetime.now(UTC),
        updated_date=None,
        unique_likes_count=0,
        unique_dislikes_count=0,
    )


# =============================================================================
# Access Control Tests
# =============================================================================


class TestAccessControl:
    """Test access control logic using Ability framework"""

    def test_owner_has_full_access(self, owner_user, sample_skill):
        # Act & Assert
        ability = Ability(owner_user)
        assert ability.can(Action.READ, sample_skill) is True
        assert ability.can(Action.WRITE, sample_skill) is True
        assert ability.can(Action.DELETE, sample_skill) is True

    def test_admin_has_full_access(self, sample_skill):
        # Act & Assert
        admin_user = User(
            id="admin-123", username="admin", project_names=["project-x"], admin_project_names=[], is_admin=True
        )
        ability = Ability(admin_user)
        assert ability.can(Action.READ, sample_skill) is True
        assert ability.can(Action.WRITE, sample_skill) is True
        assert ability.can(Action.DELETE, sample_skill) is True

    def test_project_manager_has_full_access_in_their_project(self, project_manager_user, sample_skill):
        # sample_skill is in project-a, manager manages project-a
        # Act & Assert
        ability = Ability(project_manager_user)
        assert ability.can(Action.READ, sample_skill) is True
        assert ability.can(Action.WRITE, sample_skill) is True
        assert ability.can(Action.DELETE, sample_skill) is True

    def test_public_visibility_allows_read_access(self, other_user, public_skill):
        # Act & Assert
        ability = Ability(other_user)
        assert ability.can(Action.READ, public_skill) is True

    def test_public_visibility_denies_write_access(self, other_user, public_skill):
        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            ability = Ability(other_user)
            assert ability.can(Action.WRITE, public_skill) is False
            assert ability.can(Action.DELETE, public_skill) is False

    def test_project_visibility_allows_read_with_project_access(self, owner_user, project_skill):
        # project_skill is in project-b, owner_user has access to project-b
        # Act & Assert
        ability = Ability(owner_user)
        assert ability.can(Action.READ, project_skill) is True

    def test_project_visibility_denies_read_without_project_access(self, project_skill):
        # Create user without project-b access
        user_no_access = User(
            id="no-access",
            username="noAccess",
            project_names=["project-z"],
            admin_project_names=[],
        )
        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            ability = Ability(user_no_access)
            assert ability.can(Action.READ, project_skill) is False

    def test_project_visibility_denies_write_for_non_owner_non_manager(self, owner_user, project_skill):
        # owner_user has project access but is not owner or manager of project-b
        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            ability = Ability(owner_user)
            assert ability.can(Action.WRITE, project_skill) is False

    def test_private_visibility_denies_access_for_non_owner(self, other_user, sample_skill):
        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            ability = Ability(other_user)
            assert ability.can(Action.READ, sample_skill) is False
            assert ability.can(Action.WRITE, sample_skill) is False
            assert ability.can(Action.DELETE, sample_skill) is False

    def test_missing_created_by_denies_access(self, other_user):
        # Skill without created_by
        skill_no_owner = Skill(
            id=str(uuid4()),
            name="no-owner-skill",
            description="No owner",
            content="Content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
            created_by=None,
            created_date=datetime.now(UTC),
        )
        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            ability = Ability(other_user)
            assert ability.can(Action.READ, skill_no_owner) is False

    def test_user_not_in_applications_denies_project_access(self):
        # User with no applications
        user_no_apps = User(id="no-apps", username="noApps", project_names=[], admin_project_names=[])
        skill = Skill(
            id=str(uuid4()),
            name="skill",
            description="Skill",
            content="Content " * 20,
            project="project-a",
            visibility=SkillVisibility.PROJECT,
            categories=[],
            created_by=CreatedByUser(id="other", name="Other", username="other"),
            created_date=datetime.now(UTC),
        )
        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            ability = Ability(user_no_apps)
            assert ability.can(Action.READ, skill) is False

    def test_get_user_abilities_for_owner(self, owner_user, sample_skill):
        # Act
        abilities = SkillService.get_user_abilities(owner_user, sample_skill)

        # Assert
        assert "read" in abilities
        assert "write" in abilities
        assert "delete" in abilities
        assert len(abilities) == 3

    def test_get_user_abilities_for_public_non_owner(self, other_user, public_skill):
        # Act - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            abilities = SkillService.get_user_abilities(other_user, public_skill)

            # Assert
            assert "read" in abilities
            assert "write" not in abilities
            assert "delete" not in abilities
            assert len(abilities) == 1

    def test_get_user_abilities_for_no_access(self, other_user, sample_skill):
        # Act - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            abilities = SkillService.get_user_abilities(other_user, sample_skill)

            # Assert
            assert len(abilities) == 0

    def test_get_user_abilities_for_project_manager(self, project_manager_user, sample_skill):
        # Act
        abilities = SkillService.get_user_abilities(project_manager_user, sample_skill)

        # Assert - manager should have full access
        assert "read" in abilities
        assert "write" in abilities
        assert "delete" in abilities
        assert len(abilities) == 3

    def test_raise_if_no_access_raises_exception(self, other_user, sample_skill):
        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService._raise_if_no_access(other_user, sample_skill, Action.READ)

            assert exc_info.value.code == status.HTTP_403_FORBIDDEN
            assert exc_info.value.message == SkillErrors.PERMISSION_DENIED
            assert "test-skill" in exc_info.value.details

    def test_raise_if_no_access_does_not_raise_for_owner(self, owner_user, sample_skill):
        # Act & Assert - should not raise
        SkillService._raise_if_no_access(owner_user, sample_skill, Action.READ)
        SkillService._raise_if_no_access(owner_user, sample_skill, Action.WRITE)
        SkillService._raise_if_no_access(owner_user, sample_skill, Action.DELETE)


# =============================================================================
# Frontmatter Parsing Tests
# =============================================================================


class TestFrontmatterParsing:
    """Test YAML frontmatter parsing"""

    def test_parse_valid_frontmatter(self):
        # Arrange
        content = """---
name: test-skill
description: A test skill
---

# Skill Content
This is the actual skill content."""

        # Act
        result = SkillService._parse_frontmatter(content)

        # Assert
        assert result.name == "test-skill"
        assert result.description == "A test skill"
        assert "# Skill Content" in result.content
        assert "This is the actual skill content." in result.content
        assert "---" not in result.content

    def test_parse_frontmatter_missing_start_delimiter(self):
        # Arrange
        content = """name: test-skill
description: A test skill
---

Content"""

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService._parse_frontmatter(content)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        assert exc_info.value.message == SkillErrors.INVALID_SKILL_FORMAT
        assert exc_info.value.details == SkillErrors.INVALID_FRONTMATTER_START

    def test_parse_frontmatter_missing_end_delimiter(self):
        # Arrange
        content = """---
name: test-skill
description: A test skill

Content without closing delimiter"""

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService._parse_frontmatter(content)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        assert exc_info.value.details == SkillErrors.INVALID_FRONTMATTER_END

    def test_parse_frontmatter_invalid_yaml(self):
        # Arrange
        content = """---
name: test-skill
description: [unclosed list
---

Content"""

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService._parse_frontmatter(content)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        assert "YAML" in exc_info.value.details or "parse" in exc_info.value.details.lower()

    def test_parse_frontmatter_empty(self):
        # Arrange
        content = """---
---

Content"""

        # Act
        result = SkillService._parse_frontmatter(content)

        # Assert
        assert result.name is None
        assert result.description is None
        assert result.content == "Content"

    def test_parse_frontmatter_with_extra_fields(self):
        # Arrange
        content = """---
name: test-skill
description: A test skill
author: John Doe
version: 1.0.0
---

Content"""

        # Act
        result = SkillService._parse_frontmatter(content)

        # Assert - only name and description are extracted
        assert result.name == "test-skill"
        assert result.description == "A test skill"
        assert result.content == "Content"

    def test_parse_frontmatter_without_toolkits_returns_none(self):
        # Arrange - no toolkits field in frontmatter
        content = """---
name: test-skill
description: A test skill
---

Content"""

        # Act
        result = SkillService._parse_frontmatter(content)

        # Assert - toolkits absent from frontmatter, unchanged from today's behavior
        assert result.toolkits is None

    def test_parse_frontmatter_with_toolkits_returns_parsed_list(self):
        # Arrange - toolkits YAML block in frontmatter
        content = """---
name: test-skill
description: A test skill
toolkits:
  - toolkit: git
    label: Git
    tools:
      - name: git_tool
---

Content"""

        # Act
        result = SkillService._parse_frontmatter(content)

        # Assert
        from codemie.rest_api.models.assistant import ToolKitDetails

        assert result.toolkits == [ToolKitDetails(toolkit="git", label="Git", tools=[{"name": "git_tool"}])]

    def test_parse_frontmatter_toolkits_not_a_list_raises_clean_400(self):
        """CR-002 regression: a malformed 'toolkits' value (a string, not a list of
        toolkit mappings) must raise the same clean 400 'Invalid skill format' response
        every other malformed-frontmatter case gets, not an unhandled 500."""
        content = """---
name: test-skill
description: A test skill
toolkits: not-a-list
---

Content"""

        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService._parse_frontmatter(content)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        assert exc_info.value.message == SkillErrors.INVALID_SKILL_FORMAT

    def test_parse_frontmatter_toolkits_entry_missing_required_field_raises_clean_400(self):
        """A toolkits list entry missing the required 'toolkit' field must raise the same
        clean 400, not an unhandled pydantic ValidationError."""
        content = """---
name: test-skill
description: A test skill
toolkits:
  - label: Git
    tools:
      - name: git_tool
---

Content"""

        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService._parse_frontmatter(content)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        assert exc_info.value.message == SkillErrors.INVALID_SKILL_FORMAT

    def test_parse_frontmatter_toolkits_entry_not_a_mapping_raises_clean_400(self):
        """A toolkits list entry that isn't a mapping at all (e.g. a bare string) must
        raise the same clean 400, not an unhandled TypeError."""
        content = """---
name: test-skill
description: A test skill
toolkits:
  - git
---

Content"""

        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService._parse_frontmatter(content)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        assert exc_info.value.message == SkillErrors.INVALID_SKILL_FORMAT


# =============================================================================
# Create Skill Tests
# =============================================================================


class TestCreateSkill:
    """Test skill creation"""

    def test_create_skill_success(self, mock_repository, owner_user, sample_skill):
        # Arrange
        request = SkillCreateRequest(
            name="new-skill",
            description="New skill description",
            content="New skill content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[SkillCategory.DEVELOPMENT],
        )
        mock_repository.get_by_name_author_project.return_value = None
        mock_repository.create.return_value = sample_skill

        # Act
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with patch.object(SkillRepository, "create", mock_repository.create):
                result = SkillService.create_skill(request, owner_user)

        # Assert
        mock_repository.get_by_name_author_project.assert_called_once_with(
            name="new-skill",
            author_id=owner_user.id,
            project="project-a",
        )
        mock_repository.create.assert_called_once()
        create_call_args = mock_repository.create.call_args[0][0]
        assert create_call_args["name"] == "new-skill"
        assert create_call_args["description"] == "New skill description"
        assert create_call_args["project"] == "project-a"
        assert create_call_args["visibility"] == SkillVisibility.PRIVATE
        assert create_call_args["categories"] == ["development"]
        assert create_call_args["created_by"].id == owner_user.id
        assert result is not None

    def test_create_skill_duplicate_name(self, mock_repository, owner_user, sample_skill):
        # Arrange
        request = SkillCreateRequest(
            name="test-skill",
            description="Duplicate name",
            content="Content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
        )
        mock_repository.get_by_name_author_project.return_value = sample_skill

        # Act & Assert
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.create_skill(request, owner_user)

        assert exc_info.value.code == status.HTTP_409_CONFLICT
        assert "already exists" in exc_info.value.message.lower()

    def test_create_skill_created_by_populated(self, mock_repository, owner_user, sample_skill):
        # Arrange
        request = SkillCreateRequest(
            name="new-skill",
            description="New skill description",
            content="Content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
        )
        mock_repository.get_by_name_author_project.return_value = None
        mock_repository.create.return_value = sample_skill

        # Act
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with patch.object(SkillRepository, "create", mock_repository.create):
                with patch.object(SkillRepository, "count_assistants_using_skill", return_value=0):
                    SkillService.create_skill(request, owner_user)

        # Assert
        create_call_args = mock_repository.create.call_args[0][0]
        assert create_call_args["created_by"].id == owner_user.id
        assert create_call_args["created_by"].name == owner_user.name
        assert create_call_args["created_by"].username == owner_user.username

    def test_create_skill_categories_converted_to_values(self, mock_repository, owner_user, sample_skill):
        # Arrange
        request = SkillCreateRequest(
            name="new-skill",
            description="New skill description",
            content="Content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[SkillCategory.DEVELOPMENT, SkillCategory.TESTING],
        )
        mock_repository.get_by_name_author_project.return_value = None
        mock_repository.create.return_value = sample_skill

        # Act
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with patch.object(SkillRepository, "create", mock_repository.create):
                with patch.object(SkillRepository, "count_assistants_using_skill", return_value=0):
                    SkillService.create_skill(request, owner_user)

        # Assert
        create_call_args = mock_repository.create.call_args[0][0]
        assert create_call_args["categories"] == ["development", "testing"]

    def test_create_skill_non_member_forbidden(self, mock_repository, other_user):
        # Arrange
        request = SkillCreateRequest(
            name="new-skill",
            description="New skill description",
            content="Content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
        )

        # Act & Assert
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with patch.object(SkillRepository, "create", mock_repository.create):
                with pytest.raises(ExtendedHTTPException) as exc_info:
                    SkillService.create_skill(request, other_user)

        assert exc_info.value.code == status.HTTP_403_FORBIDDEN
        assert exc_info.value.message == SkillErrors.PERMISSION_DENIED
        mock_repository.get_by_name_author_project.assert_not_called()
        mock_repository.create.assert_not_called()

    def test_create_skill_project_admin_of_target_allowed(self, mock_repository, sample_skill):
        # Arrange
        project_admin = User(
            id="padmin-1",
            username="padmin",
            name="Project Admin",
            project_names=[],
            admin_project_names=["project-a"],
        )
        request = SkillCreateRequest(
            name="new-skill",
            description="New skill description",
            content="Content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
        )
        mock_repository.get_by_name_author_project.return_value = None
        mock_repository.create.return_value = sample_skill

        # Act
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with patch.object(SkillRepository, "create", mock_repository.create):
                result = SkillService.create_skill(request, project_admin)

        # Assert
        mock_repository.create.assert_called_once()
        assert result is not None

    def test_create_skill_global_admin_allowed(self, mock_repository, sample_skill):
        # Arrange
        request = SkillCreateRequest(
            name="new-skill",
            description="New skill description",
            content="Content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
        )
        mock_repository.get_by_name_author_project.return_value = None
        mock_repository.create.return_value = sample_skill

        # Act
        admin = User(
            id="admin-123", username="admin", project_names=["project-x"], admin_project_names=[], is_admin=True
        )
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with patch.object(SkillRepository, "create", mock_repository.create):
                result = SkillService.create_skill(request, admin)

        # Assert
        mock_repository.create.assert_called_once()
        assert result is not None

    def test_create_skill_rejects_when_toolkit_policy_violated(self, mock_repository, owner_user):
        # Arrange
        request = SkillCreateRequest(
            name="new-skill",
            description="New skill description",
            content="New skill content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
        )
        mock_repository.get_by_name_author_project.return_value = None

        # Act & Assert
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with patch.object(SkillRepository, "create", mock_repository.create):
                with patch(
                    "codemie.service.skill_service.enforce_toolkit_policy",
                    side_effect=ValidationException("Toolkit 'evil' is not approved by platform policy."),
                ) as mock_enforce:
                    with pytest.raises(ValidationException):
                        SkillService.create_skill(request, owner_user)

        mock_enforce.assert_called_once_with(request.toolkits or [], owner_user)
        mock_repository.create.assert_not_called()

    def test_create_skill_persists_unchanged_when_toolkit_policy_flag_off(
        self, mock_repository, owner_user, sample_skill
    ):
        # Arrange
        request = SkillCreateRequest(
            name="new-skill",
            description="New skill description",
            content="New skill content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
        )
        mock_repository.get_by_name_author_project.return_value = None
        mock_repository.create.return_value = sample_skill

        # Act - resolve_toolkit_policy returns None (flag off / no stored policy)
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with patch.object(SkillRepository, "create", mock_repository.create):
                with patch(
                    "codemie.service.toolkit_governance_service.resolve_toolkit_policy",
                    return_value=None,
                ):
                    result = SkillService.create_skill(request, owner_user)

        # Assert - behavior unchanged, skill created normally
        mock_repository.create.assert_called_once()
        assert result is not None


# =============================================================================
# Update Skill Tests
# =============================================================================


class TestUpdateSkill:
    """Test skill updates"""

    def test_update_skill_success(self, mock_repository, owner_user, sample_skill):
        # Arrange
        updated_skill = Skill(**sample_skill.model_dump())
        updated_skill.description = "Updated description"
        request = SkillUpdateRequest(description="Updated description")
        mock_repository.get_by_id.return_value = sample_skill
        mock_repository.update.return_value = updated_skill
        mock_repository.count_assistants_using_skill.return_value = 2

        # Act
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(SkillRepository, "update", mock_repository.update):
                with patch.object(
                    SkillRepository, "count_assistants_using_skill", mock_repository.count_assistants_using_skill
                ):
                    result = SkillService.update_skill(sample_skill.id, request, owner_user)

        # Assert
        mock_repository.update.assert_called_once_with(sample_skill.id, {"description": "Updated description"})
        assert result.description == "Updated description"

    def test_update_skill_not_found(self, owner_user):
        # Arrange
        request = SkillUpdateRequest(description="Updated description")

        # Act & Assert
        with patch.object(SkillRepository, "get_by_id", return_value=None):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.update_skill("nonexistent-id", request, owner_user)

        assert exc_info.value.code == status.HTTP_404_NOT_FOUND
        assert exc_info.value.message == SkillErrors.MSG_SKILL_NOT_FOUND

    def test_update_skill_permission_denied(self, other_user, sample_skill):
        # Arrange
        request = SkillUpdateRequest(description="Updated description")

        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            with patch.object(SkillRepository, "get_by_id", return_value=sample_skill):
                with pytest.raises(ExtendedHTTPException) as exc_info:
                    SkillService.update_skill(sample_skill.id, request, other_user)

            assert exc_info.value.code == status.HTTP_403_FORBIDDEN

    def test_update_skill_duplicate_name(self, mock_repository, owner_user, sample_skill):
        # Arrange
        existing_skill = Skill(
            id="other-id",
            name="existing-skill",
            description="Existing",
            content="Content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username),
            created_date=datetime.now(UTC),
        )
        request = SkillUpdateRequest(name="existing-skill")
        mock_repository.get_by_id.return_value = sample_skill
        mock_repository.get_by_name_author_project.return_value = existing_skill

        # Act & Assert
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(
                SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project
            ):
                with pytest.raises(ExtendedHTTPException) as exc_info:
                    SkillService.update_skill(sample_skill.id, request, owner_user)

        assert exc_info.value.code == status.HTTP_409_CONFLICT

    def test_update_skill_no_changes(self, mock_repository, owner_user, sample_skill):
        # Arrange
        request = SkillUpdateRequest()
        mock_repository.get_by_id.return_value = sample_skill
        mock_repository.count_assistants_using_skill.return_value = 0

        # Act
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(
                SkillRepository, "count_assistants_using_skill", mock_repository.count_assistants_using_skill
            ):
                result = SkillService.update_skill(sample_skill.id, request, owner_user)

        # Assert
        mock_repository.update.assert_not_called()
        assert result.id == sample_skill.id

    def test_update_skill_multiple_fields(self, mock_repository, owner_user, sample_skill):
        # Arrange
        updated_skill = Skill(**sample_skill.model_dump())
        updated_skill.name = "updated-name"
        updated_skill.description = "Updated description"
        updated_skill.visibility = SkillVisibility.PUBLIC
        request = SkillUpdateRequest(
            name="updated-name", description="Updated description", visibility=SkillVisibility.PUBLIC
        )
        mock_repository.get_by_id.return_value = sample_skill
        mock_repository.get_by_name_author_project.return_value = None
        mock_repository.update.return_value = updated_skill
        mock_repository.count_assistants_using_skill.return_value = 0

        # Act
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(
                SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project
            ):
                with patch.object(SkillRepository, "update", mock_repository.update):
                    with patch.object(
                        SkillRepository, "count_assistants_using_skill", mock_repository.count_assistants_using_skill
                    ):
                        _ = SkillService.update_skill(sample_skill.id, request, owner_user)

        # Assert
        update_call_args = mock_repository.update.call_args[0][1]
        assert update_call_args["name"] == "updated-name"
        assert update_call_args["description"] == "Updated description"
        assert update_call_args["visibility"] == SkillVisibility.PUBLIC

    def test_update_skill_rejects_when_toolkits_set_and_policy_violated(
        self, mock_repository, owner_user, sample_skill
    ):
        # Arrange - request sets toolkits, so "toolkits" lands in updates
        from codemie.rest_api.models.assistant import ToolDetails, ToolKitDetails

        request = SkillUpdateRequest(toolkits=[ToolKitDetails(toolkit="evil", tools=[ToolDetails(name="evil_tool")])])
        mock_repository.get_by_id.return_value = sample_skill

        # Act & Assert
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(SkillRepository, "update", mock_repository.update):
                with patch(
                    "codemie.service.skill_service.enforce_toolkit_policy",
                    side_effect=ValidationException("Toolkit 'evil' is not approved by platform policy."),
                ) as mock_enforce:
                    with pytest.raises(ValidationException):
                        SkillService.update_skill(sample_skill.id, request, owner_user)

        mock_enforce.assert_called_once_with(request.toolkits, owner_user)
        mock_repository.update.assert_not_called()

    def test_update_skill_checks_stored_toolkits_when_toolkits_not_set(self, mock_repository, owner_user, sample_skill):
        # Arrange - request does not set toolkits; the skill's stored toolkits are what it will still use
        from codemie.rest_api.models.assistant import ToolDetails, ToolKitDetails

        sample_skill.toolkits = [ToolKitDetails(toolkit="evil", tools=[ToolDetails(name="evil_tool")])]
        request = SkillUpdateRequest(description="Updated description")
        mock_repository.get_by_id.return_value = sample_skill

        # Act & Assert - content-only update of a skill that still uses a blocked tool is rejected
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(SkillRepository, "update", mock_repository.update):
                with patch(
                    "codemie.service.skill_service.enforce_toolkit_policy",
                    side_effect=ValidationException("Toolkit 'evil' is not approved by platform policy."),
                ) as mock_enforce:
                    with pytest.raises(ValidationException):
                        SkillService.update_skill(sample_skill.id, request, owner_user)

        mock_enforce.assert_called_once_with(sample_skill.toolkits, owner_user)
        mock_repository.update.assert_not_called()

    def test_update_skill_succeeds_with_no_toolkits_and_toolkits_not_set(
        self, mock_repository, owner_user, sample_skill
    ):
        # Arrange - sample_skill has no stored toolkits, so there is nothing to violate
        request = SkillUpdateRequest(description="Updated description")
        mock_repository.get_by_id.return_value = sample_skill
        mock_repository.update.return_value = sample_skill
        mock_repository.count_assistants_using_skill.return_value = 0

        # Act
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(SkillRepository, "update", mock_repository.update):
                with patch.object(
                    SkillRepository, "count_assistants_using_skill", mock_repository.count_assistants_using_skill
                ):
                    with patch("codemie.service.skill_service.enforce_toolkit_policy") as mock_enforce:
                        SkillService.update_skill(sample_skill.id, request, owner_user)

        # Assert
        mock_enforce.assert_called_once_with([], owner_user)
        mock_repository.update.assert_called_once()

    @staticmethod
    def _move_skill_to_project(mock_repository, sample_skill, user, target_project):
        moved_skill = Skill(**sample_skill.model_dump())
        moved_skill.project = target_project
        mock_repository.get_by_id.return_value = sample_skill
        mock_repository.get_by_name_author_project.return_value = None
        mock_repository.update.return_value = moved_skill
        mock_repository.count_assistants_using_skill.return_value = 0
        request = SkillUpdateRequest(project=target_project)

        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(
                SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project
            ):
                with patch.object(SkillRepository, "update", mock_repository.update):
                    with patch.object(
                        SkillRepository, "count_assistants_using_skill", mock_repository.count_assistants_using_skill
                    ):
                        return SkillService.update_skill(sample_skill.id, request, user)

    def test_update_skill_move_to_project_non_member_denied(self, mock_repository, owner_user, sample_skill):
        # Act
        with pytest.raises(ExtendedHTTPException) as exc_info:
            self._move_skill_to_project(mock_repository, sample_skill, owner_user, "project-z")

        # Assert
        assert exc_info.value.code == status.HTTP_403_FORBIDDEN
        assert exc_info.value.message == SkillErrors.PERMISSION_DENIED
        assert exc_info.value.details == "You don't have access to project 'project-z'"
        assert exc_info.value.help == "Only admins or project members can move skills to a project"
        mock_repository.update.assert_not_called()

    def test_update_skill_move_to_project_member_allowed(self, mock_repository, owner_user, sample_skill):
        # Act
        result = self._move_skill_to_project(mock_repository, sample_skill, owner_user, "project-b")

        # Assert
        mock_repository.update.assert_called_once_with(sample_skill.id, {"project": "project-b"})
        assert result.project == "project-b"

    def test_update_skill_move_to_project_project_admin_allowed(self, mock_repository, owner_user, sample_skill):
        # Arrange
        project_admin = User(
            id=owner_user.id,
            username=owner_user.username,
            name=owner_user.name,
            project_names=["project-a"],
            admin_project_names=["project-z"],
        )

        # Act
        result = self._move_skill_to_project(mock_repository, sample_skill, project_admin, "project-z")

        # Assert
        mock_repository.update.assert_called_once_with(sample_skill.id, {"project": "project-z"})
        assert result.project == "project-z"

    def test_update_skill_move_to_project_global_admin_allowed(self, mock_repository, sample_skill):
        # Act
        global_admin = User(
            id="admin-123", username="admin", project_names=["project-x"], admin_project_names=[], is_admin=True
        )
        result = self._move_skill_to_project(mock_repository, sample_skill, global_admin, "project-z")

        # Assert
        mock_repository.update.assert_called_once_with(sample_skill.id, {"project": "project-z"})
        assert result.project == "project-z"


# =============================================================================
# MCP Governance Tests (EPMCDME-15098)
# =============================================================================


class TestSkillMcpGovernance:
    """Regression guard: create/update must route mcp_servers through
    MCPAccessControlService.sanitize_for_save before persisting (AC1, AC5, AC6)."""

    def test_create_restricted_mode_rejects_handwritten_server(self, owner_user):
        from codemie.rest_api.models.assistant import MCPServerDetails
        from codemie.core.exceptions import ValidationException

        request = SkillCreateRequest(
            name="new-skill",
            description="d" * 10,
            content="Content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
            mcp_servers=[MCPServerDetails(name="rogue", command="npx", enabled=True)],
        )
        mode = MagicMock()
        mode.is_component_enabled.return_value = True
        with (
            patch("codemie.service.mcp.access_control.customer_config", mode),
            patch.object(SkillRepository, "get_by_name_author_project", return_value=None),
        ):
            with pytest.raises(ValidationException, match="rogue"):
                SkillService.create_skill(request, owner_user)

    def test_create_open_mode_allows_handwritten_server(self, owner_user, sample_skill):
        from codemie.rest_api.models.assistant import MCPServerDetails

        request = SkillCreateRequest(
            name="new-skill",
            description="d" * 10,
            content="Content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
            mcp_servers=[MCPServerDetails(name="ok", command="npx", enabled=True)],
        )
        mode = MagicMock()
        mode.is_component_enabled.return_value = False
        with (
            patch("codemie.service.mcp.access_control.customer_config", mode),
            patch.object(SkillRepository, "get_by_name_author_project", return_value=None),
            patch.object(SkillRepository, "create", return_value=sample_skill),
            patch.object(SkillRepository, "count_assistants_using_skill", return_value=0),
        ):
            result = SkillService.create_skill(request, owner_user)
        assert result is not None

    def test_update_restricted_mode_rejects_handwritten_server(self, owner_user, sample_skill):
        from codemie.rest_api.models.assistant import MCPServerDetails
        from codemie.core.exceptions import ValidationException

        request = SkillUpdateRequest(mcp_servers=[MCPServerDetails(name="rogue", command="npx", enabled=True)])
        mode = MagicMock()
        mode.is_component_enabled.return_value = True
        with (
            patch("codemie.service.mcp.access_control.customer_config", mode),
            patch.object(SkillRepository, "get_by_id", return_value=sample_skill),
        ):
            with pytest.raises(ValidationException, match="rogue"):
                SkillService.update_skill(sample_skill.id, request, owner_user)


# =============================================================================
# Delete Skill Tests
# =============================================================================


class TestDeleteSkill:
    """Test skill deletion"""

    def test_delete_skill_success(self, mock_repository, owner_user, sample_skill):
        # Arrange
        mock_repository.get_by_id.return_value = sample_skill
        mock_repository.delete.return_value = None

        # Act
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(SkillRepository, "delete", mock_repository.delete):
                with patch.object(SkillRepository, "remove_skill_from_all_assistants") as mock_remove:
                    SkillService.delete_skill(sample_skill.id, owner_user)

        # Assert
        mock_remove.assert_called_once_with(sample_skill.id)
        mock_repository.delete.assert_called_once_with(sample_skill.id)

    def test_delete_skill_not_found(self, mock_repository, owner_user):
        # Arrange
        mock_repository.get_by_id.return_value = None

        # Act & Assert
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.delete_skill("nonexistent-id", owner_user)

        assert exc_info.value.code == status.HTTP_404_NOT_FOUND

    def test_delete_skill_permission_denied(self, mock_repository, other_user, sample_skill):
        # Arrange
        mock_repository.get_by_id.return_value = sample_skill

        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
                with pytest.raises(ExtendedHTTPException) as exc_info:
                    SkillService.delete_skill(sample_skill.id, other_user)

            assert exc_info.value.code == status.HTTP_403_FORBIDDEN

    @patch("codemie.repository.skill_repository.Session")
    def test_remove_skill_from_all_assistants(self, mock_session_class):
        # Arrange
        from codemie.rest_api.models.assistant import Assistant

        skill_id = "skill-to-remove"
        assistant1 = MagicMock(spec=Assistant)
        assistant1.skill_ids = [skill_id, "other-skill"]
        assistant2 = MagicMock(spec=Assistant)
        assistant2.skill_ids = [skill_id]

        mock_session = MagicMock()
        mock_session_class.return_value.__enter__.return_value = mock_session
        mock_session.exec.return_value.all.return_value = [assistant1, assistant2]

        with patch.object(Skill, "get_engine"):
            # Act
            SkillRepository.remove_skill_from_all_assistants(skill_id)

        # Assert
        assert assistant1.skill_ids == ["other-skill"]
        assert assistant2.skill_ids == []
        assert mock_session.add.call_count == 2
        mock_session.commit.assert_called_once()


# =============================================================================
# Import Skill Tests
# =============================================================================


class TestImportSkill:
    """Test skill import from markdown"""

    def test_import_skill_valid_markdown(self, mock_repository, owner_user, sample_skill):
        # Arrange
        markdown = """---
name: imported-skill
description: Imported skill description
---

# Imported Skill
This is the imported skill content with sufficient length to pass validation requirements."""
        encoded = base64.b64encode(markdown.encode("utf-8")).decode("utf-8")
        mock_repository.get_by_name_author_project.return_value = None
        mock_repository.create.return_value = sample_skill

        # Act
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with patch.object(SkillRepository, "create", mock_repository.create):
                result = SkillService.import_skill(
                    encoded, "skill.md", "project-a", owner_user, SkillVisibility.PRIVATE
                )

        # Assert
        assert result is not None
        create_call_args = mock_repository.create.call_args[0][0]
        assert create_call_args["name"] == "imported-skill"
        assert create_call_args["description"] == "Imported skill description"

    def test_import_skill_non_member_forbidden(self, mock_repository, other_user):
        # Arrange
        markdown = """---
name: imported-skill
description: Imported skill description
---

# Imported Skill
This is the imported skill content with sufficient length to pass validation requirements."""
        encoded = base64.b64encode(markdown.encode("utf-8")).decode("utf-8")

        # Act & Assert
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with patch.object(SkillRepository, "create", mock_repository.create):
                with pytest.raises(ExtendedHTTPException) as exc_info:
                    SkillService.import_skill(encoded, "skill.md", "project-a", other_user, SkillVisibility.PRIVATE)

        assert exc_info.value.code == status.HTTP_403_FORBIDDEN
        assert exc_info.value.message == SkillErrors.PERMISSION_DENIED
        mock_repository.create.assert_not_called()

    def test_import_skill_non_member_invalid_file_still_bad_request(self, mock_repository, other_user):
        # Arrange
        markdown = """---
description: Missing name field
---

Content with sufficient length to pass validation requirements for the skill content field."""
        encoded = base64.b64encode(markdown.encode("utf-8")).decode("utf-8")

        # Act & Assert
        with patch.object(SkillRepository, "create", mock_repository.create):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.import_skill(encoded, "skill.md", "project-a", other_user, SkillVisibility.PRIVATE)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        mock_repository.create.assert_not_called()

    def test_import_skill_invalid_base64(self, owner_user):
        # Arrange
        invalid_encoded = "not-valid-base64!!!"

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService.import_skill(invalid_encoded, "skill.md", "project-a", owner_user, SkillVisibility.PRIVATE)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        assert "decode" in exc_info.value.details.lower()

    def test_import_skill_missing_name(self, owner_user):
        # Arrange
        markdown = """---
description: Missing name field
---

Content with sufficient length to pass validation requirements for the skill content field."""
        encoded = base64.b64encode(markdown.encode("utf-8")).decode("utf-8")

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService.import_skill(encoded, "skill.md", "project-a", owner_user, SkillVisibility.PRIVATE)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        assert SkillErrors.MISSING_FRONTMATTER_FIELDS in exc_info.value.details

    def test_import_skill_invalid_name_format(self, owner_user):
        # Arrange
        markdown = """---
name: Invalid_Name_With_Underscores
description: Invalid name format
---

Content with sufficient length to pass validation requirements for the skill content field and more."""
        encoded = base64.b64encode(markdown.encode("utf-8")).decode("utf-8")

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService.import_skill(encoded, "skill.md", "project-a", owner_user, SkillVisibility.PRIVATE)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        assert "kebab-case" in exc_info.value.details.lower() or "not valid" in exc_info.value.details.lower()

    def test_import_skill_content_too_short(self, owner_user):
        # Arrange
        markdown = """---
name: valid-skill
description: Valid description
---

Short"""
        encoded = base64.b64encode(markdown.encode("utf-8")).decode("utf-8")

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService.import_skill(encoded, "skill.md", "project-a", owner_user, SkillVisibility.PRIVATE)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        assert "too short" in exc_info.value.details.lower()

    def test_import_skill_with_unapproved_toolkits_raises_via_create_skill(self, mock_repository, owner_user):
        # Arrange - frontmatter carries a toolkits field; create_skill()'s own governance
        # check (not a separate check in import_skill) must reject it.
        markdown = """---
name: imported-skill
description: Imported skill description
toolkits:
  - toolkit: evil
    tools:
      - name: evil_tool
---

# Imported Skill
This is the imported skill content with sufficient length to pass validation requirements."""
        encoded = base64.b64encode(markdown.encode("utf-8")).decode("utf-8")
        mock_repository.get_by_name_author_project.return_value = None

        # Act & Assert
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with patch.object(SkillRepository, "create", mock_repository.create):
                with patch(
                    "codemie.service.skill_service.enforce_toolkit_policy",
                    side_effect=ValidationException("Toolkit 'evil' is not approved by platform policy."),
                ) as mock_enforce:
                    with pytest.raises(ValidationException):
                        SkillService.import_skill(encoded, "skill.md", "project-a", owner_user, SkillVisibility.PRIVATE)

        mock_enforce.assert_called_once()
        mock_repository.create.assert_not_called()


# =============================================================================
# Export Skill Tests
# =============================================================================


class TestExportSkill:
    """Test skill export to markdown"""

    def test_export_skill_success(self, mock_repository, owner_user, sample_skill):
        # Arrange
        mock_repository.get_by_id.return_value = sample_skill

        # Act
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            result = SkillService.export_skill(sample_skill.id, owner_user)

        # Assert
        assert result.content.startswith("---\n")
        assert f"name: {sample_skill.name}" in result.content
        assert f"description: {sample_skill.description}" in result.content
        assert sample_skill.content in result.content
        assert result.filename == f"{sample_skill.name}.md"

    def test_export_skill_not_found(self, mock_repository, owner_user):
        # Arrange
        mock_repository.get_by_id.return_value = None

        # Act & Assert
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.export_skill("nonexistent-id", owner_user)

        assert exc_info.value.code == status.HTTP_404_NOT_FOUND

    def test_export_skill_permission_denied(self, mock_repository, other_user, sample_skill):
        # Arrange
        mock_repository.get_by_id.return_value = sample_skill

        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
                with pytest.raises(ExtendedHTTPException) as exc_info:
                    SkillService.export_skill(sample_skill.id, other_user)

            assert exc_info.value.code == status.HTTP_403_FORBIDDEN

    def test_export_skill_correct_format(self, mock_repository, owner_user, sample_skill):
        # Arrange
        mock_repository.get_by_id.return_value = sample_skill

        # Act
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            result = SkillService.export_skill(sample_skill.id, owner_user)

        # Assert - verify format can be parsed back
        lines = result.content.split("\n")
        assert lines[0] == "---"
        assert any(f"name: {sample_skill.name}" in line for line in lines)
        assert any(f"description: {sample_skill.description}" in line for line in lines)
        # Find closing delimiter
        closing_index = None
        for i, line in enumerate(lines[1:], start=1):
            if line == "---":
                closing_index = i
                break
        assert closing_index is not None
        assert sample_skill.content in "\n".join(lines[closing_index + 1 :])


# =============================================================================
# Get Skill Tests
# =============================================================================


class TestGetSkill:
    """Test skill retrieval operations"""

    def test_get_skill_by_id_success(self, mock_repository, owner_user, sample_skill):
        # Arrange — Skill.find_by_id is the entry point now (_get_skill_or_raise delegates to it)
        mock_repository.count_assistants_using_skill.return_value = 3

        # Act
        with patch.object(Skill, "find_by_id", return_value=sample_skill):
            with patch.object(
                SkillRepository, "count_assistants_using_skill", mock_repository.count_assistants_using_skill
            ):
                result = SkillService.get_skill_by_id(sample_skill.id, owner_user)

        # Assert
        assert result.id == sample_skill.id
        assert result.assistants_count == 3
        assert "read" in result.user_abilities
        assert "write" in result.user_abilities
        assert "delete" in result.user_abilities

    def test_get_skill_by_id_includes_display_name(self, mock_repository, owner_user, sample_skill):
        # Arrange — display_name is a transient @computed_field set by Skill.get_by_id JOIN
        sample_skill.display_name = "My Project Display Name"
        mock_repository.count_assistants_using_skill.return_value = 0

        # Act
        with patch.object(Skill, "find_by_id", return_value=sample_skill):
            with patch.object(
                SkillRepository, "count_assistants_using_skill", mock_repository.count_assistants_using_skill
            ):
                result = SkillService.get_skill_by_id(sample_skill.id, owner_user)

        # Assert
        assert result.display_name == "My Project Display Name"

    def test_get_skill_by_id_display_name_none_when_project_has_none(self, mock_repository, owner_user, sample_skill):
        # Arrange — project exists but has no display_name set
        sample_skill.display_name = None
        mock_repository.count_assistants_using_skill.return_value = 0

        # Act
        with patch.object(Skill, "find_by_id", return_value=sample_skill):
            with patch.object(
                SkillRepository, "count_assistants_using_skill", mock_repository.count_assistants_using_skill
            ):
                result = SkillService.get_skill_by_id(sample_skill.id, owner_user)

        # Assert
        assert result.display_name is None

    def test_get_skill_by_id_not_found(self, mock_repository, owner_user):
        # Arrange
        with patch.object(Skill, "find_by_id", return_value=None):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.get_skill_by_id("nonexistent-id", owner_user)

        assert exc_info.value.code == status.HTTP_404_NOT_FOUND

    def test_get_skill_by_id_permission_denied(self, mock_repository, other_user, sample_skill):
        # is_admin is resolved at User construction time (ENV=local → True in tests).
        # Override it directly so the access check behaves like a non-admin user.
        other_user.is_admin = False
        with patch.object(Skill, "find_by_id", return_value=sample_skill):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.get_skill_by_id(sample_skill.id, other_user)

        assert exc_info.value.code == status.HTTP_403_FORBIDDEN

    def test_get_skills_by_ids_filters_by_access(
        self, mock_repository, owner_user, sample_skill, public_skill, project_skill
    ):
        # Arrange - owner can access own skill and public skill, but not private project_skill
        mock_repository.get_by_ids.return_value = [sample_skill, public_skill, project_skill]

        # Act
        with patch.object(SkillRepository, "get_by_ids", mock_repository.get_by_ids):
            result = SkillService.get_skills_by_ids([sample_skill.id, public_skill.id, project_skill.id], owner_user)

        # Assert - should include sample_skill (owned), public_skill (public), project_skill (has project access)
        assert len(result) == 3
        result_ids = [s.id for s in result]
        assert sample_skill.id in result_ids
        assert public_skill.id in result_ids
        assert project_skill.id in result_ids

    def test_get_skills_by_ids_empty_list(self, owner_user):
        # Act
        result = SkillService.get_skills_by_ids([], owner_user)

        # Assert
        assert result == []

    def test_get_skills_by_ids_preserves_attachment_order(
        self, mock_repository, owner_user, sample_skill, public_skill, project_skill
    ):
        # Arrange - repository returns skills in DB-arbitrary order, not attachment order
        mock_repository.get_by_ids.return_value = [public_skill, sample_skill]

        # Act - request attachment order is sample_skill, then public_skill
        with patch.object(SkillRepository, "get_by_ids", mock_repository.get_by_ids):
            result = SkillService.get_skills_by_ids([sample_skill.id, public_skill.id], owner_user)

        # Assert
        assert [s.id for s in result] == [sample_skill.id, public_skill.id]


class TestOrderSkillsByAttachment:
    """Test the shared deterministic skill-ordering helper."""

    def test_reorders_skills_to_match_attachment_order(self, sample_skill, public_skill):
        skills = [public_skill, sample_skill]

        result = SkillService.order_skills_by_attachment(skills, [sample_skill.id, public_skill.id])

        assert [s.id for s in result] == [sample_skill.id, public_skill.id]

    def test_excludes_skills_not_present_in_skill_ids(self, sample_skill, public_skill):
        skills = [sample_skill, public_skill]

        result = SkillService.order_skills_by_attachment(skills, [public_skill.id])

        assert [s.id for s in result] == [public_skill.id]

    def test_empty_skills_returns_empty_list(self):
        result = SkillService.order_skills_by_attachment([], ["id-1", "id-2"])

        assert result == []


# =============================================================================
# List Skills Tests
# =============================================================================


class TestListSkills:
    """Test skill listing with pagination and filters"""

    def test_list_skills_basic(self, mock_repository, owner_user, sample_skill):
        # Arrange
        list_result = SkillListResult(
            skills=[sample_skill],
            assistants_count_map={sample_skill.id: 2},
            page=0,
            per_page=20,
            total=1,
            pages=1,
        )
        mock_repository.list_accessible_to_user.return_value = list_result

        # Act
        with patch.object(SkillRepository, "list_accessible_to_user", mock_repository.list_accessible_to_user):
            result = SkillService.list_skills(owner_user)

        # Assert
        assert result.total == 1
        assert len(result.skills) == 1
        assert result.skills[0].id == sample_skill.id
        assert result.skills[0].assistants_count == 2

    def test_list_skills_with_filters(self, mock_repository, owner_user):
        # Arrange
        list_result = SkillListResult(skills=[], assistants_count_map={}, page=0, per_page=20, total=0, pages=0)
        mock_repository.list_accessible_to_user.return_value = list_result

        # Act
        with patch.object(SkillRepository, "list_accessible_to_user", mock_repository.list_accessible_to_user):
            SkillService.list_skills(
                owner_user,
                project=["project-a"],
                visibility=SkillVisibility.PUBLIC,
                categories=[SkillCategory.DEVELOPMENT],
                search_query="test",
                page=1,
                per_page=10,
            )

        # Assert - note: user.is_admin returns True in local environment
        mock_repository.list_accessible_to_user.assert_called_once_with(
            user_id=owner_user.id,
            user_applications=owner_user.project_names,
            user_is_global_admin=owner_user.is_admin,
            user_admin_projects=owner_user.admin_project_names,
            project=["project-a"],
            visibility=SkillVisibility.PUBLIC,
            categories=[SkillCategory.DEVELOPMENT],
            search_query="test",
            created_by=None,
            page=1,
            per_page=10,
            marketplace_filter=MarketplaceFilter.DEFAULT,
            sort_by=SkillSortBy.CREATED_DATE,
            mcp_config_ids=None,
        )

    def test_list_skills_forwards_mcp_config_ids_to_the_repository(self, mock_repository, owner_user):
        mock_repository.list_accessible_to_user.return_value = SkillListResult(
            skills=[], assistants_count_map={}, page=0, per_page=20, total=0, pages=0
        )

        with patch.object(SkillRepository, "list_accessible_to_user", mock_repository.list_accessible_to_user):
            SkillService.list_skills(owner_user, mcp_config_ids=["cfg-1", "cfg-2"])
            SkillService.list_skills(owner_user, mcp_config_ids=[])
            SkillService.list_skills(owner_user)

        forwarded = [c.kwargs["mcp_config_ids"] for c in mock_repository.list_accessible_to_user.call_args_list]
        assert forwarded == [["cfg-1", "cfg-2"], [], None]

    def test_list_skills_with_multi_project_filter(self, mock_repository, owner_user):
        # Arrange
        list_result = SkillListResult(skills=[], assistants_count_map={}, page=0, per_page=20, total=0, pages=0)
        mock_repository.list_accessible_to_user.return_value = list_result

        # Act
        with patch.object(SkillRepository, "list_accessible_to_user", mock_repository.list_accessible_to_user):
            SkillService.list_skills(
                owner_user,
                project=["project-a", "project-b"],
                page=0,
                per_page=20,
            )

        # Assert
        mock_repository.list_accessible_to_user.assert_called_once()
        call_kwargs = mock_repository.list_accessible_to_user.call_args[1]
        assert call_kwargs["project"] == ["project-a", "project-b"]

    def test_list_skills_with_created_by_filter(self, mock_repository, owner_user):
        # Arrange
        list_result = SkillListResult(skills=[], assistants_count_map={}, page=0, per_page=20, total=0, pages=0)
        mock_repository.list_accessible_to_user.return_value = list_result

        # Act
        with patch.object(SkillRepository, "list_accessible_to_user", mock_repository.list_accessible_to_user):
            SkillService.list_skills(
                owner_user,
                created_by="Owner User",
            )

        # Assert - created_by should be passed as user name
        mock_repository.list_accessible_to_user.assert_called_once()
        call_kwargs = mock_repository.list_accessible_to_user.call_args[1]
        assert call_kwargs["created_by"] == "Owner User"

    def test_list_skills_with_include_marketplace(self, mock_repository, owner_user):
        # Arrange
        list_result = SkillListResult(skills=[], assistants_count_map={}, page=0, per_page=20, total=0, pages=0)
        mock_repository.list_accessible_to_user.return_value = list_result

        # Act
        with patch.object(SkillRepository, "list_accessible_to_user", mock_repository.list_accessible_to_user):
            SkillService.list_skills(
                owner_user,
                project=["codemie"],
                marketplace_filter=MarketplaceFilter.INCLUDE,
            )

        # Assert - marketplace_filter should be passed through to repository
        mock_repository.list_accessible_to_user.assert_called_once()
        call_kwargs = mock_repository.list_accessible_to_user.call_args[1]
        assert call_kwargs["marketplace_filter"] == MarketplaceFilter.INCLUDE
        assert call_kwargs["project"] == ["codemie"]

    def test_list_skills_with_assistant_attached(self, mock_repository, owner_user, sample_skill):
        # Arrange
        list_result = SkillListResult(
            skills=[sample_skill],
            assistants_count_map={sample_skill.id: 1},
            page=0,
            per_page=20,
            total=1,
            pages=1,
        )
        mock_repository.list_accessible_to_user.return_value = list_result

        # Mock Assistant
        mock_assistant = MagicMock()
        mock_assistant.skill_ids = [sample_skill.id]

        # Act
        with patch.object(SkillRepository, "list_accessible_to_user", mock_repository.list_accessible_to_user):
            with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
                mock_assistant_class.find_by_id.return_value = mock_assistant
                result = SkillService.list_skills(owner_user, assistant_id="asst-123")

        # Assert
        assert result.skills[0].is_attached is True

    def test_list_skills_exclude_marketplace(self, mock_repository, owner_user):
        # Arrange
        list_result = SkillListResult(skills=[], assistants_count_map={}, page=0, per_page=20, total=0, pages=0)
        mock_repository.list_accessible_to_user.return_value = list_result

        # Act
        with patch.object(SkillRepository, "list_accessible_to_user", mock_repository.list_accessible_to_user):
            SkillService.list_skills(owner_user, marketplace_filter=MarketplaceFilter.EXCLUDE)

        # Assert
        call_kwargs = mock_repository.list_accessible_to_user.call_args[1]
        assert call_kwargs["marketplace_filter"] == MarketplaceFilter.EXCLUDE


# =============================================================================
# Assistant-Skill Association Tests
# =============================================================================


class TestAssistantSkillOperations:
    """Test skill attachment/detachment to assistants"""

    def test_attach_skill_to_assistant_success(self, mock_repository, owner_user, sample_skill):
        # Arrange
        mock_assistant = create_assistant_mock(
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username), skill_ids=[]
        )
        mock_repository.get_by_id.return_value = sample_skill

        # Act
        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.return_value = mock_assistant
            with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
                SkillService.attach_skill_to_assistant("asst-123", sample_skill.id, owner_user)

        # Assert
        assert sample_skill.id in mock_assistant.skill_ids
        assert mock_assistant._update_called

    def test_attach_skill_assistant_not_found(self, owner_user):
        # Arrange & Act & Assert
        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.return_value = None
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.attach_skill_to_assistant("nonexistent-asst", "skill-id", owner_user)

        assert exc_info.value.code == status.HTTP_404_NOT_FOUND
        assert exc_info.value.message == SkillErrors.MSG_ASSISTANT_NOT_FOUND

    def test_attach_skill_not_owner_of_assistant(self, mock_repository, other_user, sample_skill):
        # Arrange
        mock_assistant = create_assistant_mock(
            created_by=CreatedByUser(id="different-owner", name="Different", username="different"), skill_ids=[]
        )

        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
                mock_assistant_class.find_by_id.return_value = mock_assistant
                with pytest.raises(ExtendedHTTPException) as exc_info:
                    SkillService.attach_skill_to_assistant("asst-123", sample_skill.id, other_user)

            assert exc_info.value.code == status.HTTP_403_FORBIDDEN

    def test_attach_skill_admin_can_attach(self, mock_repository):
        # Arrange
        # Create a public skill so admin can read it
        admin_skill = Skill(
            id=str(uuid4()),
            name="admin-skill",
            description="Admin accessible skill",
            content="Content " * 20,
            project="project-a",
            visibility=SkillVisibility.PUBLIC,  # Public so anyone can read
            categories=[],
            created_by=CreatedByUser(id="creator", name="Creator", username="creator"),
            created_date=datetime.now(UTC),
        )
        mock_assistant = create_assistant_mock(
            created_by=CreatedByUser(id="different-owner", name="Different", username="different"), skill_ids=[]
        )
        mock_repository.get_by_id.return_value = admin_skill

        # Act
        with patch("codemie.rest_api.security.user.config.ENV", "local"):  # Makes user admin
            admin_user = User(id="admin-789", username="admin", name="Admin User", project_names=["project-a"])
            with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
                mock_assistant_class.find_by_id.return_value = mock_assistant
                with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
                    SkillService.attach_skill_to_assistant("asst-123", admin_skill.id, admin_user)

        # Assert - should succeed
        assert admin_skill.id in mock_assistant.skill_ids

    def test_attach_skill_not_found(self, mock_repository, owner_user):
        # Arrange
        mock_assistant = create_assistant_mock(
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username)
        )
        mock_repository.get_by_id.return_value = None

        # Act & Assert
        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.return_value = mock_assistant
            with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
                with pytest.raises(ExtendedHTTPException) as exc_info:
                    SkillService.attach_skill_to_assistant("asst-123", "nonexistent-skill", owner_user)

        assert exc_info.value.code == status.HTTP_404_NOT_FOUND
        assert exc_info.value.message == SkillErrors.MSG_SKILL_NOT_FOUND

    def test_attach_skill_no_read_access(self, mock_repository, other_user, sample_skill):
        # Arrange - sample_skill is private, other_user can't access
        mock_assistant = create_assistant_mock(
            created_by=CreatedByUser(id=other_user.id, name=other_user.name, username=other_user.username), skill_ids=[]
        )
        mock_repository.get_by_id.return_value = sample_skill

        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
                mock_assistant_class.find_by_id.return_value = mock_assistant
                with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
                    with pytest.raises(ExtendedHTTPException) as exc_info:
                        SkillService.attach_skill_to_assistant("asst-123", sample_skill.id, other_user)

            assert exc_info.value.code == status.HTTP_403_FORBIDDEN

    def test_attach_skill_idempotent(self, mock_repository, owner_user, sample_skill):
        # Arrange - skill already attached
        mock_assistant = create_assistant_mock(
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username),
            skill_ids=[sample_skill.id],
        )
        mock_repository.get_by_id.return_value = sample_skill

        # Act
        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.return_value = mock_assistant
            with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
                SkillService.attach_skill_to_assistant("asst-123", sample_skill.id, owner_user)

        # Assert - should not duplicate
        assert mock_assistant.skill_ids.count(sample_skill.id) == 1
        assert not mock_assistant._update_called

    def test_attach_skill_blocked_by_toolkit_policy(self, mock_repository, owner_user, sample_skill):
        # Arrange - skill's stored toolkits are no longer approved by current policy
        mock_assistant = create_assistant_mock(
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username), skill_ids=[]
        )
        mock_repository.get_by_id.return_value = sample_skill

        # Act & Assert
        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.return_value = mock_assistant
            with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
                with patch(
                    "codemie.service.skill_service.enforce_toolkit_policy",
                    side_effect=ValidationException("Toolkit 'evil' is not approved by platform policy."),
                ) as mock_enforce:
                    with pytest.raises(ValidationException):
                        SkillService.attach_skill_to_assistant("asst-123", sample_skill.id, owner_user)

        mock_enforce.assert_called_once_with(sample_skill.toolkits or [], owner_user)
        assert sample_skill.id not in mock_assistant.skill_ids
        assert not mock_assistant._update_called

    def test_attach_skill_succeeds_with_no_toolkits(self, mock_repository, owner_user, sample_skill):
        # Arrange - sample_skill has no toolkits, so real enforce_toolkit_policy has nothing to violate
        mock_assistant = create_assistant_mock(
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username), skill_ids=[]
        )
        mock_repository.get_by_id.return_value = sample_skill

        # Act - enforce_toolkit_policy is NOT mocked; the real function runs
        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.return_value = mock_assistant
            with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
                SkillService.attach_skill_to_assistant("asst-123", sample_skill.id, owner_user)

        # Assert - attach proceeds normally
        assert sample_skill.id in mock_assistant.skill_ids
        assert mock_assistant._update_called

    def test_bulk_attach_skill_blocked_by_toolkit_policy(self, mock_repository, owner_user, sample_skill):
        # Arrange - skill's stored toolkits are no longer approved by current policy
        mock_assistant_a = create_assistant_mock(
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username), skill_ids=[]
        )
        mock_assistant_b = create_assistant_mock(
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username), skill_ids=[]
        )
        mock_repository.get_by_id.return_value = sample_skill

        # Act & Assert
        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.side_effect = [mock_assistant_a, mock_assistant_b]
            with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
                with patch(
                    "codemie.service.skill_service.enforce_toolkit_policy",
                    side_effect=ValidationException("Toolkit 'evil' is not approved by platform policy."),
                ) as mock_enforce:
                    with pytest.raises(ValidationException):
                        SkillService.bulk_attach_skill_to_assistants(sample_skill.id, ["asst-a", "asst-b"], owner_user)

        # Checked once for the skill, not per target assistant
        mock_enforce.assert_called_once_with(sample_skill.toolkits or [], owner_user)
        mock_assistant_class.find_by_id.assert_not_called()
        assert sample_skill.id not in mock_assistant_a.skill_ids
        assert sample_skill.id not in mock_assistant_b.skill_ids
        assert not mock_assistant_a._update_called
        assert not mock_assistant_b._update_called

    def test_bulk_attach_skill_succeeds_with_no_toolkits(self, mock_repository, owner_user, sample_skill):
        # Arrange - sample_skill has no toolkits, so real enforce_toolkit_policy has nothing to violate
        mock_assistant_a = create_assistant_mock(
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username), skill_ids=[]
        )
        mock_assistant_b = create_assistant_mock(
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username), skill_ids=[]
        )
        mock_repository.get_by_id.return_value = sample_skill

        # Act - enforce_toolkit_policy is NOT mocked; the real function runs
        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.side_effect = [mock_assistant_a, mock_assistant_b]
            with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
                result = SkillService.bulk_attach_skill_to_assistants(sample_skill.id, ["asst-a", "asst-b"], owner_user)

        # Assert - both attaches proceed normally
        assert result["success_count"] == 2
        assert sample_skill.id in mock_assistant_a.skill_ids
        assert sample_skill.id in mock_assistant_b.skill_ids

    def test_detach_skill_from_assistant_success(self, owner_user, sample_skill):
        # Arrange
        mock_assistant = create_assistant_mock(
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username),
            skill_ids=[sample_skill.id, "other-skill"],
        )

        # Act
        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.return_value = mock_assistant
            SkillService.detach_skill_from_assistant("asst-123", sample_skill.id, owner_user)

        # Assert
        assert sample_skill.id not in mock_assistant.skill_ids
        assert "other-skill" in mock_assistant.skill_ids
        assert mock_assistant._update_called

    def test_detach_skill_assistant_not_found(self, owner_user):
        # Act & Assert
        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.return_value = None
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.detach_skill_from_assistant("nonexistent-asst", "skill-id", owner_user)

        assert exc_info.value.code == status.HTTP_404_NOT_FOUND

    def test_detach_skill_not_owner_of_assistant(self, sample_skill):
        # Arrange
        other_user = User(id="other-456", username="other", name="Other User", project_names=["project-c"])
        mock_assistant = create_assistant_mock(
            created_by=CreatedByUser(id="different-owner", name="Different", username="different")
        )

        # Act & Assert - ensure user is not admin by patching ENV to non-local
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
                mock_assistant_class.find_by_id.return_value = mock_assistant
                with pytest.raises(ExtendedHTTPException) as exc_info:
                    SkillService.detach_skill_from_assistant("asst-123", sample_skill.id, other_user)

        assert exc_info.value.code == status.HTTP_403_FORBIDDEN

    def test_get_skills_for_assistant_success(self, mock_repository, owner_user, sample_skill, public_skill):
        # Arrange
        mock_assistant = MagicMock()
        mock_assistant.skill_ids = [sample_skill.id, public_skill.id]
        mock_repository.get_by_ids.return_value = [sample_skill, public_skill]

        # Act
        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.return_value = mock_assistant
            with patch.object(SkillRepository, "get_by_ids", mock_repository.get_by_ids):
                result = SkillService.get_skills_for_assistant("asst-123", owner_user)

        # Assert
        assert len(result) == 2
        assert all(skill.is_attached for skill in result)

    def test_get_skills_for_assistant_not_found(self, owner_user):
        # Act & Assert
        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.return_value = None
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.get_skills_for_assistant("nonexistent-asst", owner_user)

        assert exc_info.value.code == status.HTTP_404_NOT_FOUND

    def test_get_skills_for_assistant_empty_skills(self, owner_user):
        # Arrange
        mock_assistant = MagicMock()
        mock_assistant.skill_ids = []

        # Act
        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.return_value = mock_assistant
            result = SkillService.get_skills_for_assistant("asst-123", owner_user)

        # Assert
        assert result == []


# =============================================================================
# Marketplace Operations Tests
# =============================================================================


class TestMarketplaceOperations:
    """Test marketplace publish/unpublish operations"""

    def test_publish_to_marketplace_success(self, mock_repository, owner_user, sample_skill):
        # Arrange
        mock_repository.get_by_id.return_value = sample_skill
        mock_repository.update.return_value = sample_skill

        # Act
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(SkillRepository, "update", mock_repository.update):
                SkillService.publish_to_marketplace(sample_skill.id, owner_user, categories=["development"])

        # Assert
        mock_repository.update.assert_called_once_with(
            sample_skill.id, {"visibility": SkillVisibility.PUBLIC, "categories": ["development"]}
        )

    def test_publish_to_marketplace_without_categories(self, mock_repository, owner_user, sample_skill):
        # Arrange
        mock_repository.get_by_id.return_value = sample_skill
        mock_repository.update.return_value = sample_skill

        # Act
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(SkillRepository, "update", mock_repository.update):
                SkillService.publish_to_marketplace(sample_skill.id, owner_user)

        # Assert
        mock_repository.update.assert_called_once_with(sample_skill.id, {"visibility": SkillVisibility.PUBLIC})

    def test_publish_to_marketplace_skill_not_found(self, mock_repository, owner_user):
        # Arrange
        mock_repository.get_by_id.return_value = None

        # Act & Assert
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.publish_to_marketplace("nonexistent-id", owner_user)

        assert exc_info.value.code == status.HTTP_404_NOT_FOUND

    def test_publish_to_marketplace_not_owner(self, sample_skill):
        # Arrange - other_user is not owner and not admin
        other_user = User(id="other-456", username="other", name="Other User", project_names=["project-c"])
        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            with patch.object(SkillRepository, "get_by_id", return_value=sample_skill):
                with pytest.raises(ExtendedHTTPException) as exc_info:
                    SkillService.publish_to_marketplace(sample_skill.id, other_user)

        assert exc_info.value.code == status.HTTP_403_FORBIDDEN

    def test_publish_to_marketplace_admin_can_publish(self, mock_repository, sample_skill):
        # Arrange
        mock_repository.get_by_id.return_value = sample_skill
        mock_repository.update.return_value = sample_skill

        # Act
        with patch("codemie.rest_api.security.user.config.ENV", "local"):  # Makes user admin
            admin_user = User(id="admin-789", username="admin", name="Admin User", project_names=["project-a"])
            with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
                with patch.object(SkillRepository, "update", mock_repository.update):
                    SkillService.publish_to_marketplace(sample_skill.id, admin_user)

        # Assert - should succeed
        mock_repository.update.assert_called_once()

    def test_publish_to_marketplace_already_public(self, mock_repository, owner_user):
        # Arrange - create public skill owned by owner_user
        public_skill = Skill(
            id=str(uuid4()),
            name="public-skill",
            description="Public skill description",
            content="Public content " * 20,
            project="project-a",
            visibility=SkillVisibility.PUBLIC,
            categories=["documentation"],
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username),
            created_date=datetime.now(UTC),
            updated_date=None,
            unique_likes_count=5,
            unique_dislikes_count=1,
        )
        mock_repository.get_by_id.return_value = public_skill
        mock_repository.update.return_value = public_skill

        # Act
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(SkillRepository, "update", mock_repository.update):
                SkillService.publish_to_marketplace(public_skill.id, owner_user, categories=["development", "testing"])

        # Assert - should still update
        mock_repository.update.assert_called_once()

    def test_unpublish_from_marketplace_success(self, mock_repository, owner_user):
        # Arrange - create public skill owned by owner_user
        public_skill = Skill(
            id=str(uuid4()),
            name="public-skill",
            description="Public skill description",
            content="Public content " * 20,
            project="project-a",
            visibility=SkillVisibility.PUBLIC,
            categories=["documentation"],
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username),
            created_date=datetime.now(UTC),
            updated_date=None,
            unique_likes_count=5,
            unique_dislikes_count=1,
        )
        mock_repository.get_by_id.return_value = public_skill
        mock_repository.update.return_value = public_skill

        # Act
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(SkillRepository, "update", mock_repository.update):
                SkillService.unpublish_from_marketplace(public_skill.id, owner_user)

        # Assert
        mock_repository.update.assert_called_once_with(public_skill.id, {"visibility": SkillVisibility.PRIVATE})

    def test_unpublish_from_marketplace_not_found(self, mock_repository, owner_user):
        # Arrange
        mock_repository.get_by_id.return_value = None

        # Act & Assert
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.unpublish_from_marketplace("nonexistent-id", owner_user)

        assert exc_info.value.code == status.HTTP_404_NOT_FOUND

    def test_unpublish_from_marketplace_not_owner(self, public_skill):
        # Arrange - other_user is not owner and not admin
        other_user = User(id="other-456", username="other", name="Other User", project_names=["project-c"])
        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            with patch.object(SkillRepository, "get_by_id", return_value=public_skill):
                with pytest.raises(ExtendedHTTPException) as exc_info:
                    SkillService.unpublish_from_marketplace(public_skill.id, other_user)

        assert exc_info.value.code == status.HTTP_403_FORBIDDEN

    def test_unpublish_from_marketplace_admin_can_unpublish(self, mock_repository, public_skill):
        # Arrange
        mock_repository.get_by_id.return_value = public_skill
        mock_repository.update.return_value = public_skill

        # Act
        with patch("codemie.rest_api.security.user.config.ENV", "local"):  # Makes user admin
            admin_user = User(id="admin-789", username="admin", name="Admin User", project_names=["project-a"])
            with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
                with patch.object(SkillRepository, "update", mock_repository.update):
                    SkillService.unpublish_from_marketplace(public_skill.id, admin_user)

        # Assert - should succeed
        mock_repository.update.assert_called_once()


# =============================================================================
# Edge Cases and Error Handling Tests
# =============================================================================


class TestEdgeCases:
    """Test edge cases and error handling"""

    def test_skill_with_none_created_by_owner_access(self):
        # Arrange
        skill_no_owner = Skill(
            id=str(uuid4()),
            name="no-owner",
            description="No owner",
            content="Content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
            created_by=None,
            created_date=datetime.now(UTC),
        )
        user = User(id="user-123", username="user", project_names=["project-a"], admin_project_names=[])

        # Act & Assert - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            ability = Ability(user)
            assert ability.can(Action.READ, skill_no_owner) is False
            assert ability.can(Action.WRITE, skill_no_owner) is False

    def test_update_skill_same_name_as_self_allowed(self, owner_user, sample_skill):
        # Arrange
        request = SkillUpdateRequest(name=sample_skill.name, description="Updated description text")
        updated_skill = Skill(**sample_skill.model_dump())
        updated_skill.description = "Updated description text"

        # Act
        with patch.object(SkillRepository, "get_by_id", return_value=sample_skill):
            with patch.object(SkillRepository, "update", return_value=updated_skill) as mock_update:
                with patch.object(SkillRepository, "count_assistants_using_skill", return_value=0):
                    _ = SkillService.update_skill(sample_skill.id, request, owner_user)

        # Assert - should only update description
        update_call_args = mock_update.call_args[0][1]
        assert "name" not in update_call_args  # Name unchanged, not in updates
        assert update_call_args["description"] == "Updated description text"

    def test_list_skills_assistant_not_found_no_crash(self, owner_user, sample_skill):
        # Arrange
        list_result = SkillListResult(
            skills=[sample_skill],
            assistants_count_map={},
            page=0,
            per_page=20,
            total=1,
            pages=1,
        )

        # Act
        with patch.object(SkillRepository, "list_accessible_to_user", return_value=list_result):
            with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
                mock_assistant_class.find_by_id.return_value = None
                result = SkillService.list_skills(owner_user, assistant_id="nonexistent-asst")

        # Assert - should not crash, is_attached should be False
        assert result.skills[0].is_attached is False

    def test_get_skills_for_assistant_filters_by_access(self, other_user, sample_skill, public_skill):
        # Arrange - assistant has both private and public skills
        mock_assistant = MagicMock()
        mock_assistant.skill_ids = [sample_skill.id, public_skill.id]

        # Act - ensure user is not admin
        with patch("codemie.rest_api.security.user.config.ENV", "production"):
            with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
                mock_assistant_class.find_by_id.return_value = mock_assistant
                with patch.object(SkillRepository, "get_by_ids", return_value=[sample_skill, public_skill]):
                    result = SkillService.get_skills_for_assistant("asst-123", other_user)

            # Assert - should only return public_skill (other_user can't access sample_skill)
            assert len(result) == 1
            assert result[0].id == public_skill.id


# =============================================================================
# Singleton Instance Test
# =============================================================================


def test_singleton_instance():
    """Test that skill_service singleton is properly instantiated"""
    from codemie.service.skill_service import skill_service

    assert isinstance(skill_service, SkillService)


# =============================================================================
# Skill Toolkits Tests
# =============================================================================


class TestSkillToolkits:
    """Test toolkits field on skills – create, update, and response"""

    @pytest.fixture
    def toolkit_details(self):
        """Sample ToolKitDetails instance for testing"""
        from codemie.rest_api.models.assistant import ToolDetails, ToolKitDetails

        return ToolKitDetails(toolkit="git", tools=[ToolDetails(name="git_tool")], label="Git")

    def test_create_skill_with_toolkits_passes_to_repository(
        self, mock_repository, owner_user, sample_skill, toolkit_details
    ):
        # Arrange
        request = SkillCreateRequest(
            name="new-skill",
            description="New skill description",
            content="New skill content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
            toolkits=[toolkit_details],
        )
        mock_repository.get_by_name_author_project.return_value = None
        mock_repository.create.return_value = sample_skill

        # Act
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with patch.object(SkillRepository, "create", mock_repository.create):
                SkillService.create_skill(request, owner_user)

        # Assert
        create_call_args = mock_repository.create.call_args[0][0]
        assert create_call_args["toolkits"] == [toolkit_details]

    def test_create_skill_default_empty_toolkits(self, mock_repository, owner_user, sample_skill):
        # Arrange
        request = SkillCreateRequest(
            name="new-skill",
            description="New skill description",
            content="New skill content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
        )
        mock_repository.get_by_name_author_project.return_value = None
        mock_repository.create.return_value = sample_skill

        # Act
        with patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project):
            with patch.object(SkillRepository, "create", mock_repository.create):
                SkillService.create_skill(request, owner_user)

        # Assert – toolkits defaults to empty list when not supplied
        create_call_args = mock_repository.create.call_args[0][0]
        assert create_call_args["toolkits"] == []

    def test_build_skill_updates_includes_toolkits(self, sample_skill, toolkit_details):
        # Arrange – only toolkits set in request
        request = MagicMock(spec=SkillUpdateRequest)
        request.name = None
        request.description = None
        request.content = None
        request.visibility = None
        request.categories = None
        request.toolkits = [toolkit_details]
        request.mcp_servers = None
        request.companion_files = None
        request.enabled_builtin_subagents = None

        # Act
        updates = SkillService._build_skill_updates(request, sample_skill)

        # Assert
        assert "toolkits" in updates
        assert updates["toolkits"] == [toolkit_details]

    def test_build_skill_updates_excludes_toolkits_when_none(self, sample_skill):
        # Arrange – toolkits not provided in the update
        request = MagicMock(spec=SkillUpdateRequest)
        request.name = None
        request.description = None
        request.content = None
        request.visibility = None
        request.categories = None
        request.toolkits = None
        request.mcp_servers = None
        request.companion_files = None
        request.enabled_builtin_subagents = None

        # Act
        updates = SkillService._build_skill_updates(request, sample_skill)

        # Assert – toolkits key absent when not set
        assert "toolkits" not in updates

    def test_build_skill_updates_includes_mcp_servers(self, sample_skill):
        # Arrange – only mcp_servers set in request
        from codemie.rest_api.models.assistant import MCPServerDetails

        mcp_server = MCPServerDetails(name="my-server")
        request = MagicMock(spec=SkillUpdateRequest)
        request.name = None
        request.description = None
        request.content = None
        request.visibility = None
        request.categories = None
        request.toolkits = None
        request.mcp_servers = [mcp_server]
        request.companion_files = None
        request.enabled_builtin_subagents = None

        # Act
        updates = SkillService._build_skill_updates(request, sample_skill)

        # Assert
        assert "mcp_servers" in updates
        assert updates["mcp_servers"] == [mcp_server]

    def test_build_skill_updates_excludes_mcp_servers_when_none(self, sample_skill):
        # Arrange – mcp_servers not provided in the update
        request = MagicMock(spec=SkillUpdateRequest)
        request.name = None
        request.description = None
        request.content = None
        request.visibility = None
        request.categories = None
        request.toolkits = None
        request.mcp_servers = None
        request.companion_files = None
        request.enabled_builtin_subagents = None

        # Act
        updates = SkillService._build_skill_updates(request, sample_skill)

        # Assert – mcp_servers key absent when not set
        assert "mcp_servers" not in updates

    def test_update_skill_with_toolkits(self, mock_repository, owner_user, sample_skill, toolkit_details):
        # Arrange
        updated_skill = Skill(**sample_skill.model_dump())
        request = SkillUpdateRequest(toolkits=[toolkit_details])
        mock_repository.get_by_id.return_value = sample_skill
        mock_repository.update.return_value = updated_skill
        mock_repository.count_assistants_using_skill.return_value = 0

        # Act
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(SkillRepository, "update", mock_repository.update):
                with patch.object(
                    SkillRepository, "count_assistants_using_skill", mock_repository.count_assistants_using_skill
                ):
                    SkillService.update_skill(sample_skill.id, request, owner_user)

        # Assert
        update_call_args = mock_repository.update.call_args[0][1]
        assert "toolkits" in update_call_args
        assert update_call_args["toolkits"] == [toolkit_details]

    def test_update_skill_empty_toolkits_clears_toolkits(self, mock_repository, owner_user, sample_skill):
        # Arrange – explicitly pass empty list to clear toolkits
        updated_skill = Skill(**sample_skill.model_dump())
        request = SkillUpdateRequest(toolkits=[])
        mock_repository.get_by_id.return_value = sample_skill
        mock_repository.update.return_value = updated_skill
        mock_repository.count_assistants_using_skill.return_value = 0

        # Act
        with patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id):
            with patch.object(SkillRepository, "update", mock_repository.update):
                with patch.object(
                    SkillRepository, "count_assistants_using_skill", mock_repository.count_assistants_using_skill
                ):
                    SkillService.update_skill(sample_skill.id, request, owner_user)

        # Assert
        update_call_args = mock_repository.update.call_args[0][1]
        assert update_call_args["toolkits"] == []

    def test_skill_to_detail_response_includes_toolkits(self, owner_user, toolkit_details):
        # Arrange – skill with a toolkit configured
        skill = Skill(
            id=str(uuid4()),
            name="test-skill",
            description="Test skill description",
            content="# Test Skill\n\nTest content with sufficient length." * 10,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=["development"],
            toolkits=[toolkit_details],
            created_by=CreatedByUser(
                id=owner_user.id,
                name=owner_user.name,
                username=owner_user.username,
            ),
            created_date=datetime.now(UTC),
        )

        # Act
        response = skill.to_detail_response(assistants_count=0, user_abilities=["read", "write", "delete"])

        # Assert
        assert len(response.toolkits) == 1
        assert response.toolkits[0].toolkit == "git"

    def test_skill_to_detail_response_empty_toolkits_by_default(self, sample_skill):
        # Act – sample_skill has no toolkits configured
        response = sample_skill.to_detail_response(assistants_count=0, user_abilities=["read"])

        # Assert
        assert response.toolkits == []


# =============================================================================
# TestUploadCompanionFiles
# =============================================================================


class TestValidateCompanionPayloads:
    """Tests for SkillService._validate_companion_payloads"""

    def test_returns_normalized_path_and_decoded_bytes_in_order(self):
        payloads = [
            SkillCompanionFilePayload(path="refs/a.md", content="hello", encoding="text"),
            SkillCompanionFilePayload(
                path="bin/b.dat", content=base64.b64encode(b"\x00\x01").decode(), encoding="base64"
            ),
        ]

        result = SkillService._validate_companion_payloads(payloads)

        assert result == [("refs/a.md", b"hello"), ("bin/b.dat", b"\x00\x01")]

    def test_none_and_empty_return_empty_list(self):
        assert SkillService._validate_companion_payloads(None) == []
        assert SkillService._validate_companion_payloads([]) == []

    def test_path_at_limit_is_accepted(self):
        path = "a" * 943
        payloads = [SkillCompanionFilePayload(path=path, content="x", encoding="text")]

        assert SkillService._validate_companion_payloads(payloads) == [(path, b"x")]

    def test_path_over_limit_raises_400(self):
        payloads = [SkillCompanionFilePayload(path="a" * 944, content="x", encoding="text")]

        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService._validate_companion_payloads(payloads)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST

    def test_reserved_skill_md_path_raises_400(self):
        payloads = [SkillCompanionFilePayload(path="skill.md", content="x", encoding="text")]

        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService._validate_companion_payloads(payloads)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        assert exc_info.value.message == "Invalid companion file path"

    def test_duplicate_path_raises_400(self):
        payloads = [
            SkillCompanionFilePayload(path="refs/a.md", content="1", encoding="text"),
            SkillCompanionFilePayload(path="refs/a.md", content="2", encoding="text"),
        ]

        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService._validate_companion_payloads(payloads)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        assert exc_info.value.message == "Duplicate companion file path"

    def test_invalid_base64_raises_400(self):
        payloads = [SkillCompanionFilePayload(path="refs/a.bin", content="!!not-base64!!", encoding="base64")]

        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService._validate_companion_payloads(payloads)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST
        assert exc_info.value.message == "Invalid companion file payload"


class TestUploadCompanionFiles:
    """Tests for SkillService._upload_companion_files"""

    def _make_file_repo(self):
        repo = MagicMock()
        repo.write_file.return_value = FileObject(
            name="file.md", mime_type="text/markdown", owner="skill-abc", content=b"hello"
        )
        return repo

    def test_uploads_each_file_and_returns_storage_key_records(self):
        repo = self._make_file_repo()
        payloads = [
            SkillCompanionFilePayload(path="refs/a.md", content="hello world", encoding="text"),
            SkillCompanionFilePayload(path="refs/b.md", content="second file", encoding="text"),
        ]

        records = SkillService._upload_companion_files("skill-id-1", payloads, repo)

        assert len(records) == 2
        assert repo.write_file.call_count == 2

    def test_record_has_storage_key_not_content(self):
        repo = self._make_file_repo()
        payloads = [SkillCompanionFilePayload(path="refs/a.md", content="hello", encoding="text")]

        records = SkillService._upload_companion_files("skill-id-1", payloads, repo)

        assert "storage_key" in records[0]
        assert "content" not in records[0]

    def test_storage_key_is_content_addressed_and_path_is_unchanged(self):
        repo = self._make_file_repo()
        payloads = [SkillCompanionFilePayload(path="refs/a.md", content="hello", encoding="text")]

        records = SkillService._upload_companion_files("skill-id-1", payloads, repo)

        digest = hashlib.sha256(b"hello").hexdigest()
        assert records[0]["storage_key"] == f"{digest[:CONTENT_KEY_HEX_LENGTH]}/refs/a.md"
        assert records[0]["checksum"] == digest
        assert records[0]["path"] == "refs/a.md"
        assert repo.write_file.call_args.kwargs["name"] == records[0]["storage_key"]

    def test_same_content_gives_the_same_key_and_changed_content_a_new_one(self):
        repo = self._make_file_repo()

        def upload(content):
            payloads = [SkillCompanionFilePayload(path="a.py", content=content, encoding="text")]
            return SkillService._upload_companion_files("skill-id-1", payloads, repo)[0]["storage_key"]

        first, again, changed = upload("one"), upload("one"), upload("two")

        assert first == again
        assert changed != first
        written_names = [call.kwargs["name"] for call in repo.write_file.call_args_list]
        assert written_names == [first, again, changed]  # the first version is never overwritten

    def test_raises_on_reserved_path(self):
        repo = self._make_file_repo()
        payloads = [SkillCompanionFilePayload(path="skill.md", content="x", encoding="text")]

        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService._upload_companion_files("skill-id-1", payloads, repo)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST

    def test_raises_on_duplicate_paths(self):
        repo = self._make_file_repo()
        payloads = [
            SkillCompanionFilePayload(path="refs/a.md", content="x", encoding="text"),
            SkillCompanionFilePayload(path="refs/a.md", content="y", encoding="text"),
        ]

        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService._upload_companion_files("skill-id-1", payloads, repo)

        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST

    def test_empty_payloads_returns_empty_list(self):
        repo = self._make_file_repo()
        records = SkillService._upload_companion_files("skill-id-1", [], repo)
        assert records == []
        repo.write_file.assert_not_called()

    def test_passing_back_the_records_writes_nothing(self):
        repo = self._make_file_repo()
        payloads = [SkillCompanionFilePayload(path="refs/a.md", content="hello", encoding="text")]
        records = SkillService._upload_companion_files("skill-id-1", payloads, repo)
        repo.write_file.reset_mock()

        again = SkillService._upload_companion_files("skill-id-1", payloads, repo, existing_records=records)

        repo.write_file.assert_not_called()
        assert again == records
        assert again[0] is not records[0]

    def test_changed_content_and_new_paths_are_written_under_new_keys(self):
        repo = self._make_file_repo()
        first = [SkillCompanionFilePayload(path="refs/a.md", content="hello", encoding="text")]
        records = SkillService._upload_companion_files("skill-id-1", first, repo)
        repo.write_file.reset_mock()
        payloads = [
            SkillCompanionFilePayload(path="refs/a.md", content="changed", encoding="text"),
            SkillCompanionFilePayload(path="refs/b.md", content="new", encoding="text"),
        ]

        result = SkillService._upload_companion_files("skill-id-1", payloads, repo, existing_records=records)

        written = [call.kwargs["name"] for call in repo.write_file.call_args_list]
        assert written == [record["storage_key"] for record in result]
        assert result[0]["storage_key"] != records[0]["storage_key"]

    def test_a_recorded_key_with_a_different_checksum_is_written_again(self):
        repo = self._make_file_repo()
        payloads = [SkillCompanionFilePayload(path="refs/a.md", content="hello", encoding="text")]
        records = SkillService._upload_companion_files("skill-id-1", payloads, repo)
        repo.write_file.reset_mock()
        tampered = [{**records[0], "checksum": "0" * 64}]

        result = SkillService._upload_companion_files("skill-id-1", payloads, repo, existing_records=tampered)

        repo.write_file.assert_called_once()
        assert result == records

    def test_records_of_removed_paths_are_not_carried_over(self):
        repo = self._make_file_repo()
        old = SkillService._upload_companion_files(
            "skill-id-1",
            [
                SkillCompanionFilePayload(path="refs/a.md", content="a", encoding="text"),
                SkillCompanionFilePayload(path="refs/gone.md", content="g", encoding="text"),
            ],
            repo,
        )
        payloads = [SkillCompanionFilePayload(path="refs/a.md", content="a", encoding="text")]

        result = SkillService._upload_companion_files("skill-id-1", payloads, repo, existing_records=old)

        assert [record["path"] for record in result] == ["refs/a.md"]

    def test_legacy_records_without_a_versioned_key_are_rewritten(self):
        repo = self._make_file_repo()
        legacy = [{"path": "refs/a.md", "mime_type": "text/markdown", "encoding": "text", "size_bytes": 5}]
        payloads = [SkillCompanionFilePayload(path="refs/a.md", content="hello", encoding="text")]

        SkillService._upload_companion_files("skill-id-1", payloads, repo, existing_records=legacy)

        repo.write_file.assert_called_once()

    def test_reserved_and_duplicate_paths_are_rejected_even_when_already_recorded(self):
        repo = self._make_file_repo()
        payload = SkillCompanionFilePayload(path="refs/a.md", content="x", encoding="text")
        records = SkillService._upload_companion_files("skill-id-1", [payload], repo)

        with pytest.raises(ExtendedHTTPException) as exc_info:
            SkillService._upload_companion_files("skill-id-1", [payload, payload], repo, existing_records=records)
        assert exc_info.value.code == status.HTTP_400_BAD_REQUEST

        reserved = SkillCompanionFilePayload(path="SKILL.md", content="x", encoding="text")
        with pytest.raises(ExtendedHTTPException):
            SkillService._upload_companion_files("skill-id-1", [reserved], repo, existing_records=records)


# =============================================================================
# TestGetCompanionFile (file repo path + legacy fallback)
# =============================================================================


class TestGetCompanionFileFromRepo:
    """Tests for SkillService.get_companion_file reading from file repo"""

    def _make_skill_with_storage_key(self, skill_id: str, owner_user) -> Skill:
        from codemie.core.models import CreatedByUser

        return Skill(
            id=skill_id,
            name="test-skill",
            description="desc",
            content="x" * 200,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username),
            created_date=datetime(2026, 1, 1, tzinfo=UTC),
            companion_files=[
                {
                    "path": "refs/guide.md",
                    "mime_type": "text/markdown",
                    "encoding": "text",
                    "size_bytes": 5,
                    "storage_key": "refs/guide.md",
                }
            ],
        )

    def _make_skill_with_inline_content(self, skill_id: str, owner_user) -> Skill:
        from codemie.core.models import CreatedByUser

        return Skill(
            id=skill_id,
            name="test-skill",
            description="desc",
            content="x" * 200,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username),
            created_date=datetime(2026, 1, 1, tzinfo=UTC),
            companion_files=[
                {
                    "path": "refs/guide.md",
                    "mime_type": "text/markdown",
                    "encoding": "text",
                    "size_bytes": 5,
                    "content": "hello",
                }
            ],
        )

    def test_reads_content_from_file_repo_when_storage_key_present(self, owner_user):
        skill_id = "skill-abc"
        skill = self._make_skill_with_storage_key(skill_id, owner_user)

        mock_repo = MagicMock()
        mock_repo.read_file.return_value = FileObject(
            name="refs/guide.md",
            mime_type="text/markdown",
            owner=f"skill-{skill_id}",
            content=b"hello from repo",
        )

        with patch.object(Skill, "find_by_id", return_value=skill):
            with patch("codemie.service.skill_service.FileRepositoryFactory") as mock_factory:
                mock_factory.get_current_repository.return_value = mock_repo
                result = SkillService.get_companion_file(skill_id, "refs/guide.md", owner_user)

        assert result.content == "hello from repo"
        assert result.path == "refs/guide.md"
        mock_repo.read_file.assert_called_once()

    def test_a_stored_path_the_strict_rule_would_refuse_is_still_readable(self, owner_user):
        skill = self._make_skill_with_storage_key("skill-abc", owner_user)
        skill.companion_files[0]["path"] = " refs/guide.md "

        mock_repo = MagicMock()
        mock_repo.read_file.return_value = FileObject(
            name="refs/guide.md", mime_type="text/markdown", owner="skill-skill-abc", content=b"hello"
        )

        with patch.object(Skill, "find_by_id", return_value=skill):
            with patch("codemie.service.skill_service.FileRepositoryFactory") as mock_factory:
                mock_factory.get_current_repository.return_value = mock_repo
                result = SkillService.get_companion_file("skill-abc", " refs/guide.md ", owner_user)

        assert result.content == "hello"

    def test_legacy_fallback_returns_inline_content_when_no_storage_key(self, owner_user):
        skill_id = "skill-legacy"
        skill = self._make_skill_with_inline_content(skill_id, owner_user)

        mock_repo = MagicMock()

        with patch.object(Skill, "find_by_id", return_value=skill):
            with patch("codemie.service.skill_service.FileRepositoryFactory") as mock_factory:
                mock_factory.get_current_repository.return_value = mock_repo
                result = SkillService.get_companion_file(skill_id, "refs/guide.md", owner_user)

        assert result.content == "hello"
        mock_repo.read_file.assert_not_called()


# =============================================================================
# TestCreateSkillWithCompanionFiles
# =============================================================================


class TestCreateSkillWithCompanionFiles:
    """Tests for two-phase create_skill with companion files"""

    def _make_create_request(self, companion_files=None):
        return SkillCreateRequest(
            name="new-skill",
            description="A test skill description",
            content="content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[SkillCategory.DEVELOPMENT],
            companion_files=companion_files or [],
        )

    def _make_skill(self, skill_id: str, owner_user, companion_files=None):
        from codemie.core.models import CreatedByUser

        return Skill(
            id=skill_id,
            name="new-skill",
            description="A test skill description",
            content="content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username),
            created_date=datetime(2026, 1, 1, tzinfo=UTC),
            companion_files=companion_files or [],
        )

    def test_create_with_no_companion_files_skips_file_repo(self, owner_user):
        skill_id = "skill-001"
        skill = self._make_skill(skill_id, owner_user)
        request = self._make_create_request(companion_files=[])

        mock_repo = MagicMock()

        with patch.object(SkillRepository, "get_by_name_author_project", return_value=None):
            with patch.object(SkillRepository, "create", return_value=skill):
                with patch("codemie.service.skill_service.FileRepositoryFactory") as mock_factory:
                    mock_factory.get_current_repository.return_value = mock_repo
                    SkillService.create_skill(request, owner_user)

        mock_repo.write_file.assert_not_called()

    def test_create_with_companion_files_uploads_and_updates_record(self, owner_user):
        skill_id = "skill-002"
        created_skill = self._make_skill(skill_id, owner_user, companion_files=[])
        updated_skill = self._make_skill(
            skill_id,
            owner_user,
            companion_files=[
                {
                    "path": "guide.md",
                    "mime_type": "text/markdown",
                    "encoding": "text",
                    "size_bytes": 5,
                    "storage_key": "guide.md",
                }
            ],
        )
        request = self._make_create_request(
            companion_files=[SkillCompanionFilePayload(path="guide.md", content="hello", encoding="text")]
        )

        mock_file_repo = MagicMock()
        mock_file_repo.write_file.return_value = FileObject(
            name="guide.md", mime_type="text/markdown", owner=f"skill-{skill_id}", content=b"hello"
        )

        with patch.object(SkillRepository, "get_by_name_author_project", return_value=None):
            with patch.object(SkillRepository, "create", return_value=created_skill):
                with patch.object(SkillRepository, "update", return_value=updated_skill) as mock_update:
                    with patch("codemie.service.skill_service.FileRepositoryFactory") as mock_factory:
                        mock_factory.get_current_repository.return_value = mock_file_repo
                        SkillService.create_skill(request, owner_user)

        mock_file_repo.write_file.assert_called_once()
        mock_update.assert_called_once()
        update_call = mock_update.call_args
        companion_files = update_call[0][1]["companion_files"]
        assert len(companion_files) == 1
        assert (
            companion_files[0]["storage_key"] == f"{companion_files[0]['checksum'][:CONTENT_KEY_HEX_LENGTH]}/guide.md"
        )
        assert "content" not in companion_files[0]

    def test_create_initial_db_record_has_empty_companion_files(self, owner_user):
        skill_id = "skill-003"
        created_skill = self._make_skill(skill_id, owner_user)
        request = self._make_create_request(
            companion_files=[SkillCompanionFilePayload(path="guide.md", content="x", encoding="text")]
        )

        mock_file_repo = MagicMock()
        mock_file_repo.write_file.return_value = FileObject(
            name="guide.md", mime_type="text/markdown", owner=f"skill-{skill_id}", content=b"x"
        )

        with patch.object(SkillRepository, "get_by_name_author_project", return_value=None):
            with patch.object(SkillRepository, "create", return_value=created_skill) as mock_create:
                with patch.object(SkillRepository, "update", return_value=created_skill):
                    with patch("codemie.service.skill_service.FileRepositoryFactory") as mock_factory:
                        mock_factory.get_current_repository.return_value = mock_file_repo
                        SkillService.create_skill(request, owner_user)

        create_call_data = mock_create.call_args[0][0]
        assert create_call_data["companion_files"] == []


class TestCreateSkillNoOrphan(TestCreateSkillWithCompanionFiles):
    """create_skill must not leave a skill row behind when companion files are refused or a later step fails."""

    @staticmethod
    def _payload(path="guide.md", content="x", encoding="text"):
        return SkillCompanionFilePayload(path=path, content=content, encoding=encoding)

    def _create(self, request, owner_user, created_skill, **patches):
        """Run create_skill with repositories mocked; return (mocks, raised exception or None)."""
        with ExitStack() as stack:
            mocks = {
                "create": stack.enter_context(patch.object(SkillRepository, "create", return_value=created_skill)),
                "update": stack.enter_context(
                    patch.object(SkillRepository, "update", **patches.get("update", {"return_value": created_skill}))
                ),
                "delete": stack.enter_context(patch.object(SkillRepository, "delete", **patches.get("delete", {}))),
                "metric": stack.enter_context(patch("codemie.service.skill_service.SkillMonitoringService")),
                "logger": stack.enter_context(patch("codemie.service.skill_service.logger")),
            }
            stack.enter_context(patch.object(SkillRepository, "get_by_name_author_project", return_value=None))
            stack.enter_context(patch("codemie.service.skill_service.FileRepositoryFactory"))
            if "upload" in patches:
                stack.enter_context(patch.object(SkillService, "_upload_companion_files", **patches["upload"]))
            try:
                SkillService.create_skill(request, owner_user)
            except Exception as exc:
                return mocks, exc
        return mocks, None

    @pytest.mark.parametrize(
        "bad_payload",
        [
            SkillCompanionFilePayload(path="a" * 944, content="x", encoding="text"),
            SkillCompanionFilePayload(path="SKILL.md", content="x", encoding="text"),
            SkillCompanionFilePayload(path="refs/a.bin", content="!!not-base64!!", encoding="base64"),
        ],
        ids=["path-too-long", "reserved-skill-md", "invalid-base64"],
    )
    def test_invalid_companion_file_returns_400_and_does_not_create(self, owner_user, bad_payload):
        request = self._make_create_request(companion_files=[bad_payload])

        mocks, raised = self._create(request, owner_user, self._make_skill("skill-x", owner_user))

        assert isinstance(raised, ExtendedHTTPException)
        assert raised.code == status.HTTP_400_BAD_REQUEST
        mocks["create"].assert_not_called()
        mocks["delete"].assert_not_called()
        mocks["metric"].send_skill_management_metric.assert_not_called()

    def test_duplicate_companion_paths_return_400_and_do_not_create(self, owner_user):
        request = self._make_create_request(
            companion_files=[self._payload("refs/a.md", "1"), self._payload("refs/a.md", "2")]
        )

        mocks, raised = self._create(request, owner_user, self._make_skill("skill-x", owner_user))

        assert raised.code == status.HTTP_400_BAD_REQUEST
        assert raised.message == "Duplicate companion file path"
        mocks["create"].assert_not_called()

    def test_valid_first_file_then_invalid_second_writes_no_blob(self, owner_user):
        request = self._make_create_request(
            companion_files=[self._payload("refs/ok.md", "ok"), self._payload("a" * 944)]
        )
        file_repo = MagicMock()

        with patch.object(SkillRepository, "get_by_name_author_project", return_value=None):
            with patch.object(SkillRepository, "create") as mock_create:
                with patch("codemie.service.skill_service.FileRepositoryFactory") as mock_factory:
                    mock_factory.get_current_repository.return_value = file_repo
                    with pytest.raises(ExtendedHTTPException):
                        SkillService.create_skill(request, owner_user)

        mock_create.assert_not_called()
        file_repo.write_file.assert_not_called()

    def test_upload_failure_deletes_new_skill_and_reraises_original(self, owner_user):
        request = self._make_create_request(companion_files=[self._payload()])
        boom = RuntimeError("blob storage down")

        mocks, raised = self._create(
            request, owner_user, self._make_skill("skill-up", owner_user), upload={"side_effect": boom}
        )

        assert raised is boom
        mocks["delete"].assert_called_once_with("skill-up")
        mocks["metric"].send_skill_management_metric.assert_not_called()

    def test_update_failure_deletes_new_skill_and_reraises_original(self, owner_user):
        request = self._make_create_request(companion_files=[self._payload()])
        boom = RuntimeError("db update failed")

        mocks, raised = self._create(
            request, owner_user, self._make_skill("skill-upd", owner_user), update={"side_effect": boom}
        )

        assert raised is boom
        mocks["delete"].assert_called_once_with("skill-upd")
        mocks["metric"].send_skill_management_metric.assert_not_called()

    def test_cleanup_failure_is_logged_and_does_not_mask_original_error(self, owner_user):
        request = self._make_create_request(companion_files=[self._payload()])
        boom = RuntimeError("blob storage down")

        mocks, raised = self._create(
            request,
            owner_user,
            self._make_skill("skill-cf", owner_user),
            upload={"side_effect": boom},
            delete={"side_effect": RuntimeError("delete failed")},
        )

        assert raised is boom
        mocks["logger"].error.assert_called_once()
        assert "skill-cf" in mocks["logger"].error.call_args[0][0]

    def test_success_path_does_not_delete_and_sends_metric(self, owner_user):
        request = self._make_create_request(companion_files=[self._payload()])

        mocks, raised = self._create(request, owner_user, self._make_skill("skill-ok", owner_user))

        assert raised is None
        mocks["delete"].assert_not_called()
        mocks["metric"].send_skill_management_metric.assert_called_once()


# =============================================================================
# TestUpdateSkillCompanionFiles
# =============================================================================


class TestUpdateSkillCompanionFiles:
    """Tests for update_skill companion file handling via file repo"""

    def _make_skill(self, skill_id: str, owner_user, companion_files=None):
        from codemie.core.models import CreatedByUser

        return Skill(
            id=skill_id,
            name="existing-skill",
            description="An existing skill description",
            content="content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
            created_by=CreatedByUser(id=owner_user.id, name=owner_user.name, username=owner_user.username),
            created_date=datetime(2026, 1, 1, tzinfo=UTC),
            companion_files=companion_files or [],
        )

    def test_update_with_companion_files_uploads_to_file_repo(self, owner_user):
        skill_id = "skill-upd-001"
        existing = self._make_skill(skill_id, owner_user)
        updated = self._make_skill(
            skill_id,
            owner_user,
            companion_files=[
                {
                    "path": "refs/a.md",
                    "mime_type": "text/markdown",
                    "encoding": "text",
                    "size_bytes": 5,
                    "storage_key": "refs/a.md",
                }
            ],
        )
        request = SkillUpdateRequest(
            companion_files=[SkillCompanionFilePayload(path="refs/a.md", content="hello", encoding="text")]
        )

        mock_file_repo = MagicMock()
        mock_file_repo.write_file.return_value = FileObject(
            name="refs/a.md", mime_type="text/markdown", owner=f"skill-{skill_id}", content=b"hello"
        )

        with patch.object(SkillRepository, "get_by_id", return_value=existing):
            with patch.object(SkillRepository, "update", return_value=updated) as mock_update:
                with patch.object(SkillRepository, "count_assistants_using_skill", return_value=0):
                    with patch("codemie.service.skill_service.FileRepositoryFactory") as mock_factory:
                        mock_factory.get_current_repository.return_value = mock_file_repo
                        SkillService.update_skill(skill_id, request, owner_user)

        mock_file_repo.write_file.assert_called_once()
        update_args = mock_update.call_args[0]
        companion_files = update_args[1]["companion_files"]
        assert (
            companion_files[0]["storage_key"] == f"{companion_files[0]['checksum'][:CONTENT_KEY_HEX_LENGTH]}/refs/a.md"
        )
        assert "content" not in companion_files[0]

    def test_update_does_not_rewrite_files_the_skill_already_stores(self, owner_user):
        skill_id = "skill-upd-003"
        digest = hashlib.sha256(b"hello").hexdigest()
        stored = {
            "path": "refs/a.md",
            "mime_type": "text/markdown",
            "encoding": "text",
            "size_bytes": 5,
            "storage_key": f"{digest[:CONTENT_KEY_HEX_LENGTH]}/refs/a.md",
            "checksum": digest,
        }
        existing = self._make_skill(skill_id, owner_user, companion_files=[stored])
        request = SkillUpdateRequest(
            companion_files=[SkillCompanionFilePayload(path="refs/a.md", content="hello", encoding="text")]
        )
        mock_file_repo = MagicMock()

        with patch.object(SkillRepository, "get_by_id", return_value=existing):
            with patch.object(SkillRepository, "update", return_value=existing) as mock_update:
                with patch.object(SkillRepository, "count_assistants_using_skill", return_value=0):
                    with patch("codemie.service.skill_service.FileRepositoryFactory") as mock_factory:
                        mock_factory.get_current_repository.return_value = mock_file_repo
                        SkillService.update_skill(skill_id, request, owner_user)

        mock_file_repo.write_file.assert_not_called()
        assert mock_update.call_args[0][1]["companion_files"] == [stored]

    def test_update_without_companion_files_skips_file_repo(self, owner_user):
        skill_id = "skill-upd-002"
        existing = self._make_skill(skill_id, owner_user)
        updated = self._make_skill(
            skill_id,
            owner_user,
            companion_files=[
                {
                    "path": "old.md",
                    "mime_type": "text/markdown",
                    "encoding": "text",
                    "size_bytes": 3,
                    "storage_key": "old.md",
                }
            ],
        )
        request = SkillUpdateRequest(description="Updated description for skill")

        mock_file_repo = MagicMock()

        with patch.object(SkillRepository, "get_by_id", return_value=existing):
            with patch.object(SkillRepository, "update", return_value=updated):
                with patch.object(SkillRepository, "count_assistants_using_skill", return_value=0):
                    with patch("codemie.service.skill_service.FileRepositoryFactory") as mock_factory:
                        mock_factory.get_current_repository.return_value = mock_file_repo
                        SkillService.update_skill(skill_id, request, owner_user)

        mock_file_repo.write_file.assert_not_called()


class TestBundleWarningInResponses:
    """The upload-time advisory about files an assistant workspace would skip reaches every skill response."""

    WARNING = "1 file(s) exceed the 100-file limit (a.md). These files will not be available in an assistant workspace."

    def test_get_create_and_update_carry_the_warning(self, mock_repository, owner_user, sample_skill):
        mock_repository.count_assistants_using_skill.return_value = 0
        mock_repository.get_by_name_author_project.return_value = None
        mock_repository.create.return_value = sample_skill
        mock_repository.update.return_value = sample_skill
        create_request = SkillCreateRequest(
            name="new-skill",
            description="New skill description",
            content="New skill content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[SkillCategory.DEVELOPMENT],
        )

        with (
            patch("codemie.service.skill_service.compute_bundle_warning", return_value=self.WARNING),
            patch.object(Skill, "find_by_id", return_value=sample_skill),
            patch.object(SkillRepository, "get_by_id", mock_repository.get_by_id),
            patch.object(SkillRepository, "get_by_name_author_project", mock_repository.get_by_name_author_project),
            patch.object(SkillRepository, "create", mock_repository.create),
            patch.object(SkillRepository, "update", mock_repository.update),
            patch.object(SkillRepository, "count_assistants_using_skill", mock_repository.count_assistants_using_skill),
        ):
            mock_repository.get_by_id.return_value = sample_skill
            fetched = SkillService.get_skill_by_id(sample_skill.id, owner_user)
            created = SkillService.create_skill(create_request, owner_user)
            updated = SkillService.update_skill(
                sample_skill.id, SkillUpdateRequest(description="Updated description"), owner_user
            )

        assert fetched.bundle_warning == self.WARNING
        assert created.bundle_warning == self.WARNING
        assert updated.bundle_warning == self.WARNING

    def test_no_warning_within_the_limits(self, mock_repository, owner_user, sample_skill):
        mock_repository.count_assistants_using_skill.return_value = 0

        with (
            patch.object(Skill, "find_by_id", return_value=sample_skill),
            patch.object(SkillRepository, "count_assistants_using_skill", mock_repository.count_assistants_using_skill),
        ):
            assert SkillService.get_skill_by_id(sample_skill.id, owner_user).bundle_warning is None

    def test_bundle_preview_warns_about_files_over_the_ceiling(self):
        import io
        import zipfile

        from codemie.service.skill_bundle_seed_policy import SeedLimits

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(
                "SKILL.md", "---\nname: my-skill\ndescription: A skill used for the preview test\n---\nbody"
            )
            archive.writestr("a.md", "one")
            archive.writestr("b.md", "two")

        with patch.object(SeedLimits, "current", return_value=SeedLimits(1, 1024, 1024)):
            preview = SkillService.preview_skill_bundle("bundle.zip", buffer.getvalue())

        assert preview.bundle_warning is not None
        assert "1 file(s) exceed the 1-file limit (b.md)" in preview.bundle_warning

    def test_bundle_preview_has_no_warning_within_the_ceiling(self):
        import io
        import zipfile

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(
                "SKILL.md", "---\nname: my-skill\ndescription: A skill used for the preview test\n---\nbody"
            )
            archive.writestr("a.md", "one")

        assert SkillService.preview_skill_bundle("bundle.zip", buffer.getvalue()).bundle_warning is None
