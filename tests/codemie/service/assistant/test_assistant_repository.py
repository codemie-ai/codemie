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

import pytest
from dataclasses import replace
from datetime import datetime
from datetime import timezone as tz
from unittest.mock import MagicMock, patch

from sqlalchemy import and_, true

from codemie.core.ability import Action
from codemie.core.models import CreatedByUser
from codemie.rest_api.models.assistant import Assistant, AssistantListResponse
from codemie.service.assistant.assistant_repository import AssistantRepository, AssistantScope
from codemie.service.assistant.list_access import (
    assistant_access_condition,
    assistant_named_grant_condition,
    default_list_access,
)


@pytest.fixture
def mock_admin_user():
    user = MagicMock()
    user.is_admin = True
    user.project_names = ["DEMO_PROJECT"]
    user.admin_project_names = []
    user.id = "admin_user"
    return user


@pytest.fixture
def mock_user():
    user = MagicMock()
    user.is_admin = False
    user.is_external_user = False
    user.project_names = ["DEMO_PROJECT"]
    user.admin_project_names = []
    user.id = "test_user"
    return user


@pytest.fixture
def mock_external_user():
    user = MagicMock()
    user.is_admin = False
    user.is_external_user = True
    user.project_names = ["DEMO_PROJECT"]
    user.admin_project_names = []
    user.id = "external_user"
    user.user_type = "external"
    return user


@pytest.fixture
def mock_assistant():
    return Assistant(
        id="test_id",
        icon_url="test icon url",
        name="test name",
        description="test description",
        system_prompt="test system prompt",
        system_prompt_history=[],
        project="DEMO_PROJECT",
        toolkits=[],
        shared=True,
        is_react=True,
        is_global=False,
        created_date="2022-01-02T00:00:00.000Z",
        agent_mode="general",
        creator="system",
        update_date="2022-01-02T00:00:00.000Z",
    )


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_visible_to_admin_user(mock_session_class, mock_admin_user, mock_assistant):
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = [mock_assistant]
    mock_session.exec.return_value.one.return_value = 1

    result = AssistantRepository().query(
        user=mock_admin_user,
        scope=AssistantScope.VISIBLE_TO_USER,
        filters={"project": ["DEMO_PROJECT"]},
        page=1,
        per_page=10,
        minimal_response=False,
    )

    assert isinstance(result["data"][0], Assistant)
    assert len(result["data"]) == 1
    assert result["pagination"]["total"] == 1


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_visible_to_user(mock_session_class, mock_user, mock_assistant):
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.side_effect = [[mock_assistant], []]  # page, then grant preload
    mock_session.exec.return_value.one.return_value = 1

    result = AssistantRepository().query(
        user=mock_user,
        scope=AssistantScope.VISIBLE_TO_USER,
        filters={"project": ["DEMO_PROJECT"]},
        page=1,
        per_page=10,
        minimal_response=False,
    )

    assert isinstance(result["data"][0], Assistant)
    assert len(result["data"]) == 1
    assert result["pagination"]["total"] == 1


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_created_by_user(mock_session_class, mock_user, mock_assistant):
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.side_effect = [[mock_assistant], []]  # page, then grant preload
    mock_session.exec.return_value.one.return_value = 1

    result = AssistantRepository().query(
        user=mock_user,
        scope=AssistantScope.CREATED_BY_USER,
        filters={"project": ["DEMO_PROJECT"]},
        page=1,
        per_page=10,
        minimal_response=False,
    )

    assert isinstance(result["data"][0], Assistant)
    assert len(result["data"]) == 1
    assert result["pagination"]["total"] == 1


@pytest.mark.parametrize(
    "marketplace_status,is_verified,marketplace_decision_reason,expected_is_verified",
    [
        # Default state: DRAFT assistants are never verified.
        ("DRAFT", False, None, False),
        # PENDING_REVIEW: non-default status, is_verified remains False (not APPROVED).
        ("PENDING_REVIEW", True, None, False),
        # APPROVED: only state where is_verified=True is preserved.
        ("APPROVED", True, None, True),
        # REJECTED: reason string passes through; is_verified normalized to False.
        ("REJECTED", False, "Some reason", False),
        # Inconsistent DB row: is_verified=True with non-APPROVED status is normalized.
        ("PENDING_REVIEW", True, "Some reason", False),
    ],
)
@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_minimal_response(
    mock_session_class,
    mock_user,
    mock_assistant,
    marketplace_status,
    is_verified,
    marketplace_decision_reason,
    expected_is_verified,
):
    mock_assistant.marketplace_status = marketplace_status
    mock_assistant.is_verified = is_verified
    mock_assistant.marketplace_decision_reason = marketplace_decision_reason

    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.side_effect = [[mock_assistant], []]  # page, then grant preload
    mock_session.exec.return_value.one.return_value = 1

    result = AssistantRepository().query(
        user=mock_user,
        scope=AssistantScope.CREATED_BY_USER,
        filters={"project": ["DEMO_PROJECT"]},
        page=1,
        per_page=10,
        minimal_response=True,
    )

    assert isinstance(result["data"][0], AssistantListResponse)
    assert len(result["data"]) == 1
    assert result["pagination"]["total"] == 1
    # Verify marketplace fields pass through from the source Assistant row.
    row: AssistantListResponse = result["data"][0]
    assert row.marketplace_status == marketplace_status
    assert row.is_verified is expected_is_verified
    assert row.marketplace_decision_reason == marketplace_decision_reason


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_with_search(mock_session_class, mock_user, mock_assistant):
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.side_effect = [[mock_assistant], []]  # page, then grant preload
    mock_session.exec.return_value.one.return_value = 1

    result = AssistantRepository().query(
        user=mock_user,
        scope=AssistantScope.CREATED_BY_USER,
        filters={"project": ["DEMO_PROJECT"], "search": "test search"},
        page=1,
        per_page=10,
        minimal_response=False,
    )

    assert isinstance(result["data"][0], Assistant)
    assert len(result["data"]) == 1
    assert result["pagination"]["total"] == 1


@patch("codemie.service.assistant.assistant_repository.Session")
@patch('codemie.service.assistant.assistant_repository.Assistant', Assistant)
def test_get_users_postgres(mock_session_class, mock_user, mock_assistant):
    # Set up return values for database query
    mock_users = [
        CreatedByUser(id="user1", username="user1", name="User One"),
        CreatedByUser(id="user2", username="user2", name="User Two"),
        CreatedByUser(id="user3", username="user3", name="User Three"),
    ]
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = mock_users
    mock_session.exec.return_value.one.return_value = 3

    # Configure session context manager
    repository = AssistantRepository()
    # Call the method
    users = repository.get_users(mock_user, AssistantScope.VISIBLE_TO_USER)
    # Validate results
    assert len(users) == 3
    assert users == mock_users


# External User Tests
@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_marketplace_external_user_filters_by_project(mock_session_class, mock_external_user):
    """Test that external users only see marketplace assistants from allowed projects"""
    # Create assistants from different projects
    assistant_codemie = Assistant(
        id="codemie_assist",
        name="CodeMie Assistant",
        description="CodeMie test assistant",
        project="codemie",
        is_global=True,
        system_prompt="test",
        toolkits=[],
        creator="system",
    )
    assistant_epm = Assistant(
        id="epm_assist",
        name="EPM Assistant",
        description="EPM test assistant",
        project="your-project",
        is_global=True,
        system_prompt="test",
        toolkits=[],
        creator="system",
    )

    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    # External users should only see codemie and your-project assistants
    mock_session.exec.return_value.all.return_value = [assistant_codemie, assistant_epm]
    mock_session.exec.return_value.one.return_value = 2

    result = AssistantRepository().query(user=mock_external_user, scope=AssistantScope.MARKETPLACE, page=0, per_page=10)

    assert len(result["data"]) == 2
    assert result["pagination"]["total"] == 2
    # Verify the query was constructed to filter by project
    assert mock_session.exec.called


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_all_scope_external_user_filters_by_project(mock_session_class, mock_external_user):
    """Test that external users with scope=all only see allowed marketplace assistants"""
    assistant_codemie = Assistant(
        id="codemie_assist",
        name="CodeMie Assistant",
        description="CodeMie test assistant",
        project="codemie",
        is_global=True,
        system_prompt="test",
        toolkits=[],
        creator="system",
    )

    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = [assistant_codemie]
    mock_session.exec.return_value.one.return_value = 1

    result = AssistantRepository().query(user=mock_external_user, scope=AssistantScope.ALL, page=0, per_page=10)

    assert len(result["data"]) == 1
    assert result["pagination"]["total"] == 1


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_visible_to_user_external_user_filters_by_project(mock_session_class, mock_external_user):
    """Test that external users with visible_to_user scope only see allowed marketplace assistants"""
    assistant_codemie = Assistant(
        id="codemie_assist",
        name="CodeMie Assistant",
        description="CodeMie test assistant",
        project="codemie",
        is_global=True,
        system_prompt="test",
        toolkits=[],
        creator="system",
    )

    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = [assistant_codemie]
    mock_session.exec.return_value.one.return_value = 1

    result = AssistantRepository().query(
        user=mock_external_user, scope=AssistantScope.VISIBLE_TO_USER, page=0, per_page=10
    )

    assert len(result["data"]) == 1
    assert result["pagination"]["total"] == 1


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_marketplace_internal_user_sees_all_projects(mock_session_class, mock_user):
    """Test that internal users see all marketplace assistants regardless of project"""
    assistant_codemie = Assistant(
        id="codemie_assist",
        name="CodeMie Assistant",
        description="CodeMie test assistant",
        project="codemie",
        is_global=True,
        system_prompt="test",
        toolkits=[],
        creator="system",
    )
    assistant_other = Assistant(
        id="other_assist",
        name="Other Assistant",
        description="Other test assistant",
        project="other-project",
        is_global=True,
        system_prompt="test",
        toolkits=[],
        creator="system",
    )

    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    # Internal users should see all marketplace assistants
    mock_session.exec.return_value.all.side_effect = [
        [assistant_codemie, assistant_other],
        [],
    ]  # page, then grant preload
    mock_session.exec.return_value.one.return_value = 2

    result = AssistantRepository().query(user=mock_user, scope=AssistantScope.MARKETPLACE, page=0, per_page=10)

    assert len(result["data"]) == 2
    assert result["pagination"]["total"] == 2


@patch("codemie.service.assistant.assistant_repository.Session")
def test_external_user_cannot_see_non_global_assistants(mock_session_class, mock_external_user):
    """Test that external users cannot see non-global assistants even in their project"""
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    # External users should not see any non-global assistants
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    result = AssistantRepository().query(
        user=mock_external_user, scope=AssistantScope.VISIBLE_TO_USER, page=0, per_page=10
    )

    assert len(result["data"]) == 0
    assert result["pagination"]["total"] == 0


@patch("codemie.service.assistant.assistant_repository.Session")
def test_update_clone_count_issues_atomic_derive_update(mock_session_class):
    """CR-001: clone_count must be recomputed via a single UPDATE that derives the
    count from assistant_clone_event, not a separate fetch-then-overwrite, so
    concurrent clone requests can't race and drop each other's increments."""
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session

    AssistantRepository.update_clone_count("assistant-1")

    mock_session.execute.assert_called_once()
    mock_session.commit.assert_called_once()
    executed_statement = mock_session.execute.call_args.args[0]
    compiled_sql = str(executed_statement)
    assert "assistants" in compiled_sql.lower()
    assert "assistant_clone_event" in compiled_sql.lower()


class TestEnrichSystemPromptHistory:
    """Tests for the enrich_system_prompt_history method"""

    @pytest.fixture
    def mock_assistant_with_id(self):
        """Create a mock assistant with ID and version_count"""
        assistant = MagicMock(spec=Assistant)
        assistant.id = "test-assistant-id"
        assistant.system_prompt = "Current system prompt"
        assistant.version_count = 5
        return assistant

    @pytest.fixture
    def mock_assistant_without_id(self):
        """Create a mock assistant without ID"""
        assistant = MagicMock(spec=Assistant)
        assistant.id = None
        assistant.system_prompt = "Current system prompt"
        return assistant

    def test_enrich_system_prompt_history_no_assistant_id(self, mock_assistant_without_id):
        """Test that method returns early if assistant has no ID"""
        result = AssistantRepository.enrich_system_prompt_history(mock_assistant_without_id)

        assert result == mock_assistant_without_id

    @patch('codemie.rest_api.models.assistant.AssistantConfiguration')
    def test_enrich_system_prompt_history_no_configs(self, mock_config_class, mock_assistant_with_id):
        """Test with no version configurations"""
        mock_config_class.get_version_history.return_value = []

        result = AssistantRepository.enrich_system_prompt_history(mock_assistant_with_id)

        assert result.system_prompt_history == []
        mock_config_class.get_version_history.assert_called_once_with(
            assistant_id="test-assistant-id", page=0, per_page=1000
        )

    @patch('codemie.rest_api.models.assistant.AssistantConfiguration')
    def test_enrich_system_prompt_history_all_same_prompts(self, mock_config_class, mock_assistant_with_id):
        """Test when all versions have the same system_prompt - should return empty history"""
        # Create mock configs with the same system_prompt
        mock_configs = [
            MagicMock(
                version_number=5,
                system_prompt="Current system prompt",
                created_date=datetime(2024, 1, 5, tzinfo=tz.utc),
                created_by=CreatedByUser(id="user1", username="user1", name="User One"),
            ),
            MagicMock(
                version_number=4,
                system_prompt="Current system prompt",
                created_date=datetime(2024, 1, 4, tzinfo=tz.utc),
                created_by=CreatedByUser(id="user2", username="user2", name="User Two"),
            ),
            MagicMock(
                version_number=3,
                system_prompt="Current system prompt",
                created_date=datetime(2024, 1, 3, tzinfo=tz.utc),
                created_by=CreatedByUser(id="user3", username="user3", name="User Three"),
            ),
        ]
        mock_config_class.get_version_history.return_value = mock_configs

        result = AssistantRepository.enrich_system_prompt_history(mock_assistant_with_id)

        # Should return empty history since all prompts are the same
        assert result.system_prompt_history == []

    @patch('codemie.rest_api.models.assistant.AssistantConfiguration')
    def test_enrich_system_prompt_history_with_changes(self, mock_config_class, mock_assistant_with_id):
        """Test with system_prompt changes - should only include changed versions"""
        # Create mock configs with different system_prompts
        mock_configs = [
            MagicMock(
                version_number=5,  # Current version - should be skipped
                system_prompt="Current system prompt",
                created_date=datetime(2024, 1, 5, tzinfo=tz.utc),
                created_by=CreatedByUser(id="user1", username="user1", name="User One"),
            ),
            MagicMock(
                version_number=4,  # Same as current - should be skipped
                system_prompt="Current system prompt",
                created_date=datetime(2024, 1, 4, tzinfo=tz.utc),
                created_by=CreatedByUser(id="user2", username="user2", name="User Two"),
            ),
            MagicMock(
                version_number=3,  # Different - should be included
                system_prompt="Previous system prompt",
                created_date=datetime(2024, 1, 3, tzinfo=tz.utc),
                created_by=CreatedByUser(id="user3", username="user3", name="User Three"),
            ),
            MagicMock(
                version_number=2,  # Same as v3 - should be skipped
                system_prompt="Previous system prompt",
                created_date=datetime(2024, 1, 2, tzinfo=tz.utc),
                created_by=CreatedByUser(id="user4", username="user4", name="User Four"),
            ),
            MagicMock(
                version_number=1,  # Different - should be included
                system_prompt="Original system prompt",
                created_date=datetime(2024, 1, 1, tzinfo=tz.utc),
                created_by=CreatedByUser(id="user5", username="user5", name="User Five"),
            ),
        ]
        mock_config_class.get_version_history.return_value = mock_configs

        result = AssistantRepository.enrich_system_prompt_history(mock_assistant_with_id)

        # Should only include versions 3 and 1 (where prompts changed)
        assert len(result.system_prompt_history) == 2
        assert result.system_prompt_history[0].system_prompt == "Previous system prompt"
        assert result.system_prompt_history[0].created_by.name == "User Three"
        assert result.system_prompt_history[1].system_prompt == "Original system prompt"
        assert result.system_prompt_history[1].created_by.name == "User Five"

    @patch('codemie.rest_api.models.assistant.AssistantConfiguration')
    def test_enrich_system_prompt_history_skips_current_version(self, mock_config_class, mock_assistant_with_id):
        """Test that current version is always skipped"""
        mock_configs = [
            MagicMock(
                version_number=5,  # Current version - should be skipped
                system_prompt="Different prompt",  # Even if different, should be skipped
                created_date=datetime(2024, 1, 5, tzinfo=tz.utc),
                created_by=CreatedByUser(id="user1", username="user1", name="User One"),
            ),
        ]
        mock_config_class.get_version_history.return_value = mock_configs

        result = AssistantRepository.enrich_system_prompt_history(mock_assistant_with_id)

        # Current version should always be skipped
        assert result.system_prompt_history == []

    @patch('codemie.configs.logger.logger')
    @patch('codemie.rest_api.models.assistant.AssistantConfiguration')
    def test_enrich_system_prompt_history_error_handling(self, mock_config_class, mock_logger, mock_assistant_with_id):
        """Test error handling when get_version_history fails"""
        mock_config_class.get_version_history.side_effect = Exception("Database error")

        result = AssistantRepository.enrich_system_prompt_history(mock_assistant_with_id)

        # Should handle error gracefully and return the assistant
        assert result == mock_assistant_with_id
        mock_logger.warning.assert_called_once()
        assert "Failed to enrich system_prompt_history" in str(mock_logger.warning.call_args)

    @patch('codemie.rest_api.models.assistant.AssistantConfiguration')
    def test_enrich_system_prompt_history_preserves_metadata(self, mock_config_class, mock_assistant_with_id):
        """Test that created_by and date are preserved correctly"""
        mock_configs = [
            MagicMock(
                version_number=5,
                system_prompt="Current system prompt",
                created_date=datetime(2024, 1, 5, tzinfo=tz.utc),
                created_by=CreatedByUser(id="user1", username="user1", name="User One"),
            ),
            MagicMock(
                version_number=4,
                system_prompt="Old prompt",
                created_date=datetime(2024, 1, 4, 10, 30, 0, tzinfo=tz.utc),
                created_by=CreatedByUser(id="user2", username="john.doe", name="John Doe"),
            ),
        ]
        mock_config_class.get_version_history.return_value = mock_configs

        result = AssistantRepository.enrich_system_prompt_history(mock_assistant_with_id)

        assert len(result.system_prompt_history) == 1
        history_entry = result.system_prompt_history[0]
        assert history_entry.system_prompt == "Old prompt"
        assert history_entry.date == datetime(2024, 1, 4, 10, 30, 0, tzinfo=tz.utc)
        assert history_entry.created_by.id == "user2"
        assert history_entry.created_by.username == "john.doe"
        assert history_entry.created_by.name == "John Doe"


class TestProjectWithMarketplaceQuery:
    """Tests for PROJECT_WITH_MARKETPLACE scope - verifies filter logic"""

    @pytest.fixture
    def repository(self):
        return AssistantRepository()

    @pytest.mark.parametrize(
        "is_external,native_access,expected_has_project_filter",
        [
            pytest.param(False, False, False, id="internal user"),
            pytest.param(True, False, True, id="external user on the legacy access"),
            pytest.param(True, True, False, id="external user on a native access"),
        ],
    )
    @patch('codemie.service.assistant.list_access.config')
    def test_marketplace_condition_comes_from_the_limit_of_the_access(
        self, mock_config, repository, is_external, native_access, expected_has_project_filter
    ):
        """Verify that the marketplace condition takes its project limit from access.marketplace_limit"""
        mock_config.EXTERNAL_USER_ALLOWED_PROJECTS = ["codemie"]

        user = MagicMock()
        user.is_admin = False
        user.is_external_user = is_external
        user.project_names = ["APP1"]
        user.admin_project_names = []
        user.id = "user123"
        access = default_list_access(user)
        if native_access:
            access = replace(access, marketplace_limit=true())

        condition = repository._get_marketplace_condition(access)
        condition_str = str(condition).lower()

        # All users should have is_global check
        assert "is_global" in condition_str

        has_project_filter = " in(" in condition_str or " in " in condition_str
        assert has_project_filter == expected_has_project_filter

    def test_marketplace_condition_is_the_limit_of_the_access_and_the_global_flag(self, repository):
        sentinel = Assistant.name == "limit-term"
        access = replace(
            default_list_access(MagicMock(is_admin=True, is_external_user=False)), marketplace_limit=sentinel
        )

        condition = repository._get_marketplace_condition(access)

        assert str(condition) == str(and_(Assistant.is_global == true(), sentinel))

    @pytest.mark.parametrize(
        "is_admin,project,has_user_guard",
        [
            (True, None, False),  # Admin without project: sees all non-global
            (True, "PROJECT1", False),  # Admin with project: sees all non-global (no restrictions)
            (False, "PROJECT1", True),  # Regular user with project: project filter + user guard
            (False, None, True),  # Regular user without project: user guard applies
        ],
    )
    def test_default_access_carries_the_user_guard(self, repository, is_admin, project, has_user_guard):
        """Verify the default access applies user guard (shared/admin/created_by) for non-admins"""
        user = MagicMock()
        user.is_admin = is_admin
        user.is_external_user = False
        user.project_names = ["APP1"]
        user.admin_project_names = ["APP2"]
        user.id = "user123"
        access = default_list_access(user)

        scope_str = str(repository._project_with_marketplace_condition(user, {"project": project}, access)).lower()
        access_str = str(access.arms[0]).lower()

        assert "is_global" in scope_str
        assert "shared" not in scope_str

        # Check for user guard (shared AND applications OR applications_admin OR created_by)
        # User guard is present if we see visibility checks like "shared" or complex OR conditions
        has_guard = "shared" in access_str and " or " in access_str
        assert has_guard == has_user_guard

    @pytest.mark.parametrize(
        "is_admin",
        [False, True],
    )
    @pytest.mark.parametrize(
        "project,expected_term",
        [
            ("TARGET_PROJECT", "assistants.project = 'TARGET_PROJECT'"),
            (["TARGET_PROJECT", "SECOND_PROJECT"], "assistants.project IN ('TARGET_PROJECT', 'SECOND_PROJECT')"),
        ],
    )
    def test_non_global_with_project_includes_project_filter(self, repository, is_admin, project, expected_term):
        """Verify that the project, a string or a list, is in the non-global part of the scope for every user"""
        from sqlalchemy.dialects import postgresql

        user = MagicMock()
        user.is_admin = is_admin
        user.is_external_user = False
        user.project_names = ["APP1"]
        user.admin_project_names = ["APP2"]
        user.id = "user123"

        condition = repository._project_with_marketplace_condition(
            user, {"project": project}, default_list_access(user)
        )
        condition_str = str(condition.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))

        non_global_part = condition_str.split(" OR ", 1)[0]
        assert "is_global = false" in non_global_part
        assert expected_term in non_global_part

    @patch("codemie.service.assistant.assistant_repository.Session")
    def test_project_with_marketplace_combines_global_and_non_global(self, mock_session_class, repository, mock_user):
        """PROJECT_WITH_MARKETPLACE should return both project and marketplace assistants"""
        non_global = Assistant(
            id="ng1",
            name="Project",
            description="Non-global",
            project="DEMO",
            is_global=False,
            shared=True,
            system_prompt="test",
            toolkits=[],
            creator="user",
        )
        global_assist = Assistant(
            id="g1",
            name="Global",
            description="Global",
            project="OTHER",
            is_global=True,
            system_prompt="test",
            toolkits=[],
            creator="system",
        )

        mock_session = MagicMock()
        mock_session_class.return_value.__enter__.return_value = mock_session
        mock_session.exec.return_value.all.side_effect = [[non_global, global_assist], []]  # page, then grant preload
        mock_session.exec.return_value.one.return_value = 2

        result = repository.query(
            user=mock_user,
            scope=AssistantScope.PROJECT_WITH_MARKETPLACE,
            filters={"project": "DEMO"},
            page=1,
            per_page=10,
        )

        assert len(result["data"]) == 2
        assert any(a.is_global for a in result["data"])
        assert any(not a.is_global for a in result["data"])

    @patch("codemie.service.assistant.assistant_repository.Session")
    def test_project_filter_ignored_for_global_assistants(self, mock_session_class, repository, mock_user):
        """Global assistants should be returned regardless of project filter"""
        global_other_project = Assistant(
            id="g1",
            name="Global Other",
            description="Global from other",
            project="OTHER_PROJECT",
            is_global=True,
            system_prompt="test",
            toolkits=[],
            creator="system",
        )

        mock_session = MagicMock()
        mock_session_class.return_value.__enter__.return_value = mock_session
        mock_session.exec.return_value.all.side_effect = [[global_other_project], []]  # page, then grant preload
        mock_session.exec.return_value.one.return_value = 1

        result = repository.query(
            user=mock_user,
            scope=AssistantScope.PROJECT_WITH_MARKETPLACE,
            filters={"project": "DEMO_PROJECT"},  # Different project
            page=1,
            per_page=10,
        )

        # Global assistant from OTHER_PROJECT should still be returned
        assert len(result["data"]) == 1
        assert result["data"][0].is_global is True

    @patch("codemie.service.assistant.assistant_repository.Session")
    def test_project_with_marketplace_without_filters_queries_as_with_empty_filters(
        self, mock_session_class, repository, mock_user
    ):
        mock_session = MagicMock()
        mock_session_class.return_value.__enter__.return_value = mock_session
        mock_session.exec.return_value.all.return_value = []
        mock_session.exec.return_value.one.return_value = 0

        repository.query(user=mock_user, scope=AssistantScope.PROJECT_WITH_MARKETPLACE)
        without_filters = [str(call.args[0]) for call in mock_session.exec.call_args_list]
        mock_session.exec.reset_mock()
        repository.query(user=mock_user, scope=AssistantScope.PROJECT_WITH_MARKETPLACE, filters={})

        assert [str(call.args[0]) for call in mock_session.exec.call_args_list] == without_filters

    def test_build_query_handles_search_filter_for_both_types(self, repository, mock_user):
        """Search filter should be applied to both global and non-global assistants"""
        filters = {"project": "DEMO", "search": "test"}

        condition = repository._project_with_marketplace_condition(mock_user, filters, default_list_access(mock_user))
        whereclause_str = str(condition).lower()

        # Query should have OR condition combining both types
        assert " or " in whereclause_str
        # Should reference the name field (search filter)
        assert "name" in whereclause_str and "like" in whereclause_str

    def test_build_query_search_filter_matches_description_field(self, repository, mock_user):
        """EPMCDME-13980: search filter must match against description, not only name.

        Bug: the project_with_marketplace condition used AssistantNameFilter, which searches
        only the name column. Description-matching assistants were entirely excluded from
        the PROJECT_WITH_MARKETPLACE scope search results.
        """
        filters = {"project": "DEMO", "search": "test"}

        condition = repository._project_with_marketplace_condition(mock_user, filters, default_list_access(mock_user))
        whereclause_str = str(condition).lower()

        # Description field must appear in the WHERE clause (as a LIKE search)
        assert "description" in whereclause_str, f"description column must be searched, got: {whereclause_str}"


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_marketplace_sorts_by_clone_count_after_unique_users_count(mock_session_class, mock_user):
    """MARKETPLACE scope should sort by unique_users_count first, clone_count second."""
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    AssistantRepository().query(user=mock_user, scope=AssistantScope.MARKETPLACE, page=0, per_page=10)

    # First exec call builds the count query, second runs the paginated/sorted query
    executed_query = mock_session.exec.call_args_list[-1][0][0]
    order_by_str = str(executed_query).lower()

    unique_users_pos = order_by_str.index("unique_users_count")
    clone_count_pos = order_by_str.index("clone_count")
    assert unique_users_pos < clone_count_pos, "clone_count must sort after unique_users_count"


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_project_with_marketplace_sorts_by_clone_count_after_unique_users_count(mock_session_class, mock_user):
    """PROJECT_WITH_MARKETPLACE scope should sort by unique_users_count first, clone_count second."""
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    AssistantRepository().query(
        user=mock_user,
        scope=AssistantScope.PROJECT_WITH_MARKETPLACE,
        filters={"project": "DEMO_PROJECT"},
        page=0,
        per_page=10,
    )

    executed_query = mock_session.exec.call_args_list[-1][0][0]
    order_by_str = str(executed_query).lower()

    unique_users_pos = order_by_str.index("unique_users_count")
    clone_count_pos = order_by_str.index("clone_count")
    assert unique_users_pos < clone_count_pos, "clone_count must sort after unique_users_count"


def test_filter_includes_per_user_grant_path():
    """The access condition for a regular user includes a permissions subquery."""
    user = MagicMock()
    user.is_admin = False
    user.is_external_user = False
    user.project_names = []
    user.admin_project_names = []
    user.id = "user-99"

    condition = assistant_access_condition(user)
    sql_str = str(condition).lower()

    assert "permissions" in sql_str
    assert "resource_type" in sql_str


def test_default_access_path_term_is_the_per_user_grant():
    """The default access's path term is the named-grant permissions subquery."""
    user = MagicMock()
    user.is_admin = False
    user.is_external_user = False
    user.project_names = []
    user.admin_project_names = []
    user.id = "user-99"

    access = default_list_access(user)
    sql_str = str(access.path_term).lower()

    assert "permissions" in sql_str
    assert "resource_type" in sql_str
    assert str(access.path_term) == str(assistant_named_grant_condition(user))
    assert str(access.arms[0]) == str(assistant_access_condition(user))


def test_external_user_predicates_skip_named_grants(mock_external_user):
    """External users get no named-grant subquery in either list/count predicate (a8)."""
    assert "permissions" not in str(assistant_access_condition(mock_external_user)).lower()
    assert "permissions" not in str(assistant_named_grant_condition(mock_external_user)).lower()
    access = default_list_access(mock_external_user)
    assert "permissions" not in str(access.arms[0]).lower()
    assert "permissions" not in str(access.path_term).lower()


@patch("codemie.service.assistant.assistant_share_service.Session")
@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_preloads_grants_in_one_permission_query(mock_session_class, share_session, mock_user):
    """A page of N assistants reads the user's grants once, through Ability's lazy load; granted rows get READ (a9)."""
    from codemie.core.ability import Action, PreloadedGrants
    from codemie.rest_api.models.permission import ResourceType

    page = []
    for i in range(3):
        asst = Assistant(
            id=f"asst-{i}",
            name="n",
            description="d",
            system_prompt="p",
            system_prompt_history=[],
            project="OTHER",
            toolkits=[],
            shared=False,
            is_react=True,
            is_global=False,
            created_date="2022-01-02T00:00:00.000Z",
            agent_mode="general",
            creator="someone-else",
            update_date="2022-01-02T00:00:00.000Z",
        )
        page.append(asst)

    def _exec(stmt, **kwargs):
        result = MagicMock()
        result.one.return_value = 3
        result.all.return_value = page
        return result

    mock_session = MagicMock()
    mock_session.exec.side_effect = _exec
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_user.is_admin_or_maintainer = False
    mock_user.is_external_user = False
    granted = PreloadedGrants("Assistant", {"asst-0": Action.READ, "asst-2": Action.READ})

    with (
        patch("codemie.rest_api.models.assistant.Session") as model_session,
        patch("codemie.service.permission.named_grant_service.preload", return_value=granted) as preload,
    ):
        result = AssistantRepository().query(user=mock_user, scope=AssistantScope.VISIBLE_TO_USER)

    preload.assert_called_once()
    assert preload.call_args.args[1] is ResourceType.ASSISTANT
    # All of the user's assistant grants in one statement, not narrowed by the page and not once per row.
    assert len(preload.call_args.args) == 3
    model_session.assert_not_called()
    abilities = {a.id: a.user_abilities for a in result["data"]}
    assert Action.READ in abilities["asst-0"]
    assert abilities["asst-1"] == []
    assert Action.READ in abilities["asst-2"]


class TestPersonalProjectShowsNamedGrants:
    """Assistants shared by name show under the recipient's personal project (named after their email)."""

    EMAIL = "recipient@example.com"

    @pytest.fixture
    def user(self):
        user = MagicMock()
        user.is_admin = False
        user.is_external_user = False
        user.email = self.EMAIL
        user.project_names = [self.EMAIL, "DEMO_PROJECT"]
        user.admin_project_names = []
        user.id = "recipient-id"
        return user

    @staticmethod
    def _grant_subqueries(clause) -> int:
        return str(clause).lower().count("from permissions")

    @staticmethod
    def _personal_part(user, filters):
        return AssistantRepository()._personal_project_grant_condition(user, filters, default_list_access(user))

    @staticmethod
    def _marketplace_clause(user, filters):
        access = default_list_access(user)
        return and_(AssistantRepository()._project_with_marketplace_condition(user, filters, access), access.arms[0])

    @staticmethod
    def _visible_query_sql(mock_session_class, user, filters) -> str:
        statements = []
        mock_session = MagicMock()

        def _exec(stmt, **kwargs):
            statements.append(stmt)
            result = MagicMock()
            result.one.return_value = 0
            result.all.return_value = []
            return result

        mock_session.exec.side_effect = _exec
        mock_session_class.return_value.__enter__.return_value = mock_session
        AssistantRepository().query(user=user, scope=AssistantScope.VISIBLE_TO_USER, filters=filters)
        return statements[0]  # the count query wraps the full filtered select

    @pytest.mark.parametrize("project", [EMAIL, [EMAIL, "DEMO_PROJECT"]])
    def test_project_with_marketplace_adds_grant_branch_for_personal_project(self, user, project):
        personal = self._marketplace_clause(user, {"project": project})
        other = self._marketplace_clause(user, {"project": "DEMO_PROJECT"})

        assert self._grant_subqueries(personal) == self._grant_subqueries(other) + 1

    def test_project_with_marketplace_grant_branch_keeps_other_filters(self, user):
        filters = {"created_by": "Owner Name"}
        personal = self._marketplace_clause(user, {**filters, "project": self.EMAIL})
        other = self._marketplace_clause(user, {**filters, "project": "DEMO_PROJECT"})

        # The personal-grant branch applies the created_by filter too, but not the project filter
        def created_by_filters(query):
            return str(query).count("(assistants.created_by ->>")

        def project_terms(query):
            return str(query).count("assistants.project = ")

        assert created_by_filters(personal) == created_by_filters(other) + 1
        assert project_terms(personal) == project_terms(other)

    @patch("codemie.service.assistant.assistant_repository.Session")
    def test_visible_to_user_relaxes_only_personal_project_filter(self, mock_session_class, user):
        personal = self._visible_query_sql(mock_session_class, user, {"project": self.EMAIL})
        other = self._visible_query_sql(mock_session_class, user, {"project": "DEMO_PROJECT"})

        assert self._grant_subqueries(personal) == self._grant_subqueries(other) + 1

    @patch("codemie.service.assistant.assistant_repository.Session")
    def test_external_user_gets_no_grant_branch(self, mock_session_class, user):
        user.is_external_user = True

        assert self._grant_subqueries(self._marketplace_clause(user, {"project": self.EMAIL})) == 0
        assert self._grant_subqueries(self._visible_query_sql(mock_session_class, user, {"project": self.EMAIL})) == 0

    def test_no_grant_branch_without_email(self, user):
        user.email = ""
        assert self._personal_part(user, {"project": ""}) is None

    MIXED_CASE_EMAIL = "Recipient@Example.com"

    @pytest.mark.parametrize("project", [EMAIL, EMAIL.upper(), [EMAIL, "DEMO_PROJECT"]])
    def test_mixed_case_email_adds_grant_branch_in_marketplace_variant(self, user, project):
        user.email = self.MIXED_CASE_EMAIL
        personal = self._marketplace_clause(user, {"project": project})
        other = self._marketplace_clause(user, {"project": "DEMO_PROJECT"})

        assert self._grant_subqueries(personal) == self._grant_subqueries(other) + 1

    @pytest.mark.parametrize("project", [EMAIL, EMAIL.upper(), [EMAIL, "DEMO_PROJECT"]])
    @patch("codemie.service.assistant.assistant_repository.Session")
    def test_mixed_case_email_adds_grant_branch_in_visible_variant(self, mock_session_class, user, project):
        user.email = self.MIXED_CASE_EMAIL
        personal = self._visible_query_sql(mock_session_class, user, {"project": project})
        other = self._visible_query_sql(mock_session_class, user, {"project": "DEMO_PROJECT"})

        assert self._grant_subqueries(personal) == self._grant_subqueries(other) + 1

    @patch("codemie.service.assistant.assistant_repository.Session")
    def test_personal_project_assistants_still_listed_with_mixed_case(self, mock_session_class, user):
        user.email = self.MIXED_CASE_EMAIL
        personal = self._marketplace_clause(user, {"project": self.EMAIL})
        other = self._marketplace_clause(user, {"project": "DEMO_PROJECT"})

        def project_terms(query):
            return str(query).count("assistants.project = ")

        assert project_terms(personal) >= project_terms(other)
        visible = self._visible_query_sql(mock_session_class, user, {"project": self.EMAIL})
        assert "assistants.project in" in str(visible).lower()

    @pytest.mark.parametrize(
        "project",
        [
            "other@example.com",
            "OTHER@example.com",
            "Other@Example.COM",
            ["other@example.com", "OTHER@EXAMPLE.COM"],
        ],
    )
    @patch("codemie.service.assistant.assistant_repository.Session")
    def test_other_users_personal_project_adds_no_grant_in_any_casing(self, mock_session_class, user, project):
        user.email = self.MIXED_CASE_EMAIL
        other = self._marketplace_clause(user, {"project": "DEMO_PROJECT"})
        marketplace = self._marketplace_clause(user, {"project": project})
        visible_other = self._visible_query_sql(mock_session_class, user, {"project": "DEMO_PROJECT"})
        visible = self._visible_query_sql(mock_session_class, user, {"project": project})

        assert self._grant_subqueries(marketplace) == self._grant_subqueries(other)
        assert self._grant_subqueries(visible) == self._grant_subqueries(visible_other)

    @pytest.mark.parametrize("project", [5, {"a": 1}, [5], [5, {"a": 1}], ["DEMO_PROJECT", 7], None, 0, ""])
    def test_non_text_project_filter_adds_no_grant_and_raises_nothing(self, user, project):
        assert self._personal_part(user, {"project": project}) is None

    @pytest.mark.parametrize("filters", [{}, None])
    def test_missing_project_key_adds_no_grant(self, user, filters):
        assert self._personal_part(user, filters) is None

    def test_mixed_list_matching_str_still_grants(self, user):
        condition = self._personal_part(user, {"project": ["RECIPIENT@example.com", 5, {"a": 1}]})

        assert condition is not None
        assert self._grant_subqueries(condition) == 1

    @pytest.mark.parametrize("project", [5, [5]])
    @patch("codemie.service.assistant.assistant_repository.Session")
    def test_non_text_filter_does_not_break_list_variants(self, mock_session_class, user, project):
        other = self._marketplace_clause(user, {"project": "DEMO_PROJECT"})
        marketplace = self._marketplace_clause(user, {"project": project})
        visible_other = self._visible_query_sql(mock_session_class, user, {"project": "DEMO_PROJECT"})
        visible = self._visible_query_sql(mock_session_class, user, {"project": project})

        assert self._grant_subqueries(marketplace) == self._grant_subqueries(other)
        assert self._grant_subqueries(visible) == self._grant_subqueries(visible_other)


def test_admin_path_unchanged():
    """Admin access stays simple (no permissions subquery needed) around a plain is_global = false scope."""
    user = MagicMock()
    user.is_admin = True
    user.project_names = []
    user.admin_project_names = []
    user.id = "admin-1"

    repo = AssistantRepository()
    access = default_list_access(user)
    scope_str = str(repo._scope_condition(user, AssistantScope.VISIBLE_TO_USER, access)).lower()

    # Admin path: just a simple is_global = false check
    assert scope_str == "assistants.is_global = false"
    assert str(access.arms[0]) == "true"
    assert str(assistant_access_condition(user)) == "true"


class TestUpdatePrunesMsTeamsOnProjectMove:
    """AssistantRepository.update must prune a moved assistant from ms_teams settings rows
    outside its new project — unless it's a marketplace assistant (is_global=True), since
    marketplace assistants are allowed in assistant_ids regardless of project."""

    @patch("codemie.rest_api.models.settings.Settings.prune_ms_teams_assistant_id")
    def test_prunes_on_project_move(self, mock_prune):
        assistant = MagicMock()
        assistant.id = "assistant-1"
        assistant.project = "old-proj"
        assistant.is_global = False

        def _update_assistant(request, user):
            assistant.project = "new-proj"

        assistant.update_assistant.side_effect = _update_assistant
        mock_prune.return_value = 1

        AssistantRepository.update(assistant, MagicMock(), MagicMock())

        mock_prune.assert_called_once_with("assistant-1", keep_project_name="new-proj")

    @patch("codemie.rest_api.models.settings.Settings.prune_ms_teams_assistant_id")
    def test_does_not_prune_marketplace_assistant_on_project_move(self, mock_prune):
        assistant = MagicMock()
        assistant.id = "assistant-1"
        assistant.project = "old-proj"
        assistant.is_global = True

        def _update_assistant(request, user):
            assistant.project = "new-proj"

        assistant.update_assistant.side_effect = _update_assistant

        AssistantRepository.update(assistant, MagicMock(), MagicMock())

        mock_prune.assert_not_called()

    @patch("codemie.rest_api.models.settings.Settings.prune_ms_teams_assistant_id")
    def test_no_prune_when_project_unchanged(self, mock_prune):
        assistant = MagicMock()
        assistant.id = "assistant-1"
        assistant.project = "proj1"
        assistant.is_global = False
        assistant.update_assistant.side_effect = lambda request, user: None

        AssistantRepository.update(assistant, MagicMock(), MagicMock())

        mock_prune.assert_not_called()


def test_assistant_filter_config_has_integration_type():
    from codemie.service.filter.filter_services import AssistantFilter
    from codemie.service.filter.compose_filter_functions import compose_credential_type_filter

    config = AssistantFilter.FILTER_CONFIG["integration_type"]
    assert config["field_name"] == "toolkits"
    assert config["filter_compose_func"] is compose_credential_type_filter


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_applies_integration_type_filter(mock_session_class, mock_user):
    """AssistantRepository.query() applies the integration_type filter via AssistantFilter."""
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    AssistantRepository().query(
        user=mock_user,
        scope=AssistantScope.VISIBLE_TO_USER,
        filters={"integration_type": "AzureDevOps"},
    )

    executed_queries = [str(c.args[0]) for c in mock_session.exec.call_args_list]
    assert any("EXISTS" in q and "jsonb_array_elements" in q for q in executed_queries)


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_integration_type_git_matches_by_toolkit_name_not_settings(mock_session_class, mock_user):
    """Regression test: an assistant with a Git toolkit using auto_credentials_lookup
    (toolkits[].settings == null, the common case — see the reported bug) must still be
    reachable via integration_type=Git. The generated SQL must match toolkits[].toolkit
    directly rather than the nested settings.credential_type path, which stays null for
    auto-lookup toolkits."""
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    AssistantRepository().query(
        user=mock_user,
        scope=AssistantScope.VISIBLE_TO_USER,
        filters={"integration_type": "Git"},
    )

    from sqlalchemy.dialects import postgresql

    executed_queries = [
        str(c.args[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        for c in mock_session.exec.call_args_list
    ]
    query_str = next(q for q in executed_queries if "toolkits" in q and "EXISTS" in q)
    assert "'toolkit'" in query_str
    assert "'Git'" in query_str


@patch("codemie.service.assistant.assistant_repository.Session")
def test_marketplace_scope_applies_integration_type_filter(mock_session_class, mock_user):
    """PROJECT_WITH_MARKETPLACE scope must still honor integration_type, unlike the
    other AssistantFilter keys it silently drops today."""
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = []
    mock_session.exec.return_value.one.return_value = 0

    AssistantRepository().query(
        user=mock_user,
        scope=AssistantScope.PROJECT_WITH_MARKETPLACE,
        filters={"project": "proj-1", "integration_type": "AzureDevOps"},
    )

    executed_queries = [str(c.args[0]) for c in mock_session.exec.call_args_list]
    assert any("EXISTS" in q and "jsonb_array_elements" in q for q in executed_queries)


def _page_rows(*assistants):
    return [(assistant, frozenset({"view"})) for assistant in assistants]


class _RecordingReader:
    def __init__(self, abilities):
        self.abilities = abilities
        self.rows = None

    def user_abilities(self, rows):
        self.rows = list(rows)
        return [list(self.abilities) for _ in rows]

    def verbs(self, rows):
        raise AssertionError("the assistant list reads user abilities only")


def _verbs_access(user, reader, events=None):
    from contextlib import contextmanager

    from sqlalchemy import column

    @contextmanager
    def hook(session):
        events.append("enter")
        yield
        events.append("exit")

    base = default_list_access(user)
    return replace(
        base,
        verbs=column("page_verbs"),
        operations=column("page_operations"),
        fields=column("page_fields"),
        page_reader=reader,
        hook=hook if events is not None else base.hook,
    )


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_builds_no_ability_when_the_access_has_a_page_reader(mock_session_class, mock_user, mock_assistant):
    from codemie.core.ability import Ability

    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = _page_rows(mock_assistant)
    mock_session.exec.return_value.one.return_value = 1
    reader = _RecordingReader(["read"])

    with patch.object(Ability, "__init__", autospec=True, side_effect=Ability.__init__) as built:
        AssistantRepository().query(
            user=mock_user, scope=AssistantScope.VISIBLE_TO_USER, access=_verbs_access(mock_user, reader)
        )

    built.assert_not_called()


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_gives_the_page_reader_one_row_for_each_assistant_with_its_verbs(
    mock_session_class, mock_user, mock_assistant
):
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = _page_rows(mock_assistant)
    mock_session.exec.return_value.one.return_value = 1
    reader = _RecordingReader(["read", "write"])
    result = AssistantRepository().query(
        user=mock_user, scope=AssistantScope.VISIBLE_TO_USER, access=_verbs_access(mock_user, reader)
    )

    assert [(row.item, row.verbs, row.operations, row.fields) for row in reader.rows] == [
        (mock_assistant, frozenset({"view"}), None, None)
    ]
    assert result["data"][0].user_abilities == [Action.READ, Action.WRITE]
    assert not hasattr(result["data"][0], "acs_verbs")


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_page_statement_selects_the_verbs_column_only(mock_session_class, mock_user, mock_assistant):
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = _page_rows(mock_assistant)
    mock_session.exec.return_value.one.return_value = 1

    AssistantRepository().query(
        user=mock_user,
        scope=AssistantScope.VISIBLE_TO_USER,
        access=_verbs_access(mock_user, _RecordingReader([])),
    )

    page_sql = str(mock_session.exec.call_args_list[-1].args[0])
    assert "page_verbs" in page_sql
    assert "page_operations" not in page_sql
    assert "page_fields" not in page_sql


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_runs_the_count_and_the_page_each_inside_the_hook(mock_session_class, mock_user, mock_assistant):
    events = []
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session

    def execute(statement, **kwargs):
        events.append("statement")
        result = MagicMock()
        result.one.return_value = 1
        result.all.return_value = _page_rows(mock_assistant)
        return result

    mock_session.exec.side_effect = execute

    AssistantRepository().query(
        user=mock_user,
        scope=AssistantScope.VISIBLE_TO_USER,
        access=_verbs_access(mock_user, _RecordingReader([]), events),
    )

    assert events == ["enter", "statement", "exit", "enter", "statement", "exit"]


@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_runs_the_count_and_the_page_inside_the_hook_of_the_default_access(
    mock_session_class, mock_user, mock_assistant
):
    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = [mock_assistant]
    mock_session.exec.return_value.one.return_value = 1
    entered = []

    from contextlib import contextmanager

    @contextmanager
    def hook(session):
        entered.append(session)
        yield

    with patch("codemie.service.assistant.assistant_repository.default_list_access") as build:
        build.return_value = replace(default_list_access(mock_user), hook=hook)
        AssistantRepository().query(user=mock_user, scope=AssistantScope.VISIBLE_TO_USER)

    assert entered == [mock_session, mock_session]


@pytest.mark.parametrize("scope", [AssistantScope.VISIBLE_TO_USER, AssistantScope.TEMPLATES])
@patch("codemie.service.assistant.assistant_repository.Session")
def test_query_with_no_access_gives_the_abilities_of_one_ability_built_by_the_reader(
    mock_session_class, scope, mock_user, mock_assistant
):
    from codemie.core.ability import Ability

    mock_session = MagicMock()
    mock_session_class.return_value.__enter__.return_value = mock_session
    mock_session.exec.return_value.all.return_value = [mock_assistant, mock_assistant.model_copy(update={"id": "b"})]
    mock_session.exec.return_value.one.return_value = 2
    expected = Ability(mock_user)

    with patch("codemie.service.assistant.list_access.Ability", wraps=Ability) as built:
        result = AssistantRepository().query(user=mock_user, scope=scope)

    assert built.call_count == 1
    assert [item.user_abilities for item in result["data"]] == [expected.list(item) for item in result["data"]]
