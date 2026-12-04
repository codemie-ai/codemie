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

"""Unit tests for user management router authorization (Story 17).

Tests project admin access to user list endpoint and continued restriction
of other admin endpoints to super admins only.

Code Review Addressed:
- Tests verify HTTP layer behavior properly
- Backward compatibility verified via route dependency inspection
- Uses User.is_applications_admin property consistently
- Removed broken test logic
"""

import pytest
from unittest.mock import patch, MagicMock

from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.user_management import UserRemapRequest
from codemie.rest_api.routers.user_management_router import list_users, remap_user, router
from codemie.rest_api.security.authentication import (
    admin_access_only,
    admin_or_maintainer_access_only,
)
from codemie.rest_api.security.user import User


@pytest.fixture
def super_admin_user():
    """Mock super admin user"""
    with patch.object(config, 'ENV', 'dev'):
        return User(
            id="super-admin",
            email="admin@example.com",
            username="admin",
            name="Super Admin",
            is_admin=True,
            project_names=["demo"],
            admin_project_names=[],
        )


@pytest.fixture
def project_admin_user():
    """Mock project admin user (not super admin, but admin of at least one project)"""
    with patch.object(config, 'ENV', 'dev'):
        return User(
            id="project-admin",
            email="padmin@example.com",
            username="padmin",
            name="Project Admin",
            is_admin=False,
            project_names=["project-a", "project-b"],
            admin_project_names=["project-a"],  # Admin of project-a
        )


@pytest.fixture
def regular_user():
    """Mock regular user (no admin privileges)"""
    with patch.object(config, 'ENV', 'dev'):
        return User(
            id="regular-user",
            email="user@example.com",
            username="user",
            name="Regular User",
            is_admin=False,
            project_names=["demo"],
            admin_project_names=[],  # Not admin of any project
        )


@pytest.fixture
def mock_request():
    """Mock FastAPI request with user in state"""
    request = MagicMock()
    return request


class TestUserListEndpoint:
    """Test GET /v1/admin/users endpoint authorization (Story 17)"""

    @patch("codemie.rest_api.routers.user_management_router.user_management_service")
    def test_project_admin_can_access_list(self, mock_service, project_admin_user):
        """AC: Project admin can access GET /v1/admin/users successfully (200 OK)"""
        mock_service.list_users_with_flow.return_value = {
            "data": [
                {
                    "id": "user1",
                    "email": "user1@example.com",
                    "username": "user1",
                    "name": "User 1",
                    "is_active": True,
                    "projects": [],
                }
            ],
            "pagination": {"total": 1, "page": 0, "per_page": 20},
        }

        result = list_users(
            page=0,
            per_page=20,
            search=None,
            filters=None,
            sort_by=None,
            sort_order="asc",
            user=project_admin_user,
        )

        assert result is not None
        assert "data" in result
        mock_service.list_users_with_flow.assert_called_once()

    @patch("codemie.rest_api.routers.user_management_router.user_management_service")
    def test_project_admin_sees_all_users(self, mock_service, project_admin_user):
        """AC: Project admin sees ALL users in the system (not filtered by project membership)

        Note: This test verifies the service is called with correct parameters.
        Actual filtering logic is tested in service layer tests.
        """

        # Mock returns users from different projects
        mock_service.list_users_with_flow.return_value = {
            "data": [
                {"id": "u1", "email": "u1@example.com", "projects": ["project-a"]},
                {"id": "u2", "email": "u2@example.com", "projects": ["project-b"]},
                {"id": "u3", "email": "u3@example.com", "projects": ["project-c"]},
            ],
            "pagination": {"total": 3, "page": 0, "per_page": 20},
        }

        result = list_users(
            page=0,
            per_page=20,
            search=None,
            filters=None,
            sort_by=None,
            sort_order="asc",
            user=project_admin_user,
        )

        # Service returns all users without filtering
        assert len(result["data"]) == 3
        # Verify no projects filter was applied
        call_kwargs = mock_service.list_users_with_flow.call_args[1]
        assert call_kwargs["filters"].projects is None

    @patch("codemie.rest_api.routers.user_management_router.user_management_service")
    def test_project_admin_can_search_users(self, mock_service, project_admin_user):
        """AC: Project admin can search users by email, username, name"""
        mock_service.list_users_with_flow.return_value = {
            "data": [{"id": "u1", "email": "john@example.com"}],
            "pagination": {"total": 1, "page": 0, "per_page": 20},
        }

        result = list_users(
            page=0,
            per_page=20,
            search="john",
            filters=None,
            sort_by=None,
            sort_order="asc",
            user=project_admin_user,
        )

        assert result is not None
        # Verify search and empty filters were passed to service
        call_kwargs = mock_service.list_users_with_flow.call_args[1]
        assert call_kwargs["search"] == "john"
        assert call_kwargs["filters"].projects is None
        assert call_kwargs["filters"].user_type is None
        assert call_kwargs["filters"].platform_role is None

    @patch("codemie.rest_api.routers.user_management_router.user_management_service")
    def test_project_admin_can_use_pagination(self, mock_service, project_admin_user):
        """AC: Project admin can use filters and pagination"""
        mock_service.list_users_with_flow.return_value = {
            "data": [],
            "pagination": {"total": 50, "page": 2, "per_page": 10},
        }

        result = list_users(
            page=2,
            per_page=10,
            search=None,
            filters='{"projects":["project-x"],"user_type":"regular"}',
            sort_by=None,
            sort_order="asc",
            user=project_admin_user,
        )

        assert result is not None
        # Verify pagination and filters were passed correctly
        call_args = mock_service.list_users_with_flow.call_args[1]
        assert call_args["page"] == 2
        assert call_args["per_page"] == 10
        assert call_args["filters"].projects == ["project-x"]
        assert call_args["filters"].user_type == "regular"

    @patch("codemie.rest_api.routers.user_management_router.user_management_service")
    def test_super_admin_access_unchanged(self, mock_service, super_admin_user):
        """AC: Super admin access is unchanged (full access)"""
        mock_service.list_users_with_flow.return_value = {
            "data": [],
            "pagination": {"total": 0, "page": 0, "per_page": 20},
        }

        result = list_users(
            page=0,
            per_page=20,
            search=None,
            filters=None,
            sort_by=None,
            sort_order="asc",
            user=super_admin_user,
        )

        assert result is not None
        mock_service.list_users_with_flow.assert_called_once()


class TestOtherEndpointsRemainSuperAdminOnly:
    """Test that other admin endpoints remain super-admin only (Story 17)"""

    @pytest.mark.asyncio
    @patch("codemie.rest_api.security.user.config")
    async def test_project_admin_cannot_access_admin_only_endpoints(
        self, mock_config, mock_request, project_admin_user
    ):
        """AC: Project admin receives 403 when calling admin_access_only dependency"""
        mock_config.ENV = "production"  # Override local dev environment
        mock_request.state.user = project_admin_user

        with pytest.raises(ExtendedHTTPException) as exc_info:
            await admin_access_only(mock_request)

        assert exc_info.value.code == 403
        assert "administrator or maintainer privileges" in exc_info.value.details

    @pytest.mark.asyncio
    @patch("codemie.rest_api.security.user.config")
    async def test_super_admin_retains_full_access(self, mock_config, mock_request, super_admin_user):
        """AC: Super admin can still access all admin endpoints"""
        # Ensure user management is enabled so is_admin returns is_admin
        mock_config.ENV = "test"  # Not local, to test actual logic
        mock_request.state.user = super_admin_user

        # Should not raise exception
        await admin_access_only(mock_request)


class TestBackwardCompatibility:
    """Test backward compatibility requirements (Story 17)"""

    def test_list_endpoint_uses_new_dependency(self):
        """AC: GET /v1/admin/users does not use admin_access_only (access control is in service layer)"""
        # Find the list_users route in the router
        list_users_route = None
        for route in router.routes:
            if (
                hasattr(route, "path")
                and route.path == "/v1/admin/users"
                and hasattr(route, "methods")
                and "GET" in route.methods
            ):
                list_users_route = route
                break

        assert list_users_route is not None, "list_users route not found"

        # Check that the route does NOT use admin_access_only (access control is in the service)
        dependencies = list_users_route.dependant.dependencies
        dependency_functions = [dep.call for dep in dependencies]

        assert admin_access_only not in dependency_functions, "list_users should NOT use admin_access_only"

    def test_other_endpoints_remain_super_admin_only(self):
        """AC: All other admin endpoints still use admin_access_only

        Verifies backward compatibility: Story 17 changed list endpoint, Story 18 changed user detail endpoint.
        """
        # Map of endpoint full paths to expected methods
        super_admin_only_endpoints = {
            "/v1/admin/users": ["POST"],  # create_user
            "/v1/admin/users/{user_id}": ["PUT", "DELETE"],  # update, deactivate (GET changed in Story 18)
            "/v1/admin/users/{user_id}/password": ["PUT"],  # admin_change_password
            "/v1/admin/users/{user_id}/reactivate": ["POST"],  # reactivate_user
            "/v1/admin/users/{user_id}/projects": ["POST"],  # add project access (GET changed for auditor)
            "/v1/admin/users/{user_id}/projects/{project_name}": ["PUT", "DELETE"],  # update, remove
            "/v1/admin/users/{user_id}/knowledge-bases": ["POST"],  # add KB access (GET changed for auditor)
            "/v1/admin/users/{user_id}/knowledge-bases/{kb_name}": ["DELETE"],  # remove KB access
        }

        for route in router.routes:
            if not hasattr(route, "path") or not hasattr(route, "methods"):
                continue

            path = route.path
            methods = route.methods

            # Skip endpoints changed in Story 17 and Story 18
            if path == "/v1/admin/users" and "GET" in methods:
                continue
            if path == "/v1/admin/users/{user_id}" and "GET" in methods:
                continue  # Story 18: user detail endpoint uses project_admin_or_admin_user_detail_access
            if path == "/v1/admin/users/{user_id}/projects" and "GET" in methods:
                continue  # EPMCDME-10930: auditor read access, uses admin_or_maintainer_or_auditor_access
            if path == "/v1/admin/users/{user_id}/knowledge-bases" and "GET" in methods:
                continue  # EPMCDME-10930: auditor read access, uses admin_or_maintainer_or_auditor_access

            # Check if this is a super-admin-only endpoint
            for expected_path, expected_methods in super_admin_only_endpoints.items():
                if path == expected_path:
                    for method in methods:
                        if method in expected_methods:
                            # This endpoint should use admin_access_only
                            dependencies = route.dependant.dependencies
                            dependency_functions = [dep.call for dep in dependencies]

                            assert (
                                admin_access_only in dependency_functions
                            ), f"{method} {path} should use admin_access_only"


class TestUserListPrivilegeFlag:
    """EPMCDME-16078: router tells the service whether the caller may list any project."""

    @staticmethod
    def _user(**overrides):
        with patch.object(config, 'ENV', 'dev'):
            return User(
                id="u1",
                email="u1@example.com",
                username="u1",
                name="U1",
                project_names=["project-a"],
                admin_project_names=[],
                **overrides,
            )

    @pytest.mark.parametrize(
        "overrides,expected",
        [
            ({"is_admin": True}, True),
            ({"is_maintainer": True}, True),
            ({"is_auditor": True}, True),
            ({"admin_project_names": ["project-a"]}, False),
            ({}, False),
        ],
        ids=["admin", "maintainer", "auditor", "project_admin", "regular"],
    )
    @patch("codemie.rest_api.routers.user_management_router.user_management_service")
    def test_is_privileged_passed_to_service(self, mock_service, overrides, expected):
        user = self._user(**{k: v for k, v in overrides.items() if k != "admin_project_names"})
        if "admin_project_names" in overrides:
            user.admin_project_names = overrides["admin_project_names"]

        list_users(page=0, per_page=20, search=None, filters=None, sort_by=None, sort_order="asc", user=user)

        assert mock_service.list_users_with_flow.call_args[1]["is_privileged"] is expected


class TestRemapUserEndpoint:
    """Test POST /v1/admin/users/remap endpoint (EPMCDME-16560)."""

    @pytest.mark.asyncio
    @patch("codemie.rest_api.security.user.config")
    async def test_remap_user_requires_superadmin(self, mock_config, mock_request, project_admin_user):
        """AC: a non-admin (project-admin-only) caller is rejected by the route's own dependency."""
        mock_config.ENV = "production"
        mock_request.state.user = project_admin_user

        remap_route = next(
            route
            for route in router.routes
            if getattr(route, "path", None) == "/v1/admin/users/remap" and "POST" in getattr(route, "methods", set())
        )
        dependency_functions = [dep.call for dep in remap_route.dependant.dependencies]
        assert admin_access_only in dependency_functions, "POST /remap should use admin_access_only"
        assert admin_or_maintainer_access_only not in dependency_functions

        with pytest.raises(ExtendedHTTPException) as exc_info:
            await admin_access_only(mock_request)
        assert exc_info.value.code == 403

    @patch("codemie.rest_api.routers.user_management_router.UserRemapService")
    def test_remap_user_delegates_to_service(self, mock_remap_service, super_admin_user):
        """AC: the route only validates the feature flag and delegates all logic to UserRemapService."""
        mock_remap_service.remap_user_flow.return_value = {"id": "new-1"}

        data = UserRemapRequest(old_user_id="old-1", new_user_id="new-1")

        result = remap_user(data=data, user=super_admin_user, _=None)

        mock_remap_service.remap_user_flow.assert_called_once_with("old-1", "new-1", super_admin_user)
        assert result == {"id": "new-1"}


class TestUserRemapRequestValidation:
    """CR-001: remap request ids must be non-empty and not whitespace-only (EPMCDME-16560)."""

    @pytest.mark.parametrize("field", ["old_user_id", "new_user_id"])
    @pytest.mark.parametrize("value", ["", "   ", "\t\n"])
    def test_blank_ids_are_rejected(self, field, value):
        from pydantic import ValidationError

        payload = {"old_user_id": "old-1", "new_user_id": "new-1", field: value}
        with pytest.raises(ValidationError):
            UserRemapRequest(**payload)

    def test_request_accepts_only_the_two_ids(self):
        data = UserRemapRequest(old_user_id="old-1", new_user_id="new-1")
        assert set(UserRemapRequest.model_fields) == {"old_user_id", "new_user_id"}
        assert (data.old_user_id, data.new_user_id) == ("old-1", "new-1")


class TestRemapAdminGate:
    """CR-002: remap is gated on is_admin alone (superadmin). Maintainers resolve to is_admin=True and pass."""

    @pytest.mark.asyncio
    @patch("codemie.rest_api.security.user.config")
    async def test_bootstrapped_superadmin_admin_and_maintainer_passes_remap_gate(self, mock_config, mock_request):
        mock_config.ENV = "production"
        mock_request.state.user = User(
            id="bootstrap-admin",
            email="admin@example.com",
            username="admin",
            name="System Administrator",
            is_admin=True,
            is_maintainer=True,
        )

        await admin_access_only(mock_request)

    @pytest.mark.asyncio
    @patch("codemie.rest_api.security.user.config")
    async def test_user_without_admin_flag_gets_403_on_remap(self, mock_config, mock_request):
        mock_config.ENV = "production"
        mock_request.state.user = User(
            id="plain-user",
            email="plain@example.com",
            username="plain",
            name="Plain",
            is_admin=False,
            is_maintainer=False,
        )

        with pytest.raises(ExtendedHTTPException) as exc_info:
            await admin_access_only(mock_request)

        assert exc_info.value.code == 403

    @pytest.mark.asyncio
    @patch("codemie.rest_api.security.user.config")
    async def test_admin_passes_remap_gate(self, mock_config, mock_request, super_admin_user):
        mock_config.ENV = "production"
        mock_request.state.user = super_admin_user

        await admin_access_only(mock_request)

    @pytest.mark.asyncio
    @patch("codemie.rest_api.security.user.config")
    async def test_project_admin_gets_403_on_remap(self, mock_config, mock_request, project_admin_user):
        mock_config.ENV = "production"
        mock_request.state.user = project_admin_user

        with pytest.raises(ExtendedHTTPException) as exc_info:
            await admin_access_only(mock_request)

        assert exc_info.value.code == 403
