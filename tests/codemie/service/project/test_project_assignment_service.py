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

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest


from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import Application
from codemie.repository.user_repository import UserRepository
from codemie.rest_api.models.user_management import UserDB, UserProject
from codemie.service.activity.activity_models import UserManagementEvent
from codemie.service.budget.budget_enums import AllocationMode, SyncStatus
from codemie.service.budget.budget_models import Budget, ProjectBudgetAssignment, ProjectMemberBudgetAssignment
from codemie.service.project.project_assignment_service import ProjectAssignmentService, project_assignment_service


class TestProjectAssignmentServiceValidation:
    """Test suite for ProjectAssignmentService - user_id format validation"""

    def test_validate_user_id_valid_uuid(self):
        """Test that _validate_user_id_format accepts valid UUID"""
        # Arrange
        valid_uuid = str(uuid4())

        # Act & Assert
        # Should not raise exception
        ProjectAssignmentService._validate_user_id_format(valid_uuid)

    @patch("codemie.configs.config.config.ENV", "production")
    def test_validate_user_id_accepts_non_uuid(self):
        """Test that _validate_user_id_format accepts a non-UUID id, such as a remapped user id"""
        # Act & Assert
        ProjectAssignmentService._validate_user_id_format("autotest-remap-adc036d3ea7e")

    @pytest.mark.parametrize("blank_user_id", ["", "   "])
    @patch("codemie.configs.config.config.ENV", "production")
    def test_validate_user_id_rejects_blank(self, blank_user_id):
        """Test that _validate_user_id_format rejects empty or blank ids"""
        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            ProjectAssignmentService._validate_user_id_format(blank_user_id)

        assert exc_info.value.code == 400
        assert "Invalid user_id format" in exc_info.value.message
        assert "must not be empty" in exc_info.value.details


class TestRejectIfCreator:
    """Test suite for ProjectAssignmentService._reject_if_creator"""

    @patch("codemie.service.project.project_assignment_service.user_repository")
    def test_raises_400_when_creator_is_sole_target(self, mock_user_repo):
        """Test raises 400 when the only target user is the project creator"""
        creator_id = str(uuid4())
        creator_username = "project-creator"
        project = Application(id=str(uuid4()), name="team-project", project_type="team", created_by=creator_id)
        mock_user_repo.get_by_id.return_value = UserDB(
            id=creator_id, email="creator@example.com", username=creator_username
        )

        with pytest.raises(ExtendedHTTPException) as exc_info:
            ProjectAssignmentService._reject_if_creator(MagicMock(), project, [creator_id], "team-project")

        assert exc_info.value.code == 400
        assert "Cannot remove the project creator" in exc_info.value.message
        assert creator_username in exc_info.value.details
        assert "must always remain a member" in exc_info.value.help

    @patch("codemie.service.project.project_assignment_service.user_repository")
    def test_raises_400_when_creator_among_multiple_ids(self, mock_user_repo):
        """Test raises 400 when creator is one of multiple user_ids"""
        creator_id = str(uuid4())
        other_id = str(uuid4())
        creator_username = "project-creator"
        project = Application(id=str(uuid4()), name="team-project", project_type="team", created_by=creator_id)
        mock_user_repo.get_by_id.return_value = UserDB(
            id=creator_id, email="creator@example.com", username=creator_username
        )

        with pytest.raises(ExtendedHTTPException) as exc_info:
            ProjectAssignmentService._reject_if_creator(MagicMock(), project, [other_id, creator_id], "team-project")

        assert exc_info.value.code == 400
        assert creator_username in exc_info.value.details

    def test_passes_when_creator_not_in_list(self):
        """Test no exception raised when creator is not among the target user_ids"""
        creator_id = str(uuid4())
        project = Application(id=str(uuid4()), name="team-project", project_type="team", created_by=creator_id)

        # Should not raise — get_by_id is never called when creator is not in the list
        ProjectAssignmentService._reject_if_creator(MagicMock(), project, [str(uuid4()), str(uuid4())], "team-project")


class TestProjectAssignmentServiceSingleAssignment:
    """Test suite for ProjectAssignmentService - single user assignment"""

    @patch("codemie.service.project.project_assignment_service.activity_event_repository")
    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    @patch("codemie.service.project.project_assignment_service.logger")
    def test_assign_user_success_emits_project_actor_snapshot(
        self, mock_logger, mock_user_project_repo, mock_user_repo, mock_activity_repo
    ):
        """Test that assign_user_to_project emits project_name/actor snapshot on the activity event"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id = str(uuid4())
        project_name = "team-project"
        requesting_user_id = str(uuid4())
        actor = MagicMock(id=requesting_user_id, is_admin=False, email="actor@example.com")
        actor.name = "Actor Name"

        mock_user_repo.get_active_by_id.return_value = UserDB(id=user_id, email="user@example.com", username="user")
        mock_user_project_repo.get_by_user_and_project.return_value = None

        # Act
        ProjectAssignmentService.assign_user_to_project(
            session=mock_session,
            project=project,
            user_id=user_id,
            project_name=project_name,
            is_project_admin=True,
            actor=actor,
            action="POST /v1/projects/team-project/users/user-123",
        )

        # Assert
        event = mock_activity_repo.insert.call_args[0][0]
        assert event.project_name == project_name == event.attributes["project_name"]
        assert event.actor_email == actor.email
        assert event.actor_display_name == actor.name
        assert event.attributes == {"project_name": project_name, "is_project_admin": True}
        assert event.entity_label == "user"

    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    @patch("codemie.service.project.project_assignment_service.logger")
    def test_assign_user_success(self, mock_logger, mock_user_project_repo, mock_user_repo):
        """Test successful user assignment to project"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id = str(uuid4())
        project_name = "team-project"
        requesting_user_id = str(uuid4())
        actor = MagicMock(id=requesting_user_id, is_admin=False, email="actor@example.com")
        actor.name = "Actor Name"

        mock_user_repo.get_active_by_id.return_value = UserDB(id=user_id, email="user@example.com", username="user")
        mock_user_project_repo.get_by_user_and_project.return_value = None

        # Act
        result = ProjectAssignmentService.assign_user_to_project(
            session=mock_session,
            project=project,
            user_id=user_id,
            project_name=project_name,
            is_project_admin=True,
            actor=actor,
            action="POST /v1/projects/team-project/users/user-123",
        )

        # Assert
        assert result["message"] == "User assigned to project successfully"
        assert result["user_id"] == user_id
        assert result["project_name"] == project_name
        assert result["is_project_admin"] is True
        mock_user_project_repo.add_project.assert_called_once_with(
            session=mock_session, user_id=user_id, project_name=project_name, is_project_admin=True
        )
        mock_logger.info.assert_called_once()

    def test_assign_user_personal_project_rejected(self):
        """Test that assignment to personal project is rejected (FR-5.1: Hidden as 404)"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="user1-personal", project_type="personal")
        user_id = str(uuid4())
        requesting_user_id = str(uuid4())

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            ProjectAssignmentService.assign_user_to_project(
                session=mock_session,
                project=project,
                user_id=user_id,
                project_name="user1-personal",
                is_project_admin=False,
                actor=MagicMock(
                    id=requesting_user_id,
                    is_admin=False,
                    is_maintainer=False,
                    is_admin_or_maintainer=False,
                ),
                action="POST /v1/projects/user1-personal/users/user-123",
            )

        assert exc_info.value.code == 404

    @patch("codemie.service.project.project_assignment_service.user_repository")
    def test_assign_user_not_found(self, mock_user_repo):
        """Test assignment fails when target user does not exist (FR-5.1: 404)"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id = str(uuid4())

        mock_user_repo.get_active_by_id.return_value = None
        mock_user_repo.get_by_id.return_value = None

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            ProjectAssignmentService.assign_user_to_project(
                session=mock_session,
                project=project,
                user_id=user_id,
                project_name="team-project",
                is_project_admin=False,
                actor=MagicMock(id=str(uuid4()), is_admin=False),
                action="POST /v1/projects/team-project/users/user-123",
            )

        assert exc_info.value.code == 404
        assert "User not found" in exc_info.value.message
        assert user_id in exc_info.value.details

    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    def test_assign_user_already_assigned(self, mock_user_project_repo, mock_user_repo):
        """Test assignment fails when user is already assigned to project (FR-5.1: 409)"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id = str(uuid4())

        mock_user_repo.get_by_id.return_value = UserDB(id=user_id, email="user@example.com", username="user")
        mock_user_project_repo.get_by_user_and_project.return_value = UserProject(
            user_id=user_id, project_name="team-project", is_project_admin=False
        )

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            ProjectAssignmentService.assign_user_to_project(
                session=mock_session,
                project=project,
                user_id=user_id,
                project_name="team-project",
                is_project_admin=False,
                actor=MagicMock(id=str(uuid4()), is_admin=False),
                action="POST /v1/projects/team-project/users/user-123",
            )

        assert exc_info.value.code == 409
        assert "already assigned" in exc_info.value.message
        assert "PUT endpoint" in exc_info.value.help


class TestProjectAssignmentServiceRoleUpdate:
    """Test suite for ProjectAssignmentService - role update"""

    @patch("codemie.service.project.project_assignment_service.activity_event_repository")
    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    @patch("codemie.service.project.project_assignment_service.logger")
    def test_update_role_success_emits_project_actor_snapshot(
        self, mock_logger, mock_user_project_repo, mock_user_repo, mock_activity_repo
    ):
        """Test that update_user_project_role emits project_name/actor snapshot on the activity event"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id = str(uuid4())
        project_name = "team-project"
        requesting_user_id = str(uuid4())
        actor = MagicMock(id=requesting_user_id, is_admin=False, email="actor2@example.com")
        actor.name = "Actor Two"

        mock_user_repo.get_active_by_id.return_value = UserDB(id=user_id, email="user@example.com", username="user")
        existing_membership = UserProject(user_id=user_id, project_name=project_name, is_project_admin=False)
        mock_user_project_repo.get_by_user_and_project.return_value = existing_membership

        # Act
        ProjectAssignmentService.update_user_project_role(
            session=mock_session,
            project=project,
            user_id=user_id,
            project_name=project_name,
            is_project_admin=True,
            actor=actor,
            action="PUT /v1/projects/team-project/users/user-123",
        )

        # Assert
        event = mock_activity_repo.insert.call_args[0][0]
        assert event.project_name == project_name == event.attributes["project_name"]
        assert event.actor_email == actor.email
        assert event.actor_display_name == actor.name
        assert event.attributes == {"project_name": project_name, "is_project_admin": True}
        assert event.entity_label == "user"

    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    @patch("codemie.service.project.project_assignment_service.logger")
    def test_update_role_success(self, mock_logger, mock_user_project_repo, mock_user_repo):
        """Test successful role update for project member"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id = str(uuid4())
        project_name = "team-project"
        requesting_user_id = str(uuid4())
        actor = MagicMock(id=requesting_user_id, is_admin=False, email="actor@example.com")
        actor.name = "Actor Name"

        mock_user_repo.get_active_by_id.return_value = UserDB(id=user_id, email="user@example.com", username="user")
        existing_membership = UserProject(user_id=user_id, project_name=project_name, is_project_admin=False)
        mock_user_project_repo.get_by_user_and_project.return_value = existing_membership

        # Act
        result = ProjectAssignmentService.update_user_project_role(
            session=mock_session,
            project=project,
            user_id=user_id,
            project_name=project_name,
            is_project_admin=True,
            actor=actor,
            action="PUT /v1/projects/team-project/users/user-123",
        )

        # Assert
        assert result["message"] == "User role updated successfully"
        assert result["user_id"] == user_id
        assert result["project_name"] == project_name
        assert result["is_project_admin"] is True
        mock_user_project_repo.update_admin_status.assert_called_once_with(mock_session, user_id, project_name, True)
        mock_logger.info.assert_called_once()

    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    def test_update_role_not_assigned(self, mock_user_project_repo, mock_user_repo):
        """Test role update fails when user is not assigned to project (FR-5.1: 404)"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id = str(uuid4())

        mock_user_repo.get_active_by_id.return_value = UserDB(id=user_id, email="user@example.com", username="user")
        mock_user_project_repo.get_by_user_and_project.return_value = None

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            ProjectAssignmentService.update_user_project_role(
                session=mock_session,
                project=project,
                user_id=user_id,
                project_name="team-project",
                is_project_admin=True,
                actor=MagicMock(id=str(uuid4()), is_admin=False),
                action="PUT /v1/projects/team-project/users/user-123",
            )

        assert exc_info.value.code == 404
        assert "not assigned" in exc_info.value.message
        assert "POST endpoint" in exc_info.value.help

    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    def test_update_role_deactivated_user(self, mock_user_project_repo, mock_user_repo):
        """Role update fails with 409 when the target user is deactivated"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id = str(uuid4())

        mock_user_repo.get_active_by_id.return_value = None
        mock_user_repo.get_by_id.return_value = MagicMock(is_active=False)

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            ProjectAssignmentService.update_user_project_role(
                session=mock_session,
                project=project,
                user_id=user_id,
                project_name="team-project",
                is_project_admin=True,
                actor=MagicMock(id=str(uuid4()), is_admin=False),
                action="PUT /v1/projects/team-project/users/user-123",
            )

        assert exc_info.value.code == 409
        assert exc_info.value.message == "User is deactivated"
        mock_user_project_repo.update_admin_status.assert_not_called()


class TestProjectAssignmentServiceBulkAssign:
    """Test suite for ProjectAssignmentService - bulk assignment"""

    @patch("codemie.service.project.project_assignment_service.activity_event_repository")
    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    @patch("codemie.service.project.project_assignment_service.logger")
    def test_bulk_assign_success_new_users(
        self, mock_logger, mock_user_project_repo, mock_user_repo, mock_activity_repo
    ):
        """Test successful bulk assignment of new users (FR-5.2: all-or-nothing)"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id1 = str(uuid4())
        user_id2 = str(uuid4())
        users = [
            {"user_id": user_id1, "is_project_admin": True},
            {"user_id": user_id2, "is_project_admin": False},
        ]

        actor = MagicMock(id=str(uuid4()), is_admin=False, email="actor@example.com")
        actor.name = "Actor Name"

        mock_user_repo.get_existing_user_ids.return_value = {user_id1, user_id2}
        mock_user_repo.get_display_labels.return_value = {user_id1: "First User", user_id2: "second"}
        mock_user_project_repo.get_by_users_and_project.return_value = {}

        # Act
        results = ProjectAssignmentService.bulk_assign_users_to_project(
            session=mock_session,
            project=project,
            users=users,
            project_name="team-project",
            actor=actor,
            action="POST /v1/projects/team-project/users/bulk",
        )

        # Assert
        assert len(results) == 2
        assert results[0]["action"] == "assigned"
        assert results[1]["action"] == "assigned"
        assert mock_session.add.call_count == 2
        mock_session.flush.assert_called_once()
        mock_logger.info.assert_called_once()
        # Deactivated users must not be assignable
        mock_user_repo.get_existing_user_ids.assert_called_once_with(
            mock_session, [user_id1, user_id2], active_only=True
        )

    @patch("codemie.service.project.project_assignment_service.activity_event_repository")
    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    @patch("codemie.service.project.project_assignment_service.logger")
    def test_bulk_assign_upsert_existing(self, mock_logger, mock_user_project_repo, mock_user_repo, mock_activity_repo):
        """Test bulk assign with mix of new and existing users (upsert behavior)"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id1 = str(uuid4())
        user_id2 = str(uuid4())
        users = [
            {"user_id": user_id1, "is_project_admin": True},
            {"user_id": user_id2, "is_project_admin": False},
        ]
        actor = MagicMock(id=str(uuid4()), is_admin=False, email="actor3@example.com")
        actor.name = "Actor Three"

        mock_user_repo.get_existing_user_ids.return_value = {user_id1, user_id2}
        mock_user_repo.get_display_labels.return_value = {user_id1: "First User", user_id2: "second"}
        existing_membership = UserProject(user_id=user_id1, project_name="team-project", is_project_admin=False)
        mock_user_project_repo.get_by_users_and_project.return_value = {user_id1: existing_membership}

        # Act
        results = ProjectAssignmentService.bulk_assign_users_to_project(
            session=mock_session,
            project=project,
            users=users,
            project_name="team-project",
            actor=actor,
            action="POST /v1/projects/team-project/users/bulk",
        )

        # Assert
        assert len(results) == 2
        assert results[0]["action"] == "updated"  # user_id1 was existing
        assert results[1]["action"] == "assigned"  # user_id2 is new
        assert results[0]["is_project_admin"] is True  # Updated to True
        mock_session.flush.assert_called_once()
        mock_logger.info.assert_called_once()

        assert mock_activity_repo.insert.call_count == 2
        for call in mock_activity_repo.insert.call_args_list:
            event = call[0][0]
            assert event.project_name == "team-project" == event.attributes["project_name"]
            assert event.actor_email == actor.email
            assert event.actor_display_name == actor.name
            assert set(event.attributes.keys()) == {"project_name", "is_project_admin"}
            assert event.entity_label == {user_id1: "First User", user_id2: "second"}[event.entity_id]

    @patch("codemie.service.project.project_assignment_service.user_repository")
    def test_bulk_assign_duplicate_ids(self, mock_user_repo):
        """Test bulk assign fails with duplicate user_ids in request (FR-5.2: 400)"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        duplicate_id = str(uuid4())
        users = [
            {"user_id": duplicate_id, "is_project_admin": True},
            {"user_id": duplicate_id, "is_project_admin": False},
        ]

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            ProjectAssignmentService.bulk_assign_users_to_project(
                session=mock_session,
                project=project,
                users=users,
                project_name="team-project",
                actor=MagicMock(id=str(uuid4()), is_admin=False),
                action="POST /v1/projects/team-project/users/bulk",
            )

        assert exc_info.value.code == 400
        assert "Duplicate user IDs" in exc_info.value.message
        assert duplicate_id in exc_info.value.details

    @staticmethod
    def _bulk_call(session, user_ids):
        actor = MagicMock(id=str(uuid4()), is_admin=False, email="actor@example.com")
        actor.name = "Actor Name"
        return ProjectAssignmentService.bulk_assign_users_to_project(
            session=session,
            project=MagicMock(),
            users=[{"user_id": uid, "is_project_admin": False} for uid in user_ids],
            project_name="team-project",
            actor=actor,
            action="POST /v1/projects/team-project/users/bulk",
        )

    @patch("codemie.service.user.user_failures.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_repository")
    def test_bulk_assign_users_not_found(self, mock_user_repo, mock_failures_repo):
        """404 lists every missing user with reason not_found (message unchanged)."""
        user_id1 = str(uuid4())
        missing = sorted([str(uuid4()), str(uuid4())])
        mock_user_repo.get_existing_user_ids.return_value = {user_id1}
        mock_failures_repo.get_inactive_users.return_value = {}

        with pytest.raises(ExtendedHTTPException) as exc_info:
            self._bulk_call(MagicMock(), [user_id1, *reversed(missing)])

        assert exc_info.value.code == 404
        assert exc_info.value.message == "One or more users not found"
        assert exc_info.value.details == f"Users not found: {missing}"
        assert exc_info.value.failures == [{"user_id": uid, "reason": "not_found", "label": None} for uid in missing]

    @patch("codemie.service.user.user_failures.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_repository")
    def test_bulk_assign_names_deactivated_users(self, mock_user_repo, mock_failures_repo):
        """409 lists every deactivated user with reason deactivated (message unchanged)."""
        user_id = str(uuid4())
        mock_user_repo.get_existing_user_ids.return_value = set()
        mock_failures_repo.get_inactive_users.return_value = {user_id: ("Alice", "alice@example.com")}

        with pytest.raises(ExtendedHTTPException) as exc_info:
            self._bulk_call(MagicMock(), [user_id])

        assert exc_info.value.code == 409
        assert exc_info.value.message == "Users are deactivated: alice@example.com"
        assert exc_info.value.details == "Deactivated users: ['alice@example.com']"
        assert exc_info.value.failures == [{"user_id": user_id, "reason": "deactivated", "label": "Alice"}]

    @patch("codemie.service.project.project_assignment_service.activity_event_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    @patch("codemie.service.user.user_failures.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_repository")
    def test_bulk_assign_both_failure_classes_reported_with_no_changes(
        self, mock_user_repo, mock_failures_repo, mock_user_project_repo, mock_activity_repo
    ):
        """AC3: deactivated and missing users together are all listed and nothing is written."""
        active_id, deactivated_id, missing_id = "00000000-0000-0000-0000-000000000001", str(uuid4()), str(uuid4())
        mock_user_repo.get_existing_user_ids.return_value = {active_id}
        mock_failures_repo.get_inactive_users.return_value = {deactivated_id: (None, "gone@example.com")}
        session = MagicMock()

        with pytest.raises(ExtendedHTTPException) as exc_info:
            self._bulk_call(session, [active_id, deactivated_id, missing_id])

        assert exc_info.value.code == 409
        assert exc_info.value.message == "Users are deactivated: gone@example.com"
        assert exc_info.value.details == "Deactivated users: ['gone@example.com']"
        failures = exc_info.value.failures
        assert failures == sorted(failures, key=lambda f: f["user_id"])
        assert {(f["user_id"], f["reason"]) for f in failures} == {
            (deactivated_id, "deactivated"),
            (missing_id, "not_found"),
        }
        session.add.assert_not_called()
        session.flush.assert_not_called()
        mock_user_project_repo.get_by_users_and_project.assert_not_called()
        mock_activity_repo.insert.assert_not_called()

    @patch("codemie.service.project.project_assignment_service.activity_event_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    @patch("codemie.service.user.user_failures.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_repository")
    def test_bulk_assign_success_unchanged_and_skips_failure_lookup(
        self, mock_user_repo, mock_failures_repo, mock_user_project_repo, mock_activity_repo
    ):
        """AC5: a fully successful bulk add keeps its response and effects, and never classifies failures."""
        u1, u2 = str(uuid4()), str(uuid4())
        mock_user_repo.get_existing_user_ids.return_value = {u1, u2}
        mock_user_repo.get_display_labels.return_value = {u1: "One", u2: "Two"}
        mock_user_project_repo.get_by_users_and_project.return_value = {}
        session = MagicMock()

        results = self._bulk_call(session, [u1, u2])

        assert [(r["user_id"], r["action"], r["is_project_admin"]) for r in results] == [
            (u1, "assigned", False),
            (u2, "assigned", False),
        ]
        assert session.add.call_count == 2
        session.flush.assert_called_once()
        assert mock_activity_repo.insert.call_count == 2
        mock_failures_repo.get_inactive_users.assert_not_called()

    @patch("codemie.service.project.project_assignment_service.user_repository", new_callable=UserRepository)
    def test_bulk_assign_409_message_characterization(self, _real_repo):
        """Pins the exact 409 message: sorted, email else id (real repository over a faked session)."""
        ids = [f"00000000-0000-0000-0000-00000000000{n}" for n in range(1, 5)]
        active_id, no_email_id, zed_id, alpha_id = ids
        missing_id = str(uuid4())
        session = MagicMock()
        session.exec.side_effect = [
            MagicMock(all=MagicMock(return_value=[active_id])),
            MagicMock(
                all=MagicMock(
                    return_value=[
                        (zed_id, None, "zed@example.com"),
                        (no_email_id, None, None),
                        (alpha_id, "Alpha", "alpha@example.com"),
                    ]
                )
            ),
        ]

        with pytest.raises(ExtendedHTTPException) as exc_info:
            self._bulk_call(session, [*ids, missing_id])

        assert exc_info.value.code == 409
        assert exc_info.value.message == f"Users are deactivated: {no_email_id}, alpha@example.com, zed@example.com"


_SVC = "codemie.service.project.project_assignment_service"
_DEFAULTS = "codemie.service.project.default_project_assignment"


def _bulk_rows(rows):
    """Fake set_default that mimics the swap: target on, every other row of that user off."""

    def _set_default(session, user_id, project_name):
        target = None
        for row in rows:
            if row.user_id != user_id:
                continue
            if row.project_name == project_name:
                row.is_default = True
                target = row
            else:
                row.is_default = False
        return target

    return _set_default


class _BulkDefaultBase:
    """Wires patched repositories and a row store for the set_as_default flow."""

    @pytest.fixture
    def env(self):
        with (
            patch(f"{_SVC}.activity_event_repository") as activity,
            patch(f"{_DEFAULTS}.activity_event_repository", activity),
            patch(f"{_SVC}.user_repository") as user_repo,
            patch(f"{_SVC}.user_project_repository") as up_repo,
            patch(f"{_DEFAULTS}.user_project_repository", up_repo),
            patch(f"{_SVC}.logger"),
        ):
            session = MagicMock()
            rows: list[UserProject] = []
            up_repo.set_default.side_effect = _bulk_rows(rows)

            def _add(obj):
                if isinstance(obj, UserProject) and obj not in rows:
                    rows.append(obj)

            session.add.side_effect = _add
            yield MagicMock(session=session, rows=rows, up_repo=up_repo, user_repo=user_repo, activity=activity)

    @staticmethod
    def _call(env, users, existing=None, set_as_default=True, project=None):
        ids = {u["user_id"] for u in users}
        env.user_repo.get_existing_user_ids.return_value = ids
        env.user_repo.get_display_labels.return_value = {}
        env.up_repo.get_by_users_and_project.return_value = existing or {}
        kwargs = {"set_as_default": set_as_default} if set_as_default is not None else {}
        actor = MagicMock(id=str(uuid4()), is_admin=True, email="actor@example.com")
        actor.name = "Actor Name"
        return ProjectAssignmentService.bulk_assign_users_to_project(
            session=env.session,
            project=project or Application(id=str(uuid4()), name="team-project", project_type="team"),
            users=users,
            project_name="team-project",
            actor=actor,
            action="POST /v1/projects/team-project/assignments",
            **kwargs,
        )


class TestBulkAssignSetAsDefault(_BulkDefaultBase):
    def test_new_users_get_requested_role_and_default(self, env):
        u1, u2 = str(uuid4()), str(uuid4())
        results = self._call(
            env, [{"user_id": u1, "is_project_admin": True}, {"user_id": u2, "is_project_admin": False}]
        )

        by_user = {r.user_id: r for r in env.rows}
        assert by_user[u1].is_project_admin is True and by_user[u2].is_project_admin is False
        assert all(r.is_default for r in env.rows)
        assert [(r["action"], r["is_default"]) for r in results] == [("assigned", True)] * 2

    def test_existing_member_role_not_mutated(self, env):
        u1 = str(uuid4())
        member = UserProject(user_id=u1, project_name="team-project", is_project_admin=False)
        env.rows.append(member)

        results = self._call(env, [{"user_id": u1, "is_project_admin": True}], existing={u1: member})

        assert member.is_project_admin is False
        assert member.is_default is True
        assert len(env.rows) == 1
        assert results == [{"user_id": u1, "action": "updated", "is_project_admin": False, "is_default": True}]
        events = [c.args[0].event_type for c in env.activity.insert.call_args_list]
        assert UserManagementEvent.USER_PROJECT_ROLE_UPDATED not in events

    def test_previous_default_row_is_swapped_off(self, env):
        u1 = str(uuid4())
        old = UserProject(user_id=u1, project_name="other", is_default=True)
        env.rows.append(old)

        self._call(env, [{"user_id": u1, "is_project_admin": False}])

        new = next(r for r in env.rows if r.project_name == "team-project")
        assert old.is_default is False and new.is_default is True
        assert sum(r.is_default for r in env.rows if r.user_id == u1) == 1

    def test_idempotent_repeat(self, env):
        u1 = str(uuid4())
        member = UserProject(user_id=u1, project_name="team-project", is_project_admin=False, is_default=True)
        env.rows.append(member)

        results = self._call(env, [{"user_id": u1, "is_project_admin": False}], existing={u1: member})

        assert len(env.rows) == 1 and member.is_default is True
        assert results[0]["action"] == "updated" and results[0]["is_default"] is True

    def test_mixed_batch(self, env):
        new_id, existing_id, default_id = (str(uuid4()) for _ in range(3))
        existing = UserProject(user_id=existing_id, project_name="team-project", is_project_admin=True)
        already = UserProject(user_id=default_id, project_name="team-project", is_default=True)
        env.rows.extend([existing, already])
        users = [
            {"user_id": new_id, "is_project_admin": False},
            {"user_id": existing_id, "is_project_admin": False},
            {"user_id": default_id, "is_project_admin": True},
        ]

        results = self._call(env, users, existing={existing_id: existing, default_id: already})

        assert [r["action"] for r in results] == ["assigned", "updated", "updated"]
        assert [r["is_project_admin"] for r in results] == [False, True, False]
        assert all(r["is_default"] for r in results)

    def test_results_in_request_order_set_default_sorted(self, env):
        users = [{"user_id": f"00000000-0000-0000-0000-00000000000{n}", "is_project_admin": False} for n in (3, 1, 2)]

        results = self._call(env, users)

        assert [r["user_id"] for r in results] == [u["user_id"] for u in users]
        assert [c.args[1] for c in env.up_repo.set_default.call_args_list] == sorted(u["user_id"] for u in users)

    def test_flag_off_parity(self, env):
        u1, u2 = str(uuid4()), str(uuid4())
        member = UserProject(user_id=u1, project_name="team-project", is_project_admin=False)
        env.rows.append(member)

        results = self._call(
            env,
            [{"user_id": u1, "is_project_admin": True}, {"user_id": u2, "is_project_admin": False}],
            existing={u1: member},
            set_as_default=False,
        )

        env.up_repo.set_default.assert_not_called()
        assert member.is_project_admin is True
        assert next(r for r in env.rows if r.user_id == u2).is_default is False
        assert [r["is_default"] for r in results] == [False, False]

    def test_default_argument_is_flag_off(self, env):
        self._call(env, [{"user_id": str(uuid4()), "is_project_admin": False}], set_as_default=None)
        env.up_repo.set_default.assert_not_called()

    @pytest.mark.parametrize("flag", [True, False])
    def test_validation_failure_has_no_side_effects(self, env, flag):
        dup = str(uuid4())
        users = [{"user_id": dup, "is_project_admin": False}] * 2
        with pytest.raises(ExtendedHTTPException) as e:
            self._call(env, users, set_as_default=flag)
        assert e.value.code == 400
        self._assert_untouched(env)

    def test_user_not_found_has_no_side_effects(self, env):
        u1 = str(uuid4())
        env.user_repo.get_existing_user_ids.return_value = set()
        with pytest.raises(ExtendedHTTPException) as e:
            ProjectAssignmentService.bulk_assign_users_to_project(
                session=env.session,
                project=Application(id=str(uuid4()), name="team-project", project_type="team"),
                users=[{"user_id": u1, "is_project_admin": False}],
                project_name="team-project",
                actor=MagicMock(id=str(uuid4()), is_admin=True),
                action="POST x",
                set_as_default=True,
            )
        assert e.value.code == 404
        self._assert_untouched(env)

    @pytest.mark.parametrize("flag", [True, False])
    def test_personal_project_rejected(self, env, flag):
        personal = Application(id=str(uuid4()), name="u@example.com", project_type="personal")
        with pytest.raises(ExtendedHTTPException):
            self._call(
                env, [{"user_id": str(uuid4()), "is_project_admin": False}], set_as_default=flag, project=personal
            )
        self._assert_untouched(env)

    @staticmethod
    def _assert_untouched(env):
        env.up_repo.set_default.assert_not_called()
        env.session.add.assert_not_called()


class TestBulkAssignSetAsDefaultFailures(_BulkDefaultBase):
    @staticmethod
    def _users(n=2):
        return [{"user_id": str(uuid4()), "is_project_admin": False} for _ in range(n)]

    def test_unique_index_violation_on_second_user_maps_to_409(self, env):
        from sqlalchemy.exc import IntegrityError

        users = self._users()
        ok = _bulk_rows(env.rows)
        calls = {"n": 0}

        def _flaky(session, user_id, project_name):
            calls["n"] += 1
            if calls["n"] == 2:
                raise IntegrityError("stmt", {}, Exception("duplicate key uix_user_projects_one_default"))
            return ok(session, user_id, project_name)

        env.up_repo.set_default.side_effect = _flaky

        with pytest.raises(ExtendedHTTPException) as e:
            self._call(env, users)

        assert e.value.code == 409
        env.session.rollback.assert_called_once()
        env.session.commit.assert_not_called()

    def test_unrelated_integrity_error_is_reraised(self, env):
        from sqlalchemy.exc import IntegrityError

        env.session.flush.side_effect = IntegrityError("stmt", {}, Exception("other constraint"))

        with pytest.raises(IntegrityError):
            self._call(env, self._users())

    def test_set_default_none_means_membership_vanished(self, env):
        env.up_repo.set_default.side_effect = lambda *a: None

        with pytest.raises(ExtendedHTTPException) as e:
            self._call(env, self._users(1))

        assert e.value.code == 409
        assert e.value.message == "Project membership changed concurrently - please retry"
        env.session.rollback.assert_called_once()

    def test_membership_unique_violation_maps_to_409(self, env):
        from sqlalchemy.exc import IntegrityError

        env.session.flush.side_effect = IntegrityError(
            "stmt", {}, Exception('duplicate key value violates unique constraint "uix_user_project"')
        )

        with pytest.raises(ExtendedHTTPException) as e:
            self._call(env, self._users(1))

        assert e.value.code == 409
        assert e.value.message == "Project membership changed concurrently - please retry"
        env.session.rollback.assert_called_once()

    def test_mid_batch_failure_never_commits(self, env):
        env.up_repo.set_default.side_effect = [MagicMock(), RuntimeError("boom")]

        with pytest.raises(RuntimeError):
            self._call(env, self._users())

        env.session.commit.assert_not_called()


class TestProjectAssignmentServiceBulkRemove:
    """Test suite for ProjectAssignmentService - bulk removal"""

    @patch("codemie.service.project.project_assignment_service.activity_event_repository")
    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    @patch("codemie.service.project.project_assignment_service.logger")
    def test_bulk_remove_success(self, mock_logger, mock_user_project_repo, mock_user_repo, mock_activity_repo):
        """Test successful bulk removal of users from project (FR-5.3: all-or-nothing)"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id1 = str(uuid4())
        user_id2 = str(uuid4())
        user_ids = [user_id1, user_id2]
        actor = MagicMock(id=str(uuid4()), is_admin=False, email="actor4@example.com")
        actor.name = "Actor Four"

        mock_user_repo.get_existing_user_ids.return_value = {user_id1, user_id2}
        mock_user_repo.get_display_labels.return_value = {user_id1: "First User", user_id2: "second"}
        membership1 = UserProject(user_id=user_id1, project_name="team-project", is_project_admin=False)
        membership2 = UserProject(user_id=user_id2, project_name="team-project", is_project_admin=True)
        mock_user_project_repo.get_by_users_and_project.return_value = {user_id1: membership1, user_id2: membership2}

        # Act
        results = ProjectAssignmentService.bulk_remove_users_from_project(
            session=mock_session,
            project=project,
            user_ids=user_ids,
            project_name="team-project",
            actor=actor,
            action="DELETE /v1/projects/team-project/users/bulk",
        )

        # Assert
        assert len(results) == 2
        assert all(r["action"] == "removed" for r in results)
        assert mock_session.delete.call_count == 2
        mock_session.flush.assert_called_once()
        mock_logger.info.assert_called_once()

        assert mock_activity_repo.insert.call_count == 2
        for call in mock_activity_repo.insert.call_args_list:
            event = call[0][0]
            assert event.project_name == "team-project" == event.attributes["project_name"]
            assert event.actor_email == actor.email
            assert event.actor_display_name == actor.name
            assert event.attributes == {"project_name": "team-project"}
            assert event.entity_label == {user_id1: "First User", user_id2: "second"}[event.entity_id]

    @patch("codemie.service.project.project_assignment_service.user_repository")
    def test_bulk_remove_creator_raises_400(self, mock_user_repo):
        """Test that including the project creator in bulk removal raises 400"""
        creator_id = str(uuid4())
        other_id = str(uuid4())
        creator_username = "project-creator"
        project = Application(id=str(uuid4()), name="team-project", project_type="team", created_by=creator_id)
        mock_user_repo.get_by_id.return_value = UserDB(
            id=creator_id, email="creator@example.com", username=creator_username
        )

        with pytest.raises(ExtendedHTTPException) as exc_info:
            ProjectAssignmentService.bulk_remove_users_from_project(
                session=MagicMock(),
                project=project,
                user_ids=[other_id, creator_id],
                project_name="team-project",
                actor=MagicMock(id=str(uuid4()), is_admin=False),
                action="DELETE /v1/projects/team-project/users/bulk",
            )

        assert exc_info.value.code == 400
        assert "Cannot remove the project creator" in exc_info.value.message
        assert creator_username in exc_info.value.details

    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    def test_bulk_remove_not_assigned(self, mock_user_project_repo, mock_user_repo):
        """Test bulk remove fails when one or more users are not assigned (FR-5.3: 404)"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id1 = str(uuid4())
        not_assigned_id = str(uuid4())
        user_ids = [user_id1, not_assigned_id]

        mock_user_repo.get_existing_user_ids.return_value = {user_id1, not_assigned_id}
        membership1 = UserProject(user_id=user_id1, project_name="team-project", is_project_admin=False)
        mock_user_project_repo.get_by_users_and_project.return_value = {user_id1: membership1}  # Only user_id1 assigned

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            ProjectAssignmentService.bulk_remove_users_from_project(
                session=mock_session,
                project=project,
                user_ids=user_ids,
                project_name="team-project",
                actor=MagicMock(id=str(uuid4()), is_admin=False),
                action="DELETE /v1/projects/team-project/users/bulk",
            )

        assert exc_info.value.code == 404
        assert "not assigned" in exc_info.value.message
        assert not_assigned_id in exc_info.value.details


class TestProjectAssignmentServiceSingleRemoval:
    """Test suite for ProjectAssignmentService - single user removal"""

    @patch("codemie.service.project.project_assignment_service.activity_event_repository")
    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    @patch("codemie.service.project.project_assignment_service.logger")
    def test_remove_user_success_emits_project_actor_snapshot(
        self, mock_logger, mock_user_project_repo, mock_user_repo, mock_activity_repo
    ):
        """Test that remove_user_from_project emits project_name/actor snapshot on the activity event"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id = str(uuid4())
        project_name = "team-project"
        requesting_user_id = str(uuid4())
        actor = MagicMock(id=requesting_user_id, is_admin=False, email="actor5@example.com")
        actor.name = "Actor Five"

        mock_user_repo.get_by_id.return_value = UserDB(id=user_id, email="user@example.com", username="user")
        mock_user_project_repo.remove_project.return_value = True

        # Act
        ProjectAssignmentService.remove_user_from_project(
            session=mock_session,
            project=project,
            user_id=user_id,
            project_name=project_name,
            actor=actor,
            action="DELETE /v1/projects/team-project/users/user-123",
        )

        # Assert
        event = mock_activity_repo.insert.call_args[0][0]
        assert event.project_name == project_name == event.attributes["project_name"]
        assert event.actor_email == actor.email
        assert event.actor_display_name == actor.name
        assert event.attributes == {"project_name": project_name}
        assert event.entity_label == "user"

    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    @patch("codemie.service.project.project_assignment_service.logger")
    def test_remove_user_success(self, mock_logger, mock_user_project_repo, mock_user_repo):
        """Test successful removal of user from project"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id = str(uuid4())
        project_name = "team-project"
        requesting_user_id = str(uuid4())
        actor = MagicMock(id=requesting_user_id, is_admin=False, email="actor@example.com")
        actor.name = "Actor Name"

        mock_user_repo.get_by_id.return_value = UserDB(id=user_id, email="user@example.com", username="user")
        mock_user_project_repo.remove_project.return_value = True

        # Act
        result = ProjectAssignmentService.remove_user_from_project(
            session=mock_session,
            project=project,
            user_id=user_id,
            project_name=project_name,
            actor=actor,
            action="DELETE /v1/projects/team-project/users/user-123",
        )

        # Assert
        assert result["message"] == "User removed from project successfully"
        assert result["user_id"] == user_id
        assert result["project_name"] == project_name
        mock_user_project_repo.remove_project.assert_called_once_with(mock_session, user_id, project_name)
        mock_logger.info.assert_called_once()

    @patch("codemie.service.project.project_assignment_service.user_repository")
    def test_remove_creator_raises_400(self, mock_user_repo):
        """Test that removing the project creator raises 400"""
        creator_id = str(uuid4())
        creator_username = "project-creator"
        project = Application(id=str(uuid4()), name="team-project", project_type="team", created_by=creator_id)
        mock_user_repo.get_by_id.return_value = UserDB(
            id=creator_id, email="creator@example.com", username=creator_username
        )

        with pytest.raises(ExtendedHTTPException) as exc_info:
            ProjectAssignmentService.remove_user_from_project(
                session=MagicMock(),
                project=project,
                user_id=creator_id,
                project_name="team-project",
                actor=MagicMock(id=str(uuid4()), is_admin=False),
                action="DELETE /v1/projects/team-project/users/creator-id",
            )

        assert exc_info.value.code == 400
        assert "Cannot remove the project creator" in exc_info.value.message
        assert creator_username in exc_info.value.details

    @patch("codemie.service.project.project_assignment_service.user_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    def test_remove_user_not_assigned(self, mock_user_project_repo, mock_user_repo):
        """Test removal fails when user is not assigned to project (FR-5.1: 404)"""
        # Arrange
        mock_session = MagicMock()
        project = Application(id=str(uuid4()), name="team-project", project_type="team")
        user_id = str(uuid4())

        mock_user_repo.get_by_id.return_value = UserDB(id=user_id, email="user@example.com", username="user")
        mock_user_project_repo.remove_project.return_value = False  # User not assigned

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            ProjectAssignmentService.remove_user_from_project(
                session=mock_session,
                project=project,
                user_id=user_id,
                project_name="team-project",
                actor=MagicMock(id=str(uuid4()), is_admin=False),
                action="DELETE /v1/projects/team-project/users/user-123",
            )

        assert exc_info.value.code == 404
        assert "not assigned" in exc_info.value.message
        assert "Verify the user is assigned" in exc_info.value.help


class TestPersonalProjectGuard:
    """Personal-project guard on single assign, role update and remove (EPMCDME-16276).

    Users management delegates to these methods, so the real guard must hold on all three.
    """

    OWNER_ID = "owner-1"

    @staticmethod
    def _call(operation: str, project: Application, actor: MagicMock):
        common = {
            "session": MagicMock(),
            "project": project,
            "user_id": str(uuid4()),
            "project_name": project.name,
            "actor": actor,
            "action": f"X /v1/admin/users/u/projects/{project.name}",
        }
        if operation == "assign":
            return ProjectAssignmentService.assign_user_to_project(is_project_admin=False, **common)
        if operation == "update":
            return ProjectAssignmentService.update_user_project_role(is_project_admin=True, **common)
        return ProjectAssignmentService.remove_user_from_project(**common)

    @pytest.mark.parametrize("operation", ["assign", "update", "remove"])
    @pytest.mark.parametrize(
        ("actor_id", "is_admin_or_maintainer", "code", "message"),
        [
            ("stranger", False, 404, "Project not found"),
            ("admin", True, 403, "Cannot modify membership of a personal project"),
            (OWNER_ID, False, 403, "Cannot modify membership of a personal project"),
        ],
        ids=["unrelated-404", "admin-403", "owner-403"],
    )
    @patch("codemie.service.project.project_assignment_service.activity_event_repository")
    @patch("codemie.service.project.project_assignment_service.user_project_repository")
    @patch("codemie.service.project.project_assignment_service.user_repository")
    def test_personal_project_rejected_without_mutation(
        self,
        mock_user_repo,
        mock_user_project_repo,
        mock_activity_repo,
        actor_id,
        is_admin_or_maintainer,
        code,
        message,
        operation,
    ):
        project = Application(id=str(uuid4()), name="owner-personal", project_type="personal", created_by=self.OWNER_ID)
        actor = MagicMock(id=actor_id, is_admin_or_maintainer=is_admin_or_maintainer)

        with pytest.raises(ExtendedHTTPException) as exc_info:
            self._call(operation, project, actor)

        assert exc_info.value.code == code
        assert exc_info.value.message == message
        mock_user_repo.get_by_id.assert_not_called()
        mock_user_project_repo.add_project.assert_not_called()
        mock_user_project_repo.update_admin_status.assert_not_called()
        mock_user_project_repo.remove_project.assert_not_called()
        mock_activity_repo.insert.assert_not_called()


class TestGetMemberAddedAllocationAmounts:
    """Unit tests for _get_member_added_allocation_amounts helper."""

    def _make_budget(self, soft: float = 100.0, max_b: float = 200.0):
        return Budget(
            budget_id="bgt-1",
            budget_type="project",
            name="test-budget",
            soft_budget=soft,
            max_budget=max_b,
            budget_duration="30d",
            budget_category="platform",
            created_by="admin",
        )

    def _make_member_alloc(self, soft: float, max_b: float, mode: str = "equal", deleted: bool = False):
        alloc = ProjectMemberBudgetAssignment(
            project_name="proj",
            budget_category="platform",
            project_budget_id="bgt-1",
            user_id="other-user",
            allocation_mode=mode,
            allocated_soft_budget=soft,
            allocated_max_budget=max_b,
            assigned_by="admin",
        )
        if deleted:
            alloc.deleted_at = datetime.now(timezone.utc)
        return alloc

    def test_copies_from_equal_allocation(self):
        """Returns soft/max from first active equal-mode allocation."""
        session = MagicMock()
        budget = self._make_budget(soft=100.0, max_b=200.0)
        equal_alloc = self._make_member_alloc(soft=50.0, max_b=100.0, mode="equal")
        session.exec.return_value.first.return_value = equal_alloc

        soft, max_b = ProjectAssignmentService._get_member_added_allocation_amounts(
            session, "proj", "platform", "bgt-1", budget
        )

        assert soft == 50.0
        assert max_b == 100.0

    def test_falls_back_to_budget_when_no_equal_allocation(self):
        """Returns budget.soft_budget / budget.max_budget when no equal allocation exists."""
        session = MagicMock()
        budget = self._make_budget(soft=100.0, max_b=200.0)
        session.exec.return_value.first.return_value = None

        soft, max_b = ProjectAssignmentService._get_member_added_allocation_amounts(
            session, "proj", "platform", "bgt-1", budget
        )

        assert soft == 100.0
        assert max_b == 200.0

    def test_query_filters_equal_mode_only(self):
        """The SQL query must filter allocation_mode == 'equal' so fixed overrides are ignored."""
        session = MagicMock()
        budget = self._make_budget()
        session.exec.return_value.first.return_value = None

        ProjectAssignmentService._get_member_added_allocation_amounts(session, "proj", "platform", "bgt-1", budget)

        session.exec.assert_called_once()
        stmt = session.exec.call_args[0][0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "equal" in compiled

    def test_query_filters_by_project_category_budget_id(self):
        """Verify the query selects on project_name, budget_category, project_budget_id, allocation_mode, and deleted_at."""
        session = MagicMock()
        budget = self._make_budget()
        session.exec.return_value.first.return_value = None

        ProjectAssignmentService._get_member_added_allocation_amounts(session, "my-proj", "cli", "bgt-99", budget)

        session.exec.assert_called_once()
        stmt = session.exec.call_args[0][0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        for fragment in (
            "project_member_budget_assignments.project_name = 'my-proj'",
            "project_member_budget_assignments.budget_category = 'cli'",
            "project_member_budget_assignments.project_budget_id = 'bgt-99'",
            "project_member_budget_assignments.allocation_mode = 'equal'",
            "project_member_budget_assignments.pmba_deleted_at IS NULL",
        ):
            assert fragment in compiled


class TestSyncProjectBudgetMemberAdded:
    """Tests for _sync_project_budget_member_added — allocation amounts behavior."""

    def _make_assignment(self, budget_id: str = "bgt-1", category: str = "platform") -> ProjectBudgetAssignment:
        return ProjectBudgetAssignment(
            id="pba-1",
            project_name="proj",
            budget_category=category,
            budget_id=budget_id,
            allocation_mode="equal",
            assigned_by="admin",
        )

    def _make_budget(self, soft: float = 100.0, max_b: float = 200.0, budget_id: str = "bgt-1") -> Budget:
        return Budget(
            budget_id=budget_id,
            budget_type="project",
            name="test-budget",
            soft_budget=soft,
            max_budget=max_b,
            budget_duration="30d",
            budget_category="platform",
            created_by="admin",
        )

    def test_new_member_copies_from_equal_allocation(self):
        """New member gets soft/max copied from existing equal allocation, not zero."""
        session = MagicMock()
        assignment = self._make_assignment()
        budget = self._make_budget(soft=100.0, max_b=200.0)

        # exec() is called three times:
        # 1. ProjectBudgetAssignment list (active project budget assignments)
        # 2. existing member allocation check -> no duplicate
        # 3. _get_member_added_allocation_amounts: equal alloc found
        exec_results = [
            MagicMock(all=MagicMock(return_value=[assignment])),
            MagicMock(first=MagicMock(return_value=None)),
            MagicMock(
                first=MagicMock(
                    return_value=MagicMock(
                        allocated_soft_budget=50.0,
                        allocated_max_budget=90.0,
                    )
                )
            ),
        ]
        session.exec.side_effect = exec_results
        session.get.return_value = budget

        ProjectAssignmentService._sync_project_budget_member_added(session, "proj", "new-user", "actor")

        added_calls = list(session.add.call_args_list)
        assert len(added_calls) >= 1
        alloc = added_calls[0][0][0]
        assert isinstance(alloc, ProjectMemberBudgetAssignment)
        assert alloc.allocated_soft_budget == 50.0
        assert alloc.allocated_max_budget == 90.0
        assert alloc.allocation_mode == AllocationMode.EQUAL.value
        assert alloc.sync_status == SyncStatus.PENDING
        assert alloc.provider_metadata is None

    def test_new_member_falls_back_to_budget_amounts(self):
        """New member gets budget.soft_budget / budget.max_budget when no equal alloc exists."""
        session = MagicMock()
        assignment = self._make_assignment()
        budget = self._make_budget(soft=100.0, max_b=200.0)

        exec_results = [
            MagicMock(all=MagicMock(return_value=[assignment])),
            MagicMock(first=MagicMock(return_value=None)),
            MagicMock(first=MagicMock(return_value=None)),
        ]
        session.exec.side_effect = exec_results
        session.get.return_value = budget

        ProjectAssignmentService._sync_project_budget_member_added(session, "proj", "new-user", "actor")

        added_calls = session.add.call_args_list
        alloc = added_calls[0][0][0]
        assert isinstance(alloc, ProjectMemberBudgetAssignment)
        assert alloc.allocated_soft_budget == 100.0
        assert alloc.allocated_max_budget == 200.0
        assert alloc.allocation_mode == AllocationMode.EQUAL.value
        assert alloc.sync_status == SyncStatus.PENDING
        assert alloc.provider_metadata is None

    @patch("codemie.service.project.project_assignment_service.get_active_provider")
    def test_member_add_creates_pending_allocation_without_provider_sync(self, mock_get_provider):
        """Allocation stays pending and no provider sync runs when adding a member."""
        session = MagicMock()
        assignment = self._make_assignment()
        budget = self._make_budget(soft=100.0, max_b=200.0)

        session.exec.side_effect = [
            MagicMock(all=MagicMock(return_value=[assignment])),
            MagicMock(first=MagicMock(return_value=None)),
            MagicMock(first=MagicMock(return_value=None)),
        ]
        session.get.return_value = budget

        ProjectAssignmentService._sync_project_budget_member_added(session, "proj", "new-user", "actor")

        allocation = next(
            call[0][0] for call in session.add.call_args_list if isinstance(call[0][0], ProjectMemberBudgetAssignment)
        )
        assert allocation.sync_status == SyncStatus.PENDING
        assert allocation.provider_metadata is None
        mock_get_provider.assert_not_called()

    def test_skips_creation_when_member_already_has_allocation(self):
        """If user already has an active allocation for the budget, skip creation."""
        session = MagicMock()
        assignment = self._make_assignment()
        budget = self._make_budget()
        existing_alloc = ProjectMemberBudgetAssignment(
            project_name="proj",
            budget_category="platform",
            project_budget_id="bgt-1",
            user_id="existing-user",
            allocation_mode="equal",
            allocated_soft_budget=50.0,
            allocated_max_budget=100.0,
            assigned_by="admin",
        )

        exec_results = [
            MagicMock(all=MagicMock(return_value=[assignment])),
            MagicMock(first=MagicMock(return_value=existing_alloc)),
        ]
        session.exec.side_effect = exec_results
        session.get.return_value = budget

        ProjectAssignmentService._sync_project_budget_member_added(session, "proj", "existing-user", "actor")

        session.add.assert_not_called()


class TestProjectAssignmentServiceSingleton:
    """Test the project_assignment_service singleton instance"""

    def test_singleton_instance_exists(self):
        """Test that project_assignment_service singleton is properly initialized"""
        # Assert
        assert project_assignment_service is not None
        assert isinstance(project_assignment_service, ProjectAssignmentService)


class TestSyncProjectBudgetMemberRemoved:
    """Unit tests for ProjectAssignmentService._sync_project_budget_member_removed."""

    def _make_allocation(self, category="platform", provider_member_ref="ref-1"):
        raw = {"provider_member_ref": provider_member_ref} if provider_member_ref else {}
        return ProjectMemberBudgetAssignment(
            project_name="myproject",
            budget_category=category,
            project_budget_id="bgt-1",
            user_id="user-abc",
            allocation_mode="equal",
            allocated_soft_budget=50.0,
            allocated_max_budget=100.0,
            assigned_by="admin",
            budget_id="bgt-1",
            provider_metadata={"raw": raw},
        )

    @patch("codemie.service.project.project_assignment_service.get_active_provider")
    def test_provider_delete_failure_is_fail_open(self, mock_get_provider):
        """Exception from the provider allocation delete is swallowed; soft delete still proceeds."""
        session = MagicMock()
        alloc = self._make_allocation()
        session.exec.return_value.all.return_value = [alloc]

        mock_provider = MagicMock()
        mock_provider.delete_member_allocation.return_value = MagicMock()
        mock_get_provider.return_value = mock_provider

        with patch.object(ProjectAssignmentService, "_run_budget_provider_coro") as mock_run:
            mock_run.side_effect = Exception("LiteLLM timeout")
            ProjectAssignmentService._sync_project_budget_member_removed(session, "myproject", "user-abc")

        assert alloc.deleted_at is not None
        assert mock_run.call_count == 1

    @patch("codemie.service.project.project_assignment_service.get_active_provider")
    def test_no_allocations_returns_early(self, mock_get_provider):
        """No active allocations: provider never called."""
        session = MagicMock()
        session.exec.return_value.all.return_value = []

        ProjectAssignmentService._sync_project_budget_member_removed(session, "myproject", "user-abc")

        mock_get_provider.assert_not_called()

    @patch("codemie.service.project.project_assignment_service.get_active_provider")
    def test_allocation_soft_deleted_after_provider_delete(self, mock_get_provider):
        """deleted_at is set on allocation after the provider delete runs."""
        session = MagicMock()
        alloc = self._make_allocation()
        session.exec.return_value.all.return_value = [alloc]

        mock_provider = MagicMock()
        mock_get_provider.return_value = mock_provider

        with patch.object(ProjectAssignmentService, "_run_budget_provider_coro", return_value=None):
            ProjectAssignmentService._sync_project_budget_member_removed(session, "myproject", "user-abc")

        assert alloc.deleted_at is not None
        session.flush.assert_called_once()

    @patch("codemie.service.project.project_assignment_service.get_active_provider")
    def test_bulk_removal_soft_deletes_all_allocations(self, mock_get_provider):
        """Bulk removal: provider delete and soft-delete run once per allocation."""
        session = MagicMock()
        alloc1 = self._make_allocation(category="platform", provider_member_ref="ref-1")
        alloc2 = self._make_allocation(category="cli", provider_member_ref="ref-2")
        session.exec.return_value.all.return_value = [alloc1, alloc2]

        mock_provider = MagicMock()
        mock_get_provider.return_value = mock_provider

        with patch.object(ProjectAssignmentService, "_run_budget_provider_coro", return_value=None) as mock_run:
            ProjectAssignmentService._sync_project_budget_member_removed(session, "myproject", "user-abc")

        assert mock_run.call_count == 2
        assert alloc1.deleted_at is not None
        assert alloc2.deleted_at is not None


class TestRefreshMemberShares:
    """ProjectAssignmentService.refresh_member_shares re-splits equal shares, fail-open."""

    @staticmethod
    def _patch_session():
        session = MagicMock()
        session.commit = AsyncMock()
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=session)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return session, patch("codemie.service.project.project_assignment_service.get_async_session", return_value=ctx)

    def test_recomputes_and_commits(self):
        session, session_patch = self._patch_session()
        with (
            session_patch,
            patch("codemie.service.budget.project_budget_service.project_budget_service") as svc,
        ):
            svc.recompute_equal_shares = AsyncMock()
            ProjectAssignmentService.refresh_member_shares("p")

        svc.recompute_equal_shares.assert_awaited_once_with(session, "p")
        session.commit.assert_awaited_once()

    def test_failure_is_swallowed_and_logged(self):
        _, session_patch = self._patch_session()
        with (
            session_patch,
            patch("codemie.service.budget.project_budget_service.project_budget_service") as svc,
            patch("codemie.service.project.project_assignment_service.logger") as log,
        ):
            svc.recompute_equal_shares = AsyncMock(side_effect=RuntimeError("boom"))
            ProjectAssignmentService.refresh_member_shares("p")

        message = log.warning.call_args.args[0]
        assert "budget_event=member_share_refresh_failed component=project_assignment_service" in message
