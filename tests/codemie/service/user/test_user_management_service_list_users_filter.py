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

"""Unit tests for list_users platform_role filter access control.

Tests cover:
- is_project_admin=True → no restriction on platform_role=ADMIN filter
- is_project_admin=False, platform_role=ADMIN, no filters.projects → raises 403
- is_project_admin=False, platform_role=ADMIN, has filters.projects, user NOT a member → raises 403
- is_project_admin=False, platform_role=ADMIN, has filters.projects, user IS a member → allowed
- is_project_admin=False, platform_role != ADMIN → no restriction, proceeds normally
- Normal pagination flow works correctly
"""

from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.user_management import PaginationInfo, PlatformRole, UserListFilters
from codemie.service.user.user_management_service import UserManagementService


@pytest.fixture
def mock_session():
    return MagicMock()


# ===========================================
# is_project_admin=True → no restriction
# ===========================================


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_project_admin_can_filter_by_admin_role(mock_user_repo, mock_user_project_repo, mock_session):
    """is_project_admin=True caller can use platform_role=admin filter without restriction."""
    # Arrange
    filters = UserListFilters(platform_role=PlatformRole.ADMIN)
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    # Act - should not raise
    result = UserManagementService.list_users(
        mock_session,
        requesting_user_id="super-admin-1",
        is_project_admin=True,
        filters=filters,
    )

    # Assert
    assert result.data == []
    mock_user_repo.count_users.assert_called_once()
    # Project membership check must NOT be triggered for elevated-privilege callers
    mock_user_project_repo.get_project_names_for_user.assert_not_called()


# ===========================================
# is_project_admin=False + ADMIN + no projects → 403
# ===========================================


def test_non_admin_cannot_filter_by_admin_role_without_projects(mock_session):
    """is_project_admin=False with platform_role=ADMIN and no projects filter raises 403."""
    # Arrange
    filters = UserListFilters(platform_role=PlatformRole.ADMIN)

    # Act & Assert
    with pytest.raises(ExtendedHTTPException) as exc_info:
        UserManagementService.list_users(
            mock_session,
            requesting_user_id="regular-user-1",
            is_project_admin=False,
            filters=filters,
        )

    assert exc_info.value.code == 403
    assert "admin role" in exc_info.value.message.lower()


def test_non_admin_cannot_filter_by_admin_role_with_none_filters(mock_session):
    """is_project_admin=False with default (None) filters and platform_role=ADMIN raises 403.

    Resolved filters default to UserListFilters() which has no projects, so the guard fires.
    """
    # Arrange - explicit filters object with ADMIN but no projects
    filters = UserListFilters(platform_role=PlatformRole.ADMIN, projects=None)

    # Act & Assert
    with pytest.raises(ExtendedHTTPException) as exc_info:
        UserManagementService.list_users(
            mock_session,
            requesting_user_id="regular-user-1",
            is_project_admin=False,
            filters=filters,
        )

    assert exc_info.value.code == 403


def test_non_admin_cannot_filter_by_admin_role_with_empty_projects_list(mock_session):
    """is_project_admin=False with platform_role=ADMIN and empty projects list raises 403."""
    # Arrange
    filters = UserListFilters(platform_role=PlatformRole.ADMIN, projects=[])

    # Act & Assert
    with pytest.raises(ExtendedHTTPException) as exc_info:
        UserManagementService.list_users(
            mock_session,
            requesting_user_id="regular-user-1",
            is_project_admin=False,
            filters=filters,
        )

    assert exc_info.value.code == 403
    assert "admin role" in exc_info.value.message.lower()


# ===========================================
# is_project_admin=False + ADMIN + projects present + user NOT a member → 403
# ===========================================


@patch("codemie.repository.user_project_repository.user_project_repository")
def test_non_admin_admin_filter_user_not_member_of_any_project_raises_403(mock_user_project_repo, mock_session):
    """is_project_admin=False, ADMIN filter, has projects, but user is member of none → 403."""
    # Arrange
    filters = UserListFilters(platform_role=PlatformRole.ADMIN, projects=["project-x", "project-y"])
    # User belongs to completely different projects
    mock_user_project_repo.get_project_names_for_user.return_value = {"project-a", "project-b"}

    # Act & Assert
    with pytest.raises(ExtendedHTTPException) as exc_info:
        UserManagementService.list_users(
            mock_session,
            requesting_user_id="regular-user-1",
            is_project_admin=False,
            filters=filters,
        )

    assert exc_info.value.code == 403
    assert "your projects" in exc_info.value.message
    mock_user_project_repo.get_project_names_for_user.assert_called_once_with(mock_session, "regular-user-1")


@patch("codemie.repository.user_project_repository.user_project_repository")
def test_non_admin_admin_filter_user_belongs_to_no_projects_raises_403(mock_user_project_repo, mock_session):
    """is_project_admin=False, ADMIN filter, has projects, user has no project memberships → 403."""
    # Arrange
    filters = UserListFilters(platform_role=PlatformRole.ADMIN, projects=["project-x"])
    mock_user_project_repo.get_project_names_for_user.return_value = set()

    # Act & Assert
    with pytest.raises(ExtendedHTTPException) as exc_info:
        UserManagementService.list_users(
            mock_session,
            requesting_user_id="regular-user-1",
            is_project_admin=False,
            filters=filters,
        )

    assert exc_info.value.code == 403


# ===========================================
# is_project_admin=False + ADMIN + projects present + user IS a member → allowed
# ===========================================


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_non_admin_admin_filter_user_member_of_all_listed_projects_is_allowed(
    mock_user_repo, mock_user_project_repo, mock_session
):
    """is_project_admin=False, ADMIN filter, user is member of every listed project → allowed (EPMCDME-16078)."""
    # Arrange
    filters = UserListFilters(platform_role=PlatformRole.ADMIN, projects=["project-x", "project-y"])
    mock_user_project_repo.get_project_names_for_user.return_value = {"project-x", "project-y", "project-z"}
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    # Act - should not raise
    result = UserManagementService.list_users(
        mock_session,
        requesting_user_id="regular-user-1",
        is_project_admin=False,
        filters=filters,
    )

    # Assert
    assert result.data == []
    mock_user_project_repo.get_project_names_for_user.assert_called_once_with(mock_session, "regular-user-1")
    mock_user_repo.count_users.assert_called_once()


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_non_admin_admin_filter_user_member_of_all_projects_is_allowed(
    mock_user_repo, mock_user_project_repo, mock_session
):
    """is_project_admin=False, ADMIN filter, user is member of all listed projects → allowed."""
    # Arrange
    filters = UserListFilters(platform_role=PlatformRole.ADMIN, projects=["project-a", "project-b"])
    mock_user_project_repo.get_project_names_for_user.return_value = {"project-a", "project-b", "project-c"}
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    # Act - should not raise
    result = UserManagementService.list_users(
        mock_session,
        requesting_user_id="regular-user-1",
        is_project_admin=False,
        filters=filters,
    )

    # Assert
    assert result.data == []
    mock_user_repo.count_users.assert_called_once()


# ===========================================
# is_project_admin=False + other roles → no restriction
# ===========================================


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_non_admin_can_filter_by_platform_admin_role(mock_user_repo, mock_user_project_repo, mock_session):
    """is_project_admin=False with platform_role=PLATFORM_ADMIN passes without restriction."""
    # Arrange
    filters = UserListFilters(platform_role=PlatformRole.PLATFORM_ADMIN)
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    # Act - should not raise
    result = UserManagementService.list_users(
        mock_session,
        requesting_user_id="regular-user-1",
        is_project_admin=False,
        filters=filters,
    )

    # Assert
    assert result.data == []
    mock_user_project_repo.get_project_names_for_user.assert_not_called()


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_non_admin_can_filter_by_user_role(mock_user_repo, mock_user_project_repo, mock_session):
    """is_project_admin=False with platform_role=USER passes without restriction."""
    # Arrange
    filters = UserListFilters(platform_role=PlatformRole.USER)
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    # Act - should not raise
    result = UserManagementService.list_users(
        mock_session,
        requesting_user_id="regular-user-1",
        is_project_admin=False,
        filters=filters,
    )

    # Assert
    assert result.data == []
    mock_user_project_repo.get_project_names_for_user.assert_not_called()


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_no_platform_role_filter_passes_without_restriction(mock_user_repo, mock_user_project_repo, mock_session):
    """No platform_role filter passes regardless of caller role."""
    # Arrange
    filters = UserListFilters()  # No platform_role
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    # Act - should not raise
    result = UserManagementService.list_users(
        mock_session,
        requesting_user_id="regular-user-1",
        is_project_admin=False,
        filters=filters,
    )

    # Assert
    assert result.data == []
    mock_user_project_repo.get_project_names_for_user.assert_not_called()


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_none_filters_passes_without_restriction(mock_user_repo, mock_user_project_repo, mock_session):
    """None filters (default) passes without restriction."""
    # Arrange
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    # Act - should not raise (filters=None resolves to UserListFilters() internally)
    result = UserManagementService.list_users(
        mock_session,
        requesting_user_id="regular-user-1",
        is_project_admin=False,
        filters=None,
    )

    # Assert
    assert result.data == []
    mock_user_project_repo.get_project_names_for_user.assert_not_called()


# ===========================================
# Normal pagination flow
# ===========================================


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_list_users_returns_empty_pagination_when_no_results(mock_user_repo, mock_user_project_repo, mock_session):
    """When query returns no users, returns PaginatedUserListResponse with empty data and correct pagination."""
    # Arrange
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    # Act
    result = UserManagementService.list_users(
        mock_session,
        requesting_user_id="admin-1",
        is_project_admin=True,
        page=2,
        per_page=10,
    )

    # Assert
    assert result.data == []
    assert isinstance(result.pagination, PaginationInfo)
    assert result.pagination.total == 0
    assert result.pagination.page == 2
    assert result.pagination.per_page == 10


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_list_users_passes_pagination_params_to_repository(mock_user_repo, mock_user_project_repo, mock_session):
    """Pagination parameters are forwarded correctly to the repository query."""
    # Arrange
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    # Act
    UserManagementService.list_users(
        mock_session,
        requesting_user_id="admin-1",
        is_project_admin=True,
        page=3,
        per_page=15,
        search="alice",
    )

    # Assert
    mock_user_repo.count_users.assert_called_once()
    count_call_args = mock_user_repo.count_users.call_args
    assert count_call_args[0][1] == "alice"  # search arg

    mock_user_repo.query_users.assert_called_once()
    query_call_args = mock_user_repo.query_users.call_args
    assert query_call_args[0][3] == 3  # page arg
    assert query_call_args[0][4] == 15  # per_page arg


# ===========================================
# EPMCDME-16078: project-scope guard for non-privileged callers
# ===========================================


@patch("codemie.repository.user_project_repository.user_project_repository")
def test_non_privileged_cannot_list_members_of_foreign_project(mock_user_project_repo, mock_session):
    """Non-privileged caller filtering by a project they are not a member of gets 403."""
    filters = UserListFilters(projects=["foreign"])
    mock_user_project_repo.get_project_names_for_user.return_value = {"own"}

    with pytest.raises(ExtendedHTTPException) as exc_info:
        UserManagementService.list_users(
            mock_session, requesting_user_id="user-1", is_project_admin=False, filters=filters
        )

    assert exc_info.value.code == 403
    assert "your projects" in exc_info.value.message


@patch("codemie.repository.user_project_repository.user_project_repository")
def test_non_privileged_mixed_own_and_foreign_projects_raises_403(mock_user_project_repo, mock_session):
    """One foreign project among the requested ones is enough to reject."""
    filters = UserListFilters(projects=["own", "foreign"])
    mock_user_project_repo.get_project_names_for_user.return_value = {"own"}

    with pytest.raises(ExtendedHTTPException) as exc_info:
        UserManagementService.list_users(
            mock_session, requesting_user_id="user-1", is_project_admin=True, filters=filters
        )

    assert exc_info.value.code == 403


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_non_privileged_can_list_members_of_own_project(mock_user_repo, mock_user_project_repo, mock_session):
    """Members tab: any project member can list their own project."""
    filters = UserListFilters(projects=["own"])
    mock_user_project_repo.get_project_names_for_user.return_value = {"own", "other"}
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    result = UserManagementService.list_users(
        mock_session, requesting_user_id="user-1", is_project_admin=False, filters=filters
    )

    assert result.data == []


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_privileged_can_list_members_of_foreign_project(mock_user_repo, mock_user_project_repo, mock_session):
    """Admin, maintainer and auditor may list any project; no membership lookup is needed."""
    filters = UserListFilters(projects=["foreign"])
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    result = UserManagementService.list_users(
        mock_session, requesting_user_id="admin-1", is_project_admin=True, is_privileged=True, filters=filters
    )

    assert result.data == []
    mock_user_project_repo.get_project_names_for_user.assert_not_called()


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_non_privileged_search_without_projects_filter_excludes_service_accounts(
    mock_user_repo, mock_user_project_repo, mock_session
):
    """The 'Add user' email autocomplete sends no projects filter and must keep working, but the
    unset user_type must not silently surface service accounts (EPMCDME-16078 review)."""
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    result = UserManagementService.list_users(
        mock_session, requesting_user_id="user-1", is_project_admin=False, search="adm"
    )

    assert result.data == []
    mock_user_repo.query_users.assert_called_once()
    assert mock_user_repo.query_users.call_args.kwargs["exclude_service_accounts"] is True
    assert mock_user_repo.count_users.call_args.kwargs["exclude_service_accounts"] is True


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_non_privileged_empty_string_user_type_excludes_service_accounts(
    mock_user_repo, mock_user_project_repo, mock_session
):
    """An empty-string user_type must be treated like unset, not like a distinct type that
    bypasses both the explicit service-account guard and the exclusion default."""
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    result = UserManagementService.list_users(
        mock_session,
        requesting_user_id="user-1",
        is_project_admin=False,
        filters=UserListFilters(user_type=""),
    )

    assert result.data == []
    assert mock_user_repo.query_users.call_args.kwargs["exclude_service_accounts"] is True
    assert mock_user_repo.count_users.call_args.kwargs["exclude_service_accounts"] is True


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_project_admin_lists_service_accounts_of_own_project(mock_user_repo, mock_user_project_repo, mock_session):
    """user_type=service_account combined with a project the caller administers reaches the query unchanged."""
    filters = UserListFilters(projects=["own"], user_type="service_account")
    own_project = MagicMock(project_name="own")
    mock_user_project_repo.get_admin_projects.return_value = [own_project]
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    UserManagementService.list_users(mock_session, requesting_user_id="pa-1", is_project_admin=True, filters=filters)

    assert mock_user_repo.query_users.call_args.args[2].user_type == "service_account"
    mock_user_project_repo.get_admin_projects.assert_called_once_with(mock_session, "pa-1")


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_non_privileged_plain_member_cannot_list_service_accounts_of_project(
    mock_user_repo, mock_user_project_repo, mock_session
):
    """A plain member of P (not a project admin of P) must not see P's service accounts."""
    filters = UserListFilters(projects=["own"], user_type="service_account")
    mock_user_project_repo.get_admin_projects.return_value = []

    with pytest.raises(ExtendedHTTPException) as exc_info:
        UserManagementService.list_users(
            mock_session, requesting_user_id="member-1", is_project_admin=False, filters=filters
        )

    assert exc_info.value.code == 403
    mock_user_repo.query_users.assert_not_called()


@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_admin_of_other_project_cannot_list_service_accounts_of_unadministered_project(
    mock_user_repo, mock_user_project_repo, mock_session
):
    """Admin of project A, plain member of project B, must not see B's service accounts."""
    filters = UserListFilters(projects=["B"], user_type="service_account")
    admin_project_a = MagicMock(project_name="A")
    mock_user_project_repo.get_admin_projects.return_value = [admin_project_a]

    with pytest.raises(ExtendedHTTPException) as exc_info:
        UserManagementService.list_users(
            mock_session, requesting_user_id="admin-of-a", is_project_admin=True, filters=filters
        )

    assert exc_info.value.code == 403
    mock_user_repo.query_users.assert_not_called()


@pytest.mark.parametrize("projects", [None, []])
def test_non_privileged_cannot_list_service_accounts_without_projects(mock_session, projects):
    """Unscoped service-account listing would expose every service account on the platform."""
    filters = UserListFilters(user_type="service_account", projects=projects)

    with pytest.raises(ExtendedHTTPException) as exc_info:
        UserManagementService.list_users(
            mock_session, requesting_user_id="user-1", is_project_admin=False, filters=filters
        )

    assert exc_info.value.code == 403
    assert "service accounts" in exc_info.value.message


@patch("codemie.service.user.user_management_service.user_repository")
def test_privileged_can_list_service_accounts_without_projects(mock_user_repo, mock_session):
    """Admin, maintainer and auditor may list service accounts platform-wide."""
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    result = UserManagementService.list_users(
        mock_session,
        requesting_user_id="admin-1",
        is_project_admin=True,
        is_privileged=True,
        filters=UserListFilters(user_type="service_account"),
    )

    assert result.data == []


# One definition of "active" in the response
# ===========================================


@pytest.mark.parametrize(
    ("is_active", "deleted_at", "expected"),
    [(True, None, True), (False, None, False), (True, "2026-01-01T00:00:00", False)],
    ids=["active", "inactive_flag_only", "half_marked_deleted_at_only"],
)
@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_list_response_marks_half_marked_record_as_deactivated(
    mock_user_repo, mock_user_project_repo, mock_session, is_active, deleted_at, expected
):
    user = MagicMock(
        id="u1",
        username="alice",
        email="alice@example.com",
        user_type="regular",
        is_active=is_active,
        deleted_at=deleted_at,
        is_admin=False,
        is_maintainer=False,
        is_auditor=False,
        auth_source="local",
        last_login_at=None,
        date=None,
    )
    user.name = "Alice"
    mock_user_repo.count_users.return_value = 1
    mock_user_repo.query_users.return_value = [user]
    mock_user_repo.fetch_projects_map.return_value = {}
    mock_user_repo.fetch_budget_assignments_map.return_value = {}
    mock_user_project_repo.filter_visible_projects_from_map.return_value = {}

    result = UserManagementService.list_users(mock_session, requesting_user_id="admin-1", is_project_admin=True)

    assert result.data[0].is_active is expected


@pytest.mark.parametrize(
    ("projects", "admin_of", "expected_exclude"),
    [
        (["own"], ["own"], False),
        (["own", "other"], ["own", "other"], False),
        (["own", "other"], ["own"], True),
        (["own"], [], True),
    ],
    ids=["admin_of_listed", "admin_of_all_listed", "admin_of_only_some", "plain_member"],
)
@patch("codemie.repository.user_project_repository.user_project_repository")
@patch("codemie.service.user.user_management_service.user_repository")
def test_service_accounts_excluded_by_default_unless_admin_of_every_listed_project(
    mock_user_repo, mock_user_project_repo, mock_session, projects, admin_of, expected_exclude
):
    """EPMCDME-16078: a project admin's default Members list (user_type unset) keeps the service accounts
    of projects they administer; every other non-privileged caller gets them excluded."""
    mock_user_project_repo.get_project_names_for_user.return_value = {"own", "other"}
    mock_user_project_repo.get_admin_projects.return_value = [MagicMock(project_name=p) for p in admin_of]
    mock_user_repo.count_users.return_value = 0
    mock_user_repo.query_users.return_value = []

    UserManagementService.list_users(
        mock_session, requesting_user_id="u-1", is_project_admin=True, filters=UserListFilters(projects=projects)
    )

    assert mock_user_repo.query_users.call_args.kwargs["exclude_service_accounts"] is expected_exclude
    assert mock_user_repo.count_users.call_args.kwargs["exclude_service_accounts"] is expected_exclude
