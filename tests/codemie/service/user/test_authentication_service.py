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

"""Unit tests for AuthenticationService

Tests authentication flows including:
- Local authentication (email/password)
- IDP user creation and profile sync
- Persistent authentication (session mode)
- Dev header authentication
- Complete login flows
"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from codemie.configs import config  # noqa: F401 (used in test_build_security_user patch)
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.user_management import UserDB, UserProject
from codemie.rest_api.security import user as security_user
from codemie.service.activity.activity_models import UserManagementEvent
from codemie.service.user.authentication_service import AuthenticationService, clear_auth_token_cache
from tests.codemie.configs.provisioning_clients_support import CLIENT_USER_ID, make_client, registered_clients


@pytest.fixture(autouse=True)
def _clear_auth_cache():
    """Clear auth token cache before each test to prevent cross-test state leakage."""
    clear_auth_token_cache()
    yield
    clear_auth_token_cache()


def _make_async_session_cm(mock_session):
    """Create an async context manager mock that yields mock_session."""
    cm = AsyncMock()
    cm.__aenter__.return_value = mock_session
    cm.__aexit__.return_value = False
    return cm


class TestAuthenticateLocal:
    """Tests for authenticate_local() method"""

    @pytest.mark.asyncio
    async def test_authenticate_local_success(self):
        """Valid credentials authenticate successfully"""
        # Arrange
        session = AsyncMock()
        email = "test@example.com"
        password = "ValidPassword123"
        user_id = str(uuid4())

        mock_user = UserDB(
            id=user_id,
            username="testuser",
            email=email,
            password_hash="$argon2id$v=19$m=65536,t=3,p=4$hash",
            is_active=True,
            email_verified=True,
            deleted_at=None,
        )

        with (
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch("codemie.service.password_service.password_service") as mock_pwd_service,
        ):
            mock_user_repo.aget_by_email = AsyncMock(return_value=mock_user)
            mock_pwd_service.verify_password = MagicMock(return_value=True)
            mock_pwd_service.needs_rehash = MagicMock(return_value=False)
            mock_user_repo.aupdate_last_login = AsyncMock()

            # Act
            result = await AuthenticationService.authenticate_local(session, email, password)

            # Assert
            assert result == mock_user
            mock_user_repo.aget_by_email.assert_called_once_with(session, email)
            mock_pwd_service.verify_password.assert_called_once_with(mock_user.password_hash, password)
            mock_user_repo.aupdate_last_login.assert_called_once_with(session, user_id)

    @pytest.mark.asyncio
    async def test_authenticate_local_user_not_found(self):
        """Raises 401 when user does not exist"""
        # Arrange
        session = AsyncMock()
        email = "nonexistent@example.com"
        password = "password"

        with patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo:
            mock_user_repo.aget_by_email = AsyncMock(return_value=None)

            # Act & Assert
            with pytest.raises(ExtendedHTTPException) as exc_info:
                await AuthenticationService.authenticate_local(session, email, password)

            assert exc_info.value.code == 401
            assert exc_info.value.message == "Invalid email or password"

    @pytest.mark.asyncio
    async def test_authenticate_local_no_password_hash(self):
        """Raises 401 when user has no password hash (IDP user)"""
        # Arrange
        session = AsyncMock()
        email = "idp@example.com"
        password = "password"

        mock_user = UserDB(
            id=str(uuid4()),
            username="idpuser",
            email=email,
            password_hash=None,  # IDP user
            is_active=True,
            email_verified=True,
        )

        with patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo:
            mock_user_repo.aget_by_email = AsyncMock(return_value=mock_user)

            # Act & Assert
            with pytest.raises(ExtendedHTTPException) as exc_info:
                await AuthenticationService.authenticate_local(session, email, password)

            assert exc_info.value.code == 401
            assert exc_info.value.message == "Invalid email or password"

    @pytest.mark.asyncio
    async def test_authenticate_local_wrong_password(self):
        """Raises 401 when password is incorrect"""
        # Arrange
        session = AsyncMock()
        email = "test@example.com"
        password = "WrongPassword"
        user_id = str(uuid4())

        mock_user = UserDB(
            id=user_id,
            username="testuser",
            email=email,
            password_hash="$argon2id$v=19$m=65536,t=3,p=4$hash",
            is_active=True,
            email_verified=True,
        )

        with (
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch("codemie.service.password_service.password_service") as mock_pwd_service,
            patch("codemie.service.user.authentication_service.logger") as mock_logger,
        ):
            mock_user_repo.aget_by_email = AsyncMock(return_value=mock_user)
            mock_pwd_service.verify_password = MagicMock(return_value=False)

            # Act & Assert
            with pytest.raises(ExtendedHTTPException) as exc_info:
                await AuthenticationService.authenticate_local(session, email, password)

            assert exc_info.value.code == 401
            assert exc_info.value.message == "Invalid email or password"
            # Verify failed login logged
            mock_logger.warning.assert_called_once()
            log_call = mock_logger.warning.call_args[0][0]
            assert "login_failed" in log_call
            assert f"target_user_id={user_id}" in log_call
            assert "domain=user_management" in log_call

    @pytest.mark.asyncio
    async def test_authenticate_local_inactive_user(self):
        """Raises 401 when user is inactive"""
        # Arrange
        session = AsyncMock()
        email = "inactive@example.com"
        password = "password"

        mock_user = UserDB(
            id=str(uuid4()),
            username="inactive",
            email=email,
            password_hash="$argon2id$v=19$m=65536,t=3,p=4$hash",
            is_active=False,  # Inactive
            email_verified=True,
        )

        with (
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch("codemie.service.password_service.password_service") as mock_pwd_service,
        ):
            mock_user_repo.aget_by_email = AsyncMock(return_value=mock_user)
            mock_pwd_service.verify_password = MagicMock(return_value=True)

            # Act & Assert
            with pytest.raises(ExtendedHTTPException) as exc_info:
                await AuthenticationService.authenticate_local(session, email, password)

            assert exc_info.value.code == 401
            assert exc_info.value.message == "Account is deactivated"

    @pytest.mark.asyncio
    async def test_authenticate_local_email_not_verified(self):
        """Raises 401 when email is not verified"""
        # Arrange
        session = AsyncMock()
        email = "unverified@example.com"
        password = "password"

        mock_user = UserDB(
            id=str(uuid4()),
            username="unverified",
            email=email,
            password_hash="$argon2id$v=19$m=65536,t=3,p=4$hash",
            is_active=True,
            email_verified=False,  # Not verified
        )

        with (
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch("codemie.service.password_service.password_service") as mock_pwd_service,
        ):
            mock_user_repo.aget_by_email = AsyncMock(return_value=mock_user)
            mock_pwd_service.verify_password = MagicMock(return_value=True)

            # Act & Assert
            with pytest.raises(ExtendedHTTPException) as exc_info:
                await AuthenticationService.authenticate_local(session, email, password)

            assert exc_info.value.code == 401
            assert exc_info.value.message == "Email not verified"

    @pytest.mark.asyncio
    async def test_authenticate_local_rehash_password(self):
        """Triggers password rehash when needed"""
        # Arrange
        session = AsyncMock()
        email = "test@example.com"
        password = "ValidPassword123"
        user_id = str(uuid4())
        new_hash = "$argon2id$v=19$m=131072,t=4,p=8$newhash"

        mock_user = UserDB(
            id=user_id,
            username="testuser",
            email=email,
            password_hash="$argon2id$v=19$m=65536,t=2,p=2$oldhash",  # Outdated params
            is_active=True,
            email_verified=True,
        )

        with (
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch("codemie.service.password_service.password_service") as mock_pwd_service,
        ):
            mock_user_repo.aget_by_email = AsyncMock(return_value=mock_user)
            mock_pwd_service.verify_password = MagicMock(return_value=True)
            mock_pwd_service.needs_rehash = MagicMock(return_value=True)
            mock_pwd_service.hash_password = MagicMock(return_value=new_hash)
            mock_user_repo.aupdate = AsyncMock()
            mock_user_repo.aupdate_last_login = AsyncMock()

            # Act
            await AuthenticationService.authenticate_local(session, email, password)

            # Assert
            mock_pwd_service.needs_rehash.assert_called_once_with(mock_user.password_hash)
            mock_pwd_service.hash_password.assert_called_once_with(password)
            mock_user_repo.aupdate.assert_called_once_with(session, user_id, password_hash=new_hash)


class TestLoadUserForAuth:
    """Tests for load_user_for_auth() method"""

    @pytest.mark.asyncio
    async def test_load_user_for_auth_found(self):
        """Returns security.User with relationships when user exists"""
        # Arrange
        session = AsyncMock()
        user_id = str(uuid4())

        mock_user = UserDB(
            id=user_id,
            username="testuser",
            name="Test User",
            email="test@example.com",
            picture="https://example.com/pic.jpg",
            user_type="human",
            is_admin=False,
        )

        mock_projects = [
            UserProject(user_id=user_id, project_name="project1", is_project_admin=True),
            UserProject(user_id=user_id, project_name="project2", is_project_admin=False),
        ]

        mock_kbs = [
            MagicMock(kb_name="kb1"),
            MagicMock(kb_name="kb2"),
        ]

        with (
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.user.authentication_service.user_kb_repository") as mock_kb_repo,
            # ENV=local (pytest.ini) makes every User an admin; assert the DB value instead.
            patch.object(config, "ENV", "dev"),
        ):
            mock_user_repo.aget_active_by_id = AsyncMock(return_value=mock_user)
            mock_proj_repo.aget_by_user_id = AsyncMock(return_value=mock_projects)
            mock_kb_repo.aget_by_user_id = AsyncMock(return_value=mock_kbs)

            # Act
            result = await AuthenticationService.load_user_for_auth(session, user_id)

            # Assert
            assert isinstance(result, security_user.User)
            assert result.id == user_id
            assert result.username == "testuser"
            assert result.email == "test@example.com"
            assert result.project_names == ["project1", "project2"]
            assert result.admin_project_names == ["project1"]
            assert result.knowledge_bases == ["kb1", "kb2"]
            assert result.is_admin is False

    @pytest.mark.asyncio
    async def test_load_user_for_auth_populates_default_project(self):
        """default_project is derived from the UserProject row with is_default=True."""
        session = AsyncMock()
        user_id = str(uuid4())

        mock_user = UserDB(
            id=user_id,
            username="testuser",
            name="Test User",
            email="test@example.com",
            picture="",
            user_type="human",
            is_admin=False,
        )
        mock_projects = [
            UserProject(user_id=user_id, project_name="project1", is_project_admin=True, is_default=False),
            UserProject(user_id=user_id, project_name="project2", is_project_admin=False, is_default=True),
        ]

        with (
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.user.authentication_service.user_kb_repository") as mock_kb_repo,
        ):
            mock_user_repo.aget_active_by_id = AsyncMock(return_value=mock_user)
            mock_proj_repo.aget_by_user_id = AsyncMock(return_value=mock_projects)
            mock_kb_repo.aget_by_user_id = AsyncMock(return_value=[])

            result = await AuthenticationService.load_user_for_auth(session, user_id)

            assert result.default_project == "project2"

    @pytest.mark.asyncio
    async def test_load_user_for_auth_no_default_project_set(self):
        """No stored default: default_project falls back to the only membership (EPMCDME-15738)."""
        session = AsyncMock()
        user_id = str(uuid4())

        mock_user = UserDB(
            id=user_id,
            username="testuser",
            name="Test User",
            email="test@example.com",
            picture="",
            user_type="human",
            is_admin=False,
        )
        mock_projects = [
            UserProject(user_id=user_id, project_name="project1", is_project_admin=True, is_default=False),
        ]

        with (
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.user.authentication_service.user_kb_repository") as mock_kb_repo,
        ):
            mock_user_repo.aget_active_by_id = AsyncMock(return_value=mock_user)
            mock_proj_repo.aget_by_user_id = AsyncMock(return_value=mock_projects)
            mock_kb_repo.aget_by_user_id = AsyncMock(return_value=[])

            result = await AuthenticationService.load_user_for_auth(session, user_id)

            assert result.default_project == "project1"

    @pytest.mark.asyncio
    async def test_load_user_for_auth_not_found(self):
        """Returns None when user does not exist"""
        # Arrange
        session = AsyncMock()
        user_id = str(uuid4())

        with patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo:
            mock_user_repo.aget_active_by_id = AsyncMock(return_value=None)

            # Act
            result = await AuthenticationService.load_user_for_auth(session, user_id)

            # Assert
            assert result is None


class TestCreateUserFromIdp:
    """Tests for create_user_from_idp() method"""

    @pytest.mark.asyncio
    async def test_create_user_from_idp_success(self):
        """Creates user from IDP with projects and KBs"""
        # Arrange
        session = AsyncMock()
        user_id = str(uuid4())

        idp_user = security_user.User(
            id=user_id,
            username="idpuser",
            name="IDP User",
            email="idp@example.com",
            picture="https://idp.com/pic.jpg",
            user_type="human",
            roles=[],
            project_names=["project1", "project2"],
            admin_project_names=["project1"],
            knowledge_bases=["kb1"],
            is_admin=False,
        )

        mock_created_user = UserDB(
            id=user_id,
            email="idp@example.com",
            username="idpuser",
            name="IDP User",
            picture="https://idp.com/pic.jpg",
            user_type="human",
            auth_source="keycloak",
            email_verified=True,
            is_active=True,
            is_admin=False,
        )

        with (
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.user.authentication_service.user_kb_repository") as mock_kb_repo,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._ensure_projects_exist",
                new_callable=AsyncMock,
            ) as mock_ensure,
            patch("codemie.service.user.authentication_service.config") as mock_config,
        ):
            mock_config.IDP_MANAGED_ENABLED = False
            mock_config.IDP_PROVIDER = "keycloak"
            mock_config.ADMIN_USER_ID = "admin-id"
            mock_config.ADMIN_ROLE_NAME = "SuperAdmin"

            mock_user_repo.acreate = AsyncMock(return_value=mock_created_user)
            mock_proj_repo.aadd_project = AsyncMock()
            mock_kb_repo.aadd_kb = AsyncMock()

            # Act
            result = await AuthenticationService.create_user_from_idp(session, idp_user)

            # Assert
            assert result == mock_created_user
            mock_user_repo.acreate.assert_called_once()
            # Verify projects added
            assert mock_proj_repo.aadd_project.call_count == 2
            mock_proj_repo.aadd_project.assert_any_call(session, user_id, "project1", True)
            mock_proj_repo.aadd_project.assert_any_call(session, user_id, "project2", False)
            # Verify KB added
            mock_kb_repo.aadd_kb.assert_called_once_with(session, user_id, "kb1")
            # Verify projects ensured
            mock_ensure.assert_called_once_with(["project1", "project2", "idp@example.com"])

    @pytest.mark.asyncio
    async def test_create_user_from_idp_emits_user_created_event_as_system(self):
        """First-login account provisioning has no human actor and no project context."""
        # Arrange
        session = AsyncMock()
        user_id = str(uuid4())

        idp_user = security_user.User(
            id=user_id,
            username="idpuser",
            name="IDP User",
            email="idp@example.com",
            user_type="human",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        mock_created_user = UserDB(
            id=user_id,
            email="idp@example.com",
            username="idpuser",
            name="IDP User",
            user_type="human",
            auth_source="keycloak",
            email_verified=True,
            is_active=True,
            is_admin=False,
        )

        with (
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.user.authentication_service.user_kb_repository") as mock_kb_repo,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._ensure_projects_exist",
                new_callable=AsyncMock,
            ),
            patch("codemie.service.user.authentication_service.config") as mock_config,
            patch("codemie.service.user.authentication_service.activity_event_repository") as mock_activity,
        ):
            mock_config.IDP_PROVIDER = "keycloak"
            mock_config.ADMIN_USER_ID = "admin-id"
            mock_config.ADMIN_ROLE_NAME = "SuperAdmin"

            mock_user_repo.acreate = AsyncMock(return_value=mock_created_user)
            mock_proj_repo.aadd_project = AsyncMock()
            mock_kb_repo.aadd_kb = AsyncMock()
            mock_activity.async_insert = AsyncMock()

            # Act
            await AuthenticationService.create_user_from_idp(session, idp_user)

            # Assert
            mock_activity.async_insert.assert_called_once()
            event_dto = mock_activity.async_insert.call_args[0][0]
            assert event_dto.entity_label == mock_created_user.name
            assert event_dto.project_name is None
            assert (event_dto.actor_id, event_dto.actor_email, event_dto.actor_display_name) == (None, None, None)

    @pytest.mark.asyncio
    async def test_create_user_from_idp_invalid_uuid(self):
        """Raises 422 when user_id is not a valid UUID"""
        # Arrange
        session = AsyncMock()

        idp_user = security_user.User(
            id="not-a-uuid",  # Invalid UUID
            username="idpuser",
            name="IDP User",
            email="idp@example.com",
            user_type="human",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            await AuthenticationService.create_user_from_idp(session, idp_user)

        assert exc_info.value.code == 422
        assert "User ID must be a valid UUID" in exc_info.value.message

    @pytest.mark.asyncio
    async def test_create_user_from_idp_admin_role(self):
        """Sets is_admin=True when user has admin role"""
        # Arrange
        session = AsyncMock()
        user_id = str(uuid4())

        idp_user = security_user.User(
            id=user_id,
            username="admin",
            name="Admin User",
            email="admin@example.com",
            user_type="human",
            roles=["SuperAdmin"],  # Admin role
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        with (
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch("codemie.service.user.authentication_service.user_project_repository"),
            patch("codemie.service.user.authentication_service.user_kb_repository"),
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._ensure_projects_exist",
                new_callable=AsyncMock,
            ),
            patch("codemie.service.user.authentication_service.config") as mock_config,
        ):
            mock_config.IDP_MANAGED_ENABLED = False
            mock_config.IDP_PROVIDER = "keycloak"
            mock_config.ADMIN_USER_ID = "other-id"
            mock_config.ADMIN_ROLE_NAME = "SuperAdmin"

            # Capture the user passed to acreate
            created_user = None

            def capture_create(sess, user):
                nonlocal created_user
                created_user = user
                return AsyncMock(return_value=user)()

            mock_user_repo.acreate = AsyncMock(side_effect=lambda sess, user: user)

            # Act
            await AuthenticationService.create_user_from_idp(session, idp_user)

            # Assert
            call_args = mock_user_repo.acreate.call_args[0]
            created_user = call_args[1]
            assert created_user.is_admin is True

    @pytest.mark.asyncio
    async def test_create_user_from_idp_service_account(self):
        """Persists user_type='service_account' on first-login user creation"""
        # Arrange
        session = AsyncMock()
        user_id = str(uuid4())

        idp_user = security_user.User(
            id=user_id,
            username="svc-account",
            name="Service Account",
            email="svc-account@example.com",
            user_type="service_account",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        with (
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch("codemie.service.user.authentication_service.user_project_repository"),
            patch("codemie.service.user.authentication_service.user_kb_repository"),
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._ensure_projects_exist",
                new_callable=AsyncMock,
            ),
            patch("codemie.service.user.authentication_service.config") as mock_config,
        ):
            mock_config.IDP_MANAGED_ENABLED = False
            mock_config.IDP_PROVIDER = "keycloak"
            mock_config.ADMIN_USER_ID = "other-id"
            mock_config.ADMIN_ROLE_NAME = "SuperAdmin"

            mock_user_repo.acreate = AsyncMock(side_effect=lambda sess, user: user)

            # Act
            await AuthenticationService.create_user_from_idp(session, idp_user)

            # Assert
            call_args = mock_user_repo.acreate.call_args[0]
            created_user = call_args[1]
            assert created_user.user_type == "service_account"

    @staticmethod
    async def _create_and_capture_ensure_call(idp_user, extra_patches=()):
        session = AsyncMock()
        db_user_holder = {}

        def _acreate(sess, user):
            db_user_holder["user"] = user
            return user

        with (
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.user.authentication_service.user_kb_repository"),
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._ensure_projects_exist",
                new_callable=AsyncMock,
            ) as mock_ensure,
            patch("codemie.service.user.authentication_service.config") as mock_config,
        ):
            mock_config.IDP_PROVIDER = "keycloak"
            mock_config.IDP_MANAGED_ENABLED = False
            mock_config.ADMIN_USER_ID = "other-id"
            mock_config.ADMIN_ROLE_NAME = "SuperAdmin"
            mock_user_repo.acreate = AsyncMock(side_effect=_acreate)
            mock_proj_repo.aadd_project = AsyncMock()

            for ctx in extra_patches:
                ctx.__enter__()
            try:
                await AuthenticationService.create_user_from_idp(session, idp_user)
            finally:
                for ctx in reversed(extra_patches):
                    ctx.__exit__(None, None, None)

            return mock_ensure, mock_proj_repo

    @staticmethod
    def _idp_user(user_type, user_id=None, project_names=None):
        return security_user.User(
            id=user_id or str(uuid4()),
            username="acct",
            name="Account",
            email="acct@example.com",
            user_type=user_type,
            roles=[],
            project_names=["project1"] if project_names is None else project_names,
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("user_type", ["service_account", "external"])
    async def test_create_user_from_idp_skips_email_project_for_excluded_type(self, user_type):
        idp_user = self._idp_user(user_type)

        mock_ensure, _ = await self._create_and_capture_ensure_call(idp_user)

        mock_ensure.assert_called_once_with(["project1"])

    @pytest.mark.asyncio
    async def test_create_user_from_idp_skips_email_project_for_provisioning_client(self):
        idp_user = self._idp_user("regular", user_id=CLIENT_USER_ID)

        mock_ensure, _ = await self._create_and_capture_ensure_call(
            idp_user, extra_patches=(registered_clients(make_client()),)
        )

        mock_ensure.assert_called_once_with(["project1"])

    @pytest.mark.asyncio
    async def test_create_user_from_idp_ensures_email_project_for_regular(self):
        idp_user = self._idp_user("regular")

        mock_ensure, _ = await self._create_and_capture_ensure_call(idp_user)

        mock_ensure.assert_called_once_with(["project1", "acct@example.com"])

    @pytest.mark.asyncio
    async def test_create_user_from_idp_service_account_email_in_project_names(self):
        idp_user = self._idp_user("service_account", project_names=["acct@example.com"])

        mock_ensure, mock_proj_repo = await self._create_and_capture_ensure_call(idp_user)

        mock_ensure.assert_called_once_with(["acct@example.com"])
        mock_proj_repo.aadd_project.assert_called_once()
        assert mock_proj_repo.aadd_project.call_args[0][2] == "acct@example.com"


class TestEnsureProjectsExist:
    """Tests for _ensure_projects_exist() method"""

    @pytest.mark.asyncio
    async def test_creates_each_name_and_commits(self):
        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.application_repository") as mock_app_repo,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_app_repo.aget_or_create = AsyncMock()

            await AuthenticationService._ensure_projects_exist(["a", "b"])

        assert mock_app_repo.aget_or_create.await_count == 2
        mock_app_repo.aget_or_create.assert_any_await(mock_session, "a")
        mock_app_repo.aget_or_create.assert_any_await(mock_session, "b")
        mock_session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_per_name_failure_is_swallowed(self):
        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.application_repository") as mock_app_repo,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_app_repo.aget_or_create = AsyncMock(side_effect=[RuntimeError("boom"), None])

            await AuthenticationService._ensure_projects_exist(["a", "b"])

        assert mock_app_repo.aget_or_create.await_count == 2
        mock_app_repo.aget_or_create.assert_any_await(mock_session, "b")
        mock_session.commit.assert_awaited_once()


class TestSyncIdpUserProfile:
    """Tests for sync_idp_user_profile() method"""

    @pytest.mark.asyncio
    async def test_sync_idp_user_profile_updates_changed_fields(self):
        """Updates email, name, and picture when changed"""
        # Arrange
        session = AsyncMock()
        user_id = str(uuid4())

        db_user = UserDB(
            id=user_id,
            email="old@example.com",
            name="Old Name",
            picture="https://old.com/pic.jpg",
            username="user",
        )

        idp_user = security_user.User(
            id=user_id,
            username="user",
            name="New Name",
            email="new@example.com",
            picture="https://new.com/pic.jpg",
            user_type="human",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        with patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo:
            mock_user_repo.aupdate = AsyncMock(return_value=db_user)

            # Act
            await AuthenticationService.sync_idp_user_profile(session, db_user, idp_user)

            # Assert
            mock_user_repo.aupdate.assert_called_once_with(
                session,
                user_id,
                email="new@example.com",
                name="New Name",
                picture="https://new.com/pic.jpg",
            )

    @pytest.mark.asyncio
    async def test_sync_idp_user_profile_no_changes(self):
        """Does not update when no changes detected"""
        # Arrange
        session = AsyncMock()
        user_id = str(uuid4())

        db_user = UserDB(
            id=user_id,
            email="same@example.com",
            name="Same Name",
            picture="https://same.com/pic.jpg",
            username="user",
        )

        idp_user = security_user.User(
            id=user_id,
            username="user",
            name="Same Name",
            email="same@example.com",
            picture="https://same.com/pic.jpg",
            user_type="human",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        with patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo:
            mock_user_repo.aupdate = AsyncMock()

            # Act
            result = await AuthenticationService.sync_idp_user_profile(session, db_user, idp_user)

            # Assert
            mock_user_repo.aupdate.assert_not_called()
            assert result == db_user


class TestBuildSecurityUser:
    """Tests for _build_security_user() method"""

    def test_build_security_user(self):
        """Builds security.User from DB user with correct field mapping"""
        # Arrange
        user_id = str(uuid4())
        auth_token = "test-token-123"

        db_user = UserDB(
            id=user_id,
            username="testuser",
            name="Test User",
            email="test@example.com",
            picture="https://example.com/pic.jpg",
            user_type="human",
            is_admin=True,
        )

        # Act - patch config so resolve_is_admin preserves the passed is_admin=True value
        with patch.object(config, "ENV", "dev"):
            result = AuthenticationService._build_security_user(db_user, auth_token)

        # Assert
        assert isinstance(result, security_user.User)
        assert result.id == user_id
        assert result.username == "testuser"
        assert result.name == "Test User"
        assert result.email == "test@example.com"
        assert result.picture == "https://example.com/pic.jpg"
        assert result.user_type == "human"
        assert result.is_admin is True
        assert result.auth_token == auth_token
        # Relationships empty (populated later)
        assert result.project_names == []
        assert result.admin_project_names == []
        assert result.knowledge_bases == []
        assert result.roles == []


class TestValidateUserIdUuid:
    """Tests for _validate_user_id_uuid() method"""

    def test_validate_user_id_uuid_valid(self):
        """No exception for valid UUID"""
        # Arrange
        valid_uuid = str(uuid4())

        # Act & Assert (no exception)
        AuthenticationService._validate_user_id_uuid(valid_uuid)

    def test_validate_user_id_uuid_invalid(self):
        """Raises 422 for invalid UUID"""
        # Arrange
        invalid_uuid = "not-a-uuid"

        # Act & Assert
        with pytest.raises(ExtendedHTTPException) as exc_info:
            AuthenticationService._validate_user_id_uuid(invalid_uuid)

        assert exc_info.value.code == 422
        assert "User ID must be a valid UUID" in exc_info.value.message


class TestAuthenticatePersistentUser:
    """Tests for authenticate_persistent_user() method"""

    @pytest.mark.asyncio
    async def test_authenticate_persistent_user_existing(self):
        """Loads existing user with profile sync"""
        # Arrange
        user_id = str(uuid4())
        auth_token = "token-123"

        db_user = UserDB(
            id=user_id,
            email="test@example.com",
            username="testuser",
            name="Test User",
            is_active=True,
            deleted_at=None,
        )

        idp_user = security_user.User(
            id=user_id,
            username="testuser",
            name="Test User",
            email="test@example.com",
            user_type="human",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._sync_existing_user",
                new_callable=AsyncMock,
            ) as mock_sync,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._finalize_authentication",
                new_callable=AsyncMock,
            ) as mock_finalize,
            patch("codemie.service.user.authentication_service.config") as mock_config,
        ):
            mock_config.IDP_PROVIDER = "keycloak"
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_id = AsyncMock(return_value=db_user)
            mock_sync.return_value = "test@example.com"

            expected_user = security_user.User(
                id=user_id,
                username="testuser",
                name="Test User",
                email="test@example.com",
                user_type="human",
                roles=[],
                project_names=["project1"],
                admin_project_names=[],
                knowledge_bases=[],
                is_admin=False,
                auth_token=auth_token,
            )
            mock_finalize.return_value = expected_user

            # Act
            result = await AuthenticationService.authenticate_persistent_user(user_id, idp_user, auth_token)

            # Assert
            assert result == expected_user
            mock_user_repo.aget_by_id.assert_called_once_with(mock_session, user_id)
            mock_sync.assert_called_once_with(mock_session, db_user, idp_user)
            mock_session.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_authenticate_persistent_user_first_login(self):
        """Creates user on first login"""
        # Arrange
        user_id = str(uuid4())
        auth_token = "token-123"

        idp_user = security_user.User(
            id=user_id,
            username="newuser",
            name="New User",
            email="new@example.com",
            user_type="human",
            roles=[],
            project_names=["project1"],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        created_user = UserDB(
            id=user_id,
            email="new@example.com",
            username="newuser",
            name="New User",
            is_active=True,
            deleted_at=None,
        )

        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._create_first_login_user",
                new_callable=AsyncMock,
            ) as mock_create,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._finalize_authentication",
                new_callable=AsyncMock,
            ) as mock_finalize,
            patch("codemie.service.user.authentication_service.config") as mock_config,
        ):
            mock_config.IDP_PROVIDER = "keycloak"
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_id = AsyncMock(return_value=None)  # User doesn't exist
            mock_create.return_value = created_user

            expected_user = security_user.User(
                id=user_id,
                username="newuser",
                name="New User",
                email="new@example.com",
                user_type="human",
                roles=[],
                project_names=["project1"],
                admin_project_names=[],
                knowledge_bases=[],
                is_admin=False,
                auth_token=auth_token,
            )
            mock_finalize.return_value = expected_user

            # Act
            result = await AuthenticationService.authenticate_persistent_user(user_id, idp_user, auth_token)

            # Assert
            assert result == expected_user
            mock_create.assert_called_once_with(mock_session, idp_user)

    @pytest.mark.asyncio
    async def test_authenticate_persistent_user_email_changed_reconciles(self):
        """Reconciles personal project when email changes during IDP sync"""
        # Arrange
        user_id = str(uuid4())
        auth_token = "token-123"
        old_email = "old@example.com"
        new_email = "new@example.com"

        db_user = UserDB(
            id=user_id,
            email=old_email,
            username="testuser",
            name="Test User",
            is_active=True,
            deleted_at=None,
        )

        # IDP user has new email
        idp_user = security_user.User(
            id=user_id,
            username="testuser",
            name="Test User",
            email=new_email,
            user_type="human",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._sync_existing_user",
                new_callable=AsyncMock,
            ) as mock_sync,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._finalize_authentication",
                new_callable=AsyncMock,
            ) as mock_finalize,
            patch("codemie.service.project.personal_project_service.personal_project_service") as mock_personal,
            patch("codemie.service.user.authentication_service.config") as mock_config,
        ):
            mock_config.IDP_PROVIDER = "keycloak"
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_id = AsyncMock(return_value=db_user)
            mock_sync.return_value = old_email  # Return pre-sync email

            # Update db_user email to simulate sync
            db_user.email = new_email

            expected_user = security_user.User(
                id=user_id,
                username="testuser",
                name="Test User",
                email=new_email,
                user_type="human",
                roles=[],
                project_names=[],
                admin_project_names=[],
                knowledge_bases=[],
                is_admin=False,
                auth_token=auth_token,
            )
            mock_finalize.return_value = expected_user
            mock_personal.reconcile_personal_project_on_email_change = AsyncMock()

            # Act
            result = await AuthenticationService.authenticate_persistent_user(user_id, idp_user, auth_token)

            # Assert
            assert result == expected_user
            # Verify reconciliation called
            mock_personal.reconcile_personal_project_on_email_change.assert_called_once_with(
                user_id, old_email, new_email, "regular"
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("user_type", ["external", "service_account"])
    async def test_authenticate_persistent_user_email_changed_reconciles_with_excluded_user_type(self, user_type):
        """Threads the DB user's excluded user_type into the reconcile call on email change"""
        # Arrange
        user_id = str(uuid4())
        auth_token = "token-123"
        old_email = "old@example.com"
        new_email = "new@example.com"

        db_user = UserDB(
            id=user_id,
            email=old_email,
            username="testuser",
            name="Test User",
            user_type=user_type,
            is_active=True,
            deleted_at=None,
        )

        # IDP user has new email
        idp_user = security_user.User(
            id=user_id,
            username="testuser",
            name="Test User",
            email=new_email,
            user_type="human",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._sync_existing_user",
                new_callable=AsyncMock,
            ) as mock_sync,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._finalize_authentication",
                new_callable=AsyncMock,
            ) as mock_finalize,
            patch("codemie.service.project.personal_project_service.personal_project_service") as mock_personal,
            patch("codemie.service.user.authentication_service.config") as mock_config,
        ):
            mock_config.IDP_PROVIDER = "keycloak"
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_id = AsyncMock(return_value=db_user)
            mock_sync.return_value = old_email  # Return pre-sync email

            # Update db_user email to simulate sync
            db_user.email = new_email

            expected_user = security_user.User(
                id=user_id,
                username="testuser",
                name="Test User",
                email=new_email,
                user_type="human",
                roles=[],
                project_names=[],
                admin_project_names=[],
                knowledge_bases=[],
                is_admin=False,
                auth_token=auth_token,
            )
            mock_finalize.return_value = expected_user
            mock_personal.reconcile_personal_project_on_email_change = AsyncMock()

            # Act
            result = await AuthenticationService.authenticate_persistent_user(user_id, idp_user, auth_token)

            # Assert
            assert result == expected_user
            # Verify the DB user's excluded user_type (not the IDP user's "human") was threaded through
            mock_personal.reconcile_personal_project_on_email_change.assert_called_once_with(
                user_id, old_email, new_email, user_type
            )

    @pytest.mark.asyncio
    async def test_authenticate_persistent_user_deactivated(self):
        """Raises 401 when user is deactivated"""
        # Arrange
        user_id = str(uuid4())
        auth_token = "token-123"

        db_user = UserDB(
            id=user_id,
            email="deactivated@example.com",
            username="deactivated",
            is_active=False,  # Deactivated
            deleted_at=None,
        )

        idp_user = security_user.User(
            id=user_id,
            username="deactivated",
            email="deactivated@example.com",
            user_type="human",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._sync_existing_user",
                new_callable=AsyncMock,
            ),
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_id = AsyncMock(return_value=db_user)

            # Act & Assert
            with pytest.raises(ExtendedHTTPException) as exc_info:
                await AuthenticationService.authenticate_persistent_user(user_id, idp_user, auth_token)

            assert exc_info.value.code == 401
            assert exc_info.value.message == "Account is deactivated"

    @pytest.mark.asyncio
    async def test_authenticate_persistent_user_first_login_calls_budget_sync_after_commit(self):
        """Budget sync is called with correct args after the session commits on first IDP login"""
        user_id = str(uuid4())
        auth_token = "token-budget"

        idp_user = security_user.User(
            id=user_id,
            username="svc-account",
            name="Service Account",
            email="svc@example.com",
            user_type="service",
            roles=[],
            project_names=["project1", "project2"],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        created_user = UserDB(
            id=user_id,
            email="svc@example.com",
            username="svc-account",
            name="Service Account",
            is_active=True,
            deleted_at=None,
        )

        mock_session = AsyncMock()

        expected_user = security_user.User(
            id=user_id,
            username="svc-account",
            name="Service Account",
            email="svc@example.com",
            user_type="service",
            roles=[],
            project_names=["project1", "project2"],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
            auth_token=auth_token,
        )

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._create_first_login_user",
                new_callable=AsyncMock,
            ) as mock_create,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._sync_budget_for_idp_projects",
                new_callable=AsyncMock,
            ) as mock_budget_sync,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._finalize_authentication",
                new_callable=AsyncMock,
            ) as mock_finalize,
            patch("codemie.service.user.authentication_service.config") as mock_config,
        ):
            mock_config.IDP_PROVIDER = "keycloak"
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_id = AsyncMock(return_value=None)
            mock_create.return_value = created_user
            mock_finalize.return_value = expected_user

            result = await AuthenticationService.authenticate_persistent_user(user_id, idp_user, auth_token)

            assert result == expected_user
            mock_budget_sync.assert_called_once_with(user_id, ["project1", "project2"])

    @pytest.mark.asyncio
    async def test_authenticate_persistent_user_first_login_budget_sync_failure_is_non_fatal(self):
        """Budget sync failure on first IDP login does not break authentication"""
        user_id = str(uuid4())
        auth_token = "token-budget-fail"

        idp_user = security_user.User(
            id=user_id,
            username="svc-account",
            name="Service Account",
            email="svc@example.com",
            user_type="service",
            roles=[],
            project_names=["project1"],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        created_user = UserDB(
            id=user_id,
            email="svc@example.com",
            username="svc-account",
            name="Service Account",
            is_active=True,
            deleted_at=None,
        )

        mock_session = AsyncMock()

        expected_user = security_user.User(
            id=user_id,
            username="svc-account",
            name="Service Account",
            email="svc@example.com",
            user_type="service",
            roles=[],
            project_names=["project1"],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
            auth_token=auth_token,
        )

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._create_first_login_user",
                new_callable=AsyncMock,
            ) as mock_create,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._sync_budget_for_idp_projects",
                new_callable=AsyncMock,
                side_effect=RuntimeError("db unavailable"),
            ),
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._finalize_authentication",
                new_callable=AsyncMock,
            ) as mock_finalize,
            patch("codemie.service.user.authentication_service.config") as mock_config,
        ):
            mock_config.IDP_PROVIDER = "keycloak"
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_id = AsyncMock(return_value=None)
            mock_create.return_value = created_user
            mock_finalize.return_value = expected_user

            result = await AuthenticationService.authenticate_persistent_user(user_id, idp_user, auth_token)

            assert result == expected_user


class TestIdpLoginSeedsOnlyOnce:
    """First IDP login seeds the user row; later logins only sync the profile."""

    @staticmethod
    def _idp_user(user_id: str) -> security_user.User:
        return security_user.User(
            id=user_id,
            username="alice",
            name="Alice",
            email="alice@example.com",
            user_type="human",
            roles=[],
            project_names=["project1"],
            admin_project_names=["project1"],
            knowledge_bases=[],
            is_admin=False,
        )

    @staticmethod
    def _db_user(user_id: str) -> UserDB:
        return UserDB(
            id=user_id, email="alice@example.com", username="alice", name="Alice", is_active=True, deleted_at=None
        )

    @pytest.mark.asyncio
    async def test_unknown_idp_user_is_created_once_and_not_synced(self):
        user_id = str(uuid4())
        idp_user = self._idp_user(user_id)
        db_user = self._db_user(user_id)
        session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session", return_value=_make_async_session_cm(session)),
            patch("codemie.service.user.authentication_service.user_repository") as repo,
            patch("codemie.service.user.authentication_service.config") as cfg,
            patch.object(
                AuthenticationService, "create_user_from_idp", new_callable=AsyncMock, return_value=db_user
            ) as create,
            patch.object(AuthenticationService, "sync_idp_user_profile", new_callable=AsyncMock) as sync,
            patch.object(AuthenticationService, "_build_security_user", return_value=idp_user),
            patch.object(AuthenticationService, "_finalize_authentication", new_callable=AsyncMock),
            patch.object(AuthenticationService, "_sync_budget_for_idp_projects", new_callable=AsyncMock),
            patch("codemie.service.budget.budget_service.budget_service"),
        ):
            cfg.IDP_PROVIDER = "keycloak"
            repo.aget_by_id = AsyncMock(return_value=None)

            await AuthenticationService.authenticate_persistent_user(user_id, idp_user, "token")

        create.assert_awaited_once_with(session, idp_user)
        sync.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_second_login_only_syncs_the_profile(self):
        user_id = str(uuid4())
        idp_user = self._idp_user(user_id)
        db_user = self._db_user(user_id)
        session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session", return_value=_make_async_session_cm(session)),
            patch("codemie.service.user.authentication_service.user_repository") as repo,
            patch("codemie.service.user.authentication_service.config") as cfg,
            patch.object(AuthenticationService, "create_user_from_idp", new_callable=AsyncMock) as create,
            patch.object(
                AuthenticationService, "sync_idp_user_profile", new_callable=AsyncMock, return_value=db_user
            ) as sync,
            patch.object(AuthenticationService, "_build_security_user", return_value=idp_user),
            patch.object(AuthenticationService, "_finalize_authentication", new_callable=AsyncMock),
            patch.object(AuthenticationService, "_sync_budget_for_idp_projects", new_callable=AsyncMock) as budgets,
        ):
            cfg.IDP_PROVIDER = "keycloak"
            repo.aget_by_id = AsyncMock(return_value=db_user)

            await AuthenticationService.authenticate_persistent_user(user_id, idp_user, "token")

        sync.assert_awaited_once_with(session, db_user, idp_user)
        create.assert_not_awaited()
        budgets.assert_not_awaited()


class TestSyncBudgetForIdpProjects:
    """Tests for _sync_budget_for_idp_projects helper internals"""

    @pytest.mark.asyncio
    async def test_syncs_each_project_with_committed_session(self):
        """Calls _sync_project_budget_member_added per project and commits each session"""
        user_id = str(uuid4())

        mock_session = MagicMock()
        mock_session_cm = MagicMock()
        mock_session_cm.__enter__ = MagicMock(return_value=mock_session)
        mock_session_cm.__exit__ = MagicMock(return_value=False)

        async def fake_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        with (
            patch("codemie.service.user.authentication_service.asyncio") as mock_asyncio,
            patch("codemie.clients.postgres.get_session", return_value=mock_session_cm),
            patch(
                "codemie.service.project.project_assignment_service.ProjectAssignmentService"
                "._sync_project_budget_member_added"
            ) as mock_sync,
        ):
            mock_asyncio.to_thread.side_effect = fake_to_thread

            await AuthenticationService._sync_budget_for_idp_projects(user_id, ["project1", "project2"])

        assert mock_sync.call_count == 2
        mock_sync.assert_any_call(mock_session, "project1", user_id, actor_id=None)
        mock_sync.assert_any_call(mock_session, "project2", user_id, actor_id=None)
        assert mock_session.commit.call_count == 2

    @pytest.mark.asyncio
    async def test_per_project_exception_is_swallowed_and_loop_continues(self):
        """A failure on one project does not prevent processing remaining projects"""
        user_id = str(uuid4())

        mock_session = MagicMock()
        mock_session_cm = MagicMock()
        mock_session_cm.__enter__ = MagicMock(return_value=mock_session)
        mock_session_cm.__exit__ = MagicMock(return_value=False)

        call_count = 0

        async def fake_to_thread_failing_first(fn, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("DB error on project1")
            return fn(*args, **kwargs)

        with (
            patch("codemie.service.user.authentication_service.asyncio") as mock_asyncio,
            patch("codemie.clients.postgres.get_session", return_value=mock_session_cm),
            patch(
                "codemie.service.project.project_assignment_service.ProjectAssignmentService"
                "._sync_project_budget_member_added"
            ) as mock_sync,
        ):
            mock_asyncio.to_thread.side_effect = fake_to_thread_failing_first

            # Must not raise — per-project exception is swallowed
            await AuthenticationService._sync_budget_for_idp_projects(user_id, ["project1", "project2"])

        # project2 was still processed despite project1 failing
        mock_sync.assert_called_once_with(mock_session, "project2", user_id, actor_id=None)


class TestAuthenticateDevHeader:
    """Tests for authenticate_dev_header() method"""

    @pytest.mark.asyncio
    async def test_authenticate_dev_header_existing_user(self):
        """Loads existing dev header user"""
        # Arrange
        user_id = str(uuid4())

        db_user = UserDB(
            id=user_id,
            email=user_id,
            username=user_id,
            name="Dev User",
            auth_source="dev_header",
            is_active=True,
            is_admin=True,
        )

        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._finalize_authentication",
                new_callable=AsyncMock,
            ) as mock_finalize,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_id = AsyncMock(return_value=db_user)
            mock_user_repo.aupdate_last_login = AsyncMock()

            expected_user = security_user.User(
                id=user_id,
                username=user_id,
                name="Dev User",
                email=user_id,
                user_type="human",
                roles=[],
                project_names=[],
                admin_project_names=[],
                knowledge_bases=[],
                is_admin=True,
            )
            mock_finalize.return_value = expected_user

            # Act
            result = await AuthenticationService.authenticate_dev_header(user_id)

            # Assert
            assert result == expected_user
            mock_user_repo.aget_by_id.assert_called_once_with(mock_session, user_id)
            mock_user_repo.aupdate_last_login.assert_called_once_with(mock_session, user_id)

    @pytest.mark.asyncio
    async def test_authenticate_dev_header_new_user(self):
        """Creates new dev header user on first access"""
        # Arrange
        user_id = "dev-user-123"

        mock_session = AsyncMock()

        created_user = UserDB(
            id=user_id,
            email=user_id,
            username=user_id,
            name="Dev User",
            auth_source="dev_header",
            email_verified=True,
            is_active=True,
            is_admin=True,
        )

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._finalize_authentication",
                new_callable=AsyncMock,
            ) as mock_finalize,
            patch("codemie.service.user.authentication_service.logger") as mock_logger,
            patch("codemie.service.user.authentication_service.activity_event_repository") as mock_activity,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_id = AsyncMock(return_value=None)  # User doesn't exist
            mock_user_repo.acreate = AsyncMock(return_value=created_user)
            mock_user_repo.aupdate_last_login = AsyncMock()
            mock_activity.async_insert = AsyncMock()

            expected_user = security_user.User(
                id=user_id,
                username=user_id,
                name="Dev User",
                email=user_id,
                user_type="human",
                roles=[],
                project_names=[],
                admin_project_names=[],
                knowledge_bases=[],
                is_admin=True,
            )
            mock_finalize.return_value = expected_user

            # Act
            result = await AuthenticationService.authenticate_dev_header(user_id)

            # Assert
            assert result == expected_user
            mock_user_repo.acreate.assert_called_once()
            created_call = mock_user_repo.acreate.call_args[0][1]
            assert created_call.id == user_id
            assert created_call.auth_source == "dev_header"
            assert created_call.is_admin is True
            mock_logger.info.assert_called_once()
            assert f"user_id={user_id}" in mock_logger.info.call_args[0][0]

            # Assert: account creation and login both snapshot the user and have no project context.
            assert mock_activity.async_insert.call_count == 2
            created_event = mock_activity.async_insert.call_args_list[0][0][0]
            login_event = mock_activity.async_insert.call_args_list[1][0][0]
            assert created_event.project_name is None
            assert (created_event.actor_id, created_event.actor_email, created_event.actor_display_name) == (
                None,
                None,
                None,
            )
            assert created_event.entity_label == created_user.name
            assert login_event.project_name is None
            assert login_event.actor_id == created_user.id
            assert login_event.actor_email == created_user.email
            assert login_event.actor_display_name == created_user.name
            assert login_event.entity_label == created_user.name


class TestFinalizeAuthenticationPersonalProjectGuard:
    """Tests that _finalize_authentication() skips personal-project creation for excluded user_types"""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("user_type", ["external", "service_account"])
    async def test_skips_ensure_personal_project_for_excluded_user_type(self, user_type):
        """ensure_personal_project_async is not called for external/service_account users"""
        user_id = str(uuid4())
        security_user_ins = security_user.User(
            id=user_id,
            username="testuser",
            name="Test User",
            email="test@example.com",
            user_type=user_type,
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.user.authentication_service.user_kb_repository") as mock_kb_repo,
            patch("codemie.service.project.personal_project_service.personal_project_service") as mock_personal,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_proj_repo.aget_by_user_id = AsyncMock(return_value=[])
            mock_kb_repo.aget_by_user_id = AsyncMock(return_value=[])
            mock_personal.ensure_personal_project_async = AsyncMock()

            await AuthenticationService._finalize_authentication(security_user_ins, "persistent")

            mock_personal.ensure_personal_project_async.assert_not_called()

    @pytest.mark.asyncio
    async def test_calls_ensure_personal_project_for_regular_user_type(self):
        """ensure_personal_project_async is still called for regular users"""
        user_id = str(uuid4())
        security_user_ins = security_user.User(
            id=user_id,
            username="testuser",
            name="Test User",
            email="test@example.com",
            user_type="regular",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.user.authentication_service.user_kb_repository") as mock_kb_repo,
            patch("codemie.service.project.personal_project_service.personal_project_service") as mock_personal,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_proj_repo.aget_by_user_id = AsyncMock(return_value=[])
            mock_kb_repo.aget_by_user_id = AsyncMock(return_value=[])
            mock_personal.ensure_personal_project_async = AsyncMock()

            await AuthenticationService._finalize_authentication(security_user_ins, "persistent")

            mock_personal.ensure_personal_project_async.assert_called_once_with(user_id, "test@example.com")

    @pytest.mark.asyncio
    async def test_finalize_authentication_skips_personal_project_for_registered_client(self):
        security_user_ins = security_user.User(
            id=CLIENT_USER_ID,
            username="client",
            name="Provisioning Client",
            email="client@example.com",
            user_type="regular",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.user.authentication_service.user_kb_repository") as mock_kb_repo,
            patch("codemie.service.project.personal_project_service.personal_project_service") as mock_personal,
            registered_clients(make_client()),
        ):
            mock_get_session.return_value = _make_async_session_cm(AsyncMock())
            mock_proj_repo.aget_by_user_id = AsyncMock(return_value=[])
            mock_kb_repo.aget_by_user_id = AsyncMock(return_value=[])
            mock_personal.ensure_personal_project_async = AsyncMock()

            await AuthenticationService._finalize_authentication(security_user_ins, "persistent")

            mock_personal.ensure_personal_project_async.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("idp_managed, expect_created", [(True, False), (False, True)])
    async def test_personal_project_is_skipped_only_in_idp_managed_mode(self, idp_managed, expect_created):
        """IdP login: projects come from the identity provider, so no personal (email) project is created."""
        user_id = str(uuid4())
        security_user_ins = security_user.User(
            id=user_id,
            username="testuser",
            name="Test User",
            email="test@example.com",
            user_type="regular",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        with (
            patch.object(config, "IDP_MANAGED_ENABLED", idp_managed),
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.user.authentication_service.user_kb_repository") as mock_kb_repo,
            patch("codemie.service.project.personal_project_service.personal_project_service") as mock_personal,
        ):
            mock_get_session.return_value = _make_async_session_cm(AsyncMock())
            mock_proj_repo.aget_by_user_id = AsyncMock(return_value=[])
            mock_kb_repo.aget_by_user_id = AsyncMock(return_value=[])
            mock_personal.ensure_personal_project_async = AsyncMock()

            await AuthenticationService._finalize_authentication(security_user_ins, "persistent")

        if expect_created:
            mock_personal.ensure_personal_project_async.assert_called_once_with(user_id, "test@example.com")
        else:
            mock_personal.ensure_personal_project_async.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "listed, expect_created",
        [("Test@Example.com", True), ("team-a", False)],
    )
    async def test_idp_managed_login_ensures_the_personal_project_only_when_the_idp_lists_it(
        self, listed, expect_created
    ):
        """IdP login: the project named like the email becomes the personal one only when the IdP delivers it."""
        user_id = str(uuid4())
        security_user_ins = security_user.User(
            id=user_id,
            username="testuser",
            name="Test User",
            email="test@example.com",
            user_type="regular",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        with (
            patch.object(config, "IDP_MANAGED_ENABLED", True),
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.user.authentication_service.user_kb_repository") as mock_kb_repo,
            patch("codemie.service.project.personal_project_service.personal_project_service") as mock_personal,
        ):
            mock_get_session.return_value = _make_async_session_cm(AsyncMock())
            mock_proj_repo.aget_by_user_id = AsyncMock(
                return_value=[MagicMock(project_name=listed, is_project_admin=False)]
            )
            mock_kb_repo.aget_by_user_id = AsyncMock(return_value=[])
            mock_personal.ensure_personal_project_async = AsyncMock()

            await AuthenticationService._finalize_authentication(security_user_ins, "persistent")

        if expect_created:
            mock_personal.ensure_personal_project_async.assert_called_once_with(user_id, "test@example.com")
        else:
            mock_personal.ensure_personal_project_async.assert_not_called()


class TestFinalizeAuthenticationDefaultProject:
    """The persistent/IdP login path must carry the default project (EPMCDME-15111 attribution)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "rows,expected",
        [
            ([("proj-a", False), ("proj-b", True)], "proj-b"),
            ([("proj-b", False), ("u@example.com", False)], "u@example.com"),
            ([("proj-b", False), ("proj-a", False)], "proj-a"),
            ([], None),
        ],
        ids=["stored", "personal-fallback", "alphabetical-fallback", "no-projects"],
    )
    async def test_populates_default_project_from_memberships(self, rows, expected):
        user_id = str(uuid4())
        security_user_ins = security_user.User(
            id=user_id, username="u", email="u@example.com", user_type="service_account", project_names=[]
        )
        projects = [
            UserProject(user_id=user_id, project_name=name, is_project_admin=False, is_default=is_default)
            for name, is_default in rows
        ]

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.user.authentication_service.user_kb_repository") as mock_kb_repo,
        ):
            mock_get_session.return_value = _make_async_session_cm(AsyncMock())
            mock_proj_repo.aget_by_user_id = AsyncMock(return_value=projects)
            mock_kb_repo.aget_by_user_id = AsyncMock(return_value=[])

            result = await AuthenticationService._finalize_authentication(security_user_ins, "persistent")

        assert result.default_project == expected
        assert result.project_names == [name for name, _ in rows]


class TestAuthenticatePersistentUserRaceCondition:
    """Tests for race condition handling in authenticate_persistent_user()"""

    @pytest.mark.asyncio
    async def test_authenticate_persistent_user_race_condition_handled(self):
        """Handles race condition when user created between check and create"""
        # Arrange
        user_id = str(uuid4())
        auth_token = "token-123"

        idp_user = security_user.User(
            id=user_id,
            username="newuser",
            name="New User",
            email="new@example.com",
            user_type="human",
            roles=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
            is_admin=False,
        )

        created_user = UserDB(
            id=user_id,
            email="new@example.com",
            username="newuser",
            name="New User",
            is_active=True,
            deleted_at=None,
        )

        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._create_first_login_user",
                new_callable=AsyncMock,
            ) as mock_create,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._sync_existing_user",
                new_callable=AsyncMock,
            ) as mock_sync,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._finalize_authentication",
                new_callable=AsyncMock,
            ) as mock_finalize,
            patch("codemie.service.user.authentication_service.config") as mock_config,
            patch("codemie.service.user.authentication_service.logger"),
        ):
            mock_config.IDP_PROVIDER = "keycloak"
            mock_get_session.return_value = _make_async_session_cm(mock_session)

            # First call: user doesn't exist
            # Second call (after IntegrityError): user exists
            mock_user_repo.aget_by_id = AsyncMock(side_effect=[None, created_user])

            # Simulate IntegrityError on create
            mock_create.side_effect = IntegrityError("duplicate key", params=None, orig=Exception("unique violation"))
            mock_sync.return_value = "new@example.com"

            expected_user = security_user.User(
                id=user_id,
                username="newuser",
                name="New User",
                email="new@example.com",
                user_type="human",
                roles=[],
                project_names=[],
                admin_project_names=[],
                knowledge_bases=[],
                is_admin=False,
                auth_token=auth_token,
            )
            mock_finalize.return_value = expected_user

            # Act
            result = await AuthenticationService.authenticate_persistent_user(user_id, idp_user, auth_token)

            # Assert
            assert result == expected_user
            # Verify rollback was called
            mock_session.rollback.assert_called_once()
            # Verify user was fetched again after rollback
            assert mock_user_repo.aget_by_id.call_count == 2
            # Verify sync was called
            mock_sync.assert_called_once()


_PROVISION_PATH = "codemie.service.budget.budget_service.BudgetService.schedule_default_budget_provisioning"
_AUTH_SERVICE = "codemie.service.user.authentication_service"


def _idp_user(user_id: str) -> security_user.User:
    return security_user.User(
        id=user_id,
        username="idp-user",
        name="Idp User",
        email="idp@example.com",
        user_type="human",
        roles=[],
        project_names=[],
        admin_project_names=[],
        knowledge_bases=[],
        is_admin=False,
    )


def _db_user(user_id: str) -> UserDB:
    return UserDB(
        id=user_id,
        email="idp@example.com",
        username="idp-user",
        name="Idp User",
        is_active=True,
        deleted_at=None,
    )


class TestDefaultBudgetProvisioningOnUserCreation:
    """Default budgets are provisioned only for freshly created users (IDP first login, dev header)"""

    async def _run_persistent(self, *, existing, create_side_effect=None):
        user_id = str(uuid4())
        db_user = _db_user(user_id)
        mock_session = AsyncMock()
        aget_results = [db_user] if existing else [None, db_user]

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch(f"{_AUTH_SERVICE}.user_repository") as mock_user_repo,
            patch(
                f"{_AUTH_SERVICE}.AuthenticationService._create_first_login_user",
                new_callable=AsyncMock,
                side_effect=create_side_effect,
                return_value=db_user,
            ),
            patch(f"{_AUTH_SERVICE}.AuthenticationService._sync_existing_user", new_callable=AsyncMock),
            patch(f"{_AUTH_SERVICE}.AuthenticationService._finalize_authentication", new_callable=AsyncMock),
            patch(_PROVISION_PATH) as mock_provision,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_id = AsyncMock(side_effect=aget_results)

            await AuthenticationService.authenticate_persistent_user(user_id, _idp_user(user_id), "token-" + user_id)

        return user_id, mock_provision

    @pytest.mark.asyncio
    async def test_fresh_idp_user_triggers_provisioning_once(self):
        user_id, mock_provision = await self._run_persistent(existing=False)

        mock_provision.assert_called_once_with(user_id, "idp-user")

    @pytest.mark.asyncio
    async def test_integrity_error_recovery_does_not_trigger_provisioning(self):
        _, mock_provision = await self._run_persistent(existing=False, create_side_effect=IntegrityError("x", {}, None))

        mock_provision.assert_not_called()

    @pytest.mark.asyncio
    async def test_existing_idp_user_does_not_trigger_provisioning(self):
        _, mock_provision = await self._run_persistent(existing=True)

        mock_provision.assert_not_called()

    async def _run_dev_header(self, *, existing):
        user_id = "dev-user-1"
        mock_session = AsyncMock()
        order = []
        mock_session.commit.side_effect = lambda: order.append("commit")

        def provision(*args, **kwargs):
            order.append("provision")

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch(f"{_AUTH_SERVICE}.user_repository") as mock_user_repo,
            patch(f"{_AUTH_SERVICE}.activity_event_repository") as mock_activity_repo,
            patch(f"{_AUTH_SERVICE}.AuthenticationService._finalize_authentication", new_callable=AsyncMock),
            patch(_PROVISION_PATH, side_effect=provision) as mock_provision,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_activity_repo.async_insert = AsyncMock()
            db_user = _db_user(user_id)
            mock_user_repo.aget_by_id = AsyncMock(return_value=db_user if existing else None)
            mock_user_repo.acreate = AsyncMock(return_value=db_user)
            mock_user_repo.aupdate_last_login = AsyncMock()

            await AuthenticationService.authenticate_dev_header(user_id)

        return user_id, mock_provision, order

    @pytest.mark.asyncio
    async def test_dev_header_new_user_triggers_provisioning_once_after_commit(self):
        user_id, mock_provision, order = await self._run_dev_header(existing=False)

        mock_provision.assert_called_once_with(user_id, user_id)
        assert order == ["commit", "provision"]

    @pytest.mark.asyncio
    async def test_dev_header_existing_user_does_not_trigger_provisioning(self):
        _, mock_provision, _ = await self._run_dev_header(existing=True)

        mock_provision.assert_not_called()


class TestAuthenticateAndLogin:
    """Tests for authenticate_and_login() method"""

    @pytest.mark.asyncio
    async def test_authenticate_and_login_success(self):
        """Complete login flow returns token and user detail"""
        # Arrange
        email = "test@example.com"
        password = "ValidPassword123"
        user_id = str(uuid4())

        mock_user = UserDB(
            id=user_id,
            username="testuser",
            email=email,
            name="Test User",
            picture="https://example.com/pic.jpg",
            user_type="human",
            is_active=True,
            is_admin=False,
            auth_source="local",
            email_verified=True,
            password_hash="$argon2id$v=19$m=65536,t=3,p=4$hash",
            last_login_at=None,
            project_limit=10,
        )

        mock_projects = [
            UserProject(user_id=user_id, project_name="project1", is_project_admin=True),
        ]

        mock_session = AsyncMock()
        access_token = "jwt-token-123"

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService.authenticate_local",
                new_callable=AsyncMock,
            ) as mock_auth,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.project.personal_project_service.personal_project_service") as mock_personal,
            patch("codemie.rest_api.security.jwt_local.generate_access_token") as mock_gen_token,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_auth.return_value = mock_user
            mock_proj_repo.aget_by_user_id = AsyncMock(return_value=mock_projects)
            mock_personal.ensure_personal_project_async = AsyncMock()
            mock_gen_token.return_value = access_token

            # Act
            result = await AuthenticationService.authenticate_and_login(email, password)

            # Assert
            assert "access_token" in result
            assert result["access_token"] == access_token
            assert "user" in result
            assert result["user"].id == user_id
            assert result["user"].email == email
            assert len(result["user"].projects) == 1
            assert result["user"].projects[0].name == "project1"
            assert result["user"].projects[0].is_project_admin is True

            # Verify flow
            mock_auth.assert_called_once_with(mock_session, email, password)
            mock_proj_repo.aget_by_user_id.assert_called_once_with(mock_session, user_id)
            mock_personal.ensure_personal_project_async.assert_called_once_with(user_id, email)
            mock_gen_token.assert_called_once_with(user_id, email, "local")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("user_type", ["external", "service_account"])
    async def test_skips_ensure_personal_project_for_excluded_user_type(self, user_type):
        """ensure_personal_project_async is not called for external/service_account users"""
        email = "test@example.com"
        password = "ValidPassword123"
        user_id = str(uuid4())

        mock_user = UserDB(
            id=user_id,
            username="testuser",
            email=email,
            name="Test User",
            user_type=user_type,
            is_active=True,
            is_admin=False,
            auth_source="local",
            email_verified=True,
            password_hash="$argon2id$v=19$m=65536,t=3,p=4$hash",
            last_login_at=None,
            project_limit=10,
        )

        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService.authenticate_local",
                new_callable=AsyncMock,
            ) as mock_auth,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.project.personal_project_service.personal_project_service") as mock_personal,
            patch("codemie.rest_api.security.jwt_local.generate_access_token") as mock_gen_token,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_auth.return_value = mock_user
            mock_proj_repo.aget_by_user_id = AsyncMock(return_value=[])
            mock_personal.ensure_personal_project_async = AsyncMock()
            mock_gen_token.return_value = "jwt-token-123"

            await AuthenticationService.authenticate_and_login(email, password)

            mock_personal.ensure_personal_project_async.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_ensure_personal_project_for_registered_client(self):
        email = "client@example.com"
        password = "ValidPassword123"
        mock_user = UserDB(
            id=CLIENT_USER_ID,
            username="client",
            email=email,
            name="Provisioning Client",
            user_type="regular",
            is_active=True,
            is_admin=False,
            auth_source="local",
            email_verified=True,
            password_hash="$argon2id$v=19$m=65536,t=3,p=4$hash",
            last_login_at=None,
            project_limit=10,
        )

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService.authenticate_local",
                new_callable=AsyncMock,
            ) as mock_auth,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.project.personal_project_service.personal_project_service") as mock_personal,
            patch("codemie.rest_api.security.jwt_local.generate_access_token") as mock_gen_token,
            registered_clients(make_client()),
        ):
            mock_get_session.return_value = _make_async_session_cm(AsyncMock())
            mock_auth.return_value = mock_user
            mock_proj_repo.aget_by_user_id = AsyncMock(return_value=[])
            mock_personal.ensure_personal_project_async = AsyncMock()
            mock_gen_token.return_value = "jwt-token-123"

            await AuthenticationService.authenticate_and_login(email, password)

            mock_personal.ensure_personal_project_async.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("idp_managed, expect_created", [(True, False), (False, True)])
    async def test_personal_project_is_skipped_only_in_idp_managed_mode(self, idp_managed, expect_created):
        """Local login: no personal (email) project is created while IDP_MANAGED_ENABLED is on."""
        email = "test@example.com"
        user_id = str(uuid4())

        mock_user = UserDB(
            id=user_id,
            username="testuser",
            email=email,
            name="Test User",
            user_type="regular",
            is_active=True,
            is_admin=False,
            auth_source="local",
            email_verified=True,
            password_hash="$argon2id$v=19$m=65536,t=3,p=4$hash",
            last_login_at=None,
            project_limit=10,
        )

        with (
            patch.object(config, "IDP_MANAGED_ENABLED", idp_managed),
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService.authenticate_local",
                new_callable=AsyncMock,
            ) as mock_auth,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.project.personal_project_service.personal_project_service") as mock_personal,
            patch("codemie.rest_api.security.jwt_local.generate_access_token") as mock_gen_token,
        ):
            mock_get_session.return_value = _make_async_session_cm(AsyncMock())
            mock_auth.return_value = mock_user
            mock_proj_repo.aget_by_user_id = AsyncMock(return_value=[])
            mock_personal.ensure_personal_project_async = AsyncMock()
            mock_gen_token.return_value = "jwt-token-123"

            await AuthenticationService.authenticate_and_login(email, "ValidPassword123")

        if expect_created:
            mock_personal.ensure_personal_project_async.assert_called_once_with(user_id, email)
        else:
            mock_personal.ensure_personal_project_async.assert_not_called()


class TestAuthenticateTeamsSender:
    """Tests for authenticate_teams_sender() method"""

    @pytest.mark.asyncio
    async def test_raises_401_when_email_unmatched(self):
        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_email = AsyncMock(return_value=None)

            with pytest.raises(ExtendedHTTPException) as exc_info:
                await AuthenticationService.authenticate_teams_sender("unknown@example.com")

            assert exc_info.value.code == 401

    @pytest.mark.asyncio
    async def test_raises_401_when_resolved_user_is_inactive(self):
        mock_session = AsyncMock()
        db_user = MagicMock(
            id="end-user-1",
            email="enduser@example.com",
            user_type="human",
            is_active=False,
            deleted_at=None,
        )

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_email = AsyncMock(return_value=db_user)

            with pytest.raises(ExtendedHTTPException) as exc_info:
                await AuthenticationService.authenticate_teams_sender("enduser@example.com")

            assert exc_info.value.code == 401

    @pytest.mark.asyncio
    async def test_raises_401_when_resolved_user_is_deleted(self):
        mock_session = AsyncMock()
        db_user = MagicMock(
            id="end-user-1",
            email="enduser@example.com",
            user_type="human",
            is_active=True,
            deleted_at="2026-01-01T00:00:00Z",
        )

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_email = AsyncMock(return_value=db_user)

            with pytest.raises(ExtendedHTTPException) as exc_info:
                await AuthenticationService.authenticate_teams_sender("enduser@example.com")

            assert exc_info.value.code == 401

    @pytest.mark.asyncio
    async def test_raises_401_when_resolved_user_is_service_account(self):
        mock_session = AsyncMock()
        db_user = MagicMock(
            id="other-svc",
            email="other-svc@example.com",
            user_type="service_account",
            is_active=True,
            deleted_at=None,
        )

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_email = AsyncMock(return_value=db_user)

            with pytest.raises(ExtendedHTTPException) as exc_info:
                await AuthenticationService.authenticate_teams_sender("other-svc@example.com")

            assert exc_info.value.code == 401

    @pytest.mark.asyncio
    async def test_raises_401_when_resolved_user_is_registered_client_of_regular_type(self):
        mock_session = AsyncMock()
        db_user = MagicMock(
            id=CLIENT_USER_ID,
            email="client@example.com",
            user_type="regular",
            is_active=True,
            deleted_at=None,
        )

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            registered_clients(make_client()),
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_email = AsyncMock(return_value=db_user)

            with pytest.raises(ExtendedHTTPException) as exc_info:
                await AuthenticationService.authenticate_teams_sender("client@example.com")

            assert exc_info.value.code == 401

    @pytest.mark.asyncio
    async def test_successful_resolution_returns_user_with_relationships(self):
        mock_session = AsyncMock()
        db_user = UserDB(
            id="end-user-1",
            email="enduser@example.com",
            username="enduser",
            name="End User",
            user_type="human",
            is_active=True,
            deleted_at=None,
        )

        expected_user = security_user.User(
            id="end-user-1",
            username="enduser",
            name="End User",
            email="enduser@example.com",
            user_type="human",
            project_names=["proj-a"],
            admin_project_names=["proj-a"],
            knowledge_bases=[],
            is_admin=False,
        )

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch("codemie.service.user.authentication_service.user_repository") as mock_user_repo,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService._finalize_authentication",
                new_callable=AsyncMock,
            ) as mock_finalize,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_user_repo.aget_by_email = AsyncMock(return_value=db_user)
            mock_finalize.return_value = expected_user

            result = await AuthenticationService.authenticate_teams_sender("enduser@example.com")

            assert result == expected_user
            mock_finalize.assert_awaited_once()


class TestLoginActivityEvent:
    """Tests that authenticate_and_login emits a user.login activity event."""

    @pytest.mark.asyncio
    @patch("codemie.service.user.authentication_service.activity_event_repository")
    async def test_authenticate_and_login_emits_login_event(self, mock_activity):
        """Emits USER_LOGIN activity event inside the session after successful authentication."""
        # Arrange
        email = "test@example.com"
        password = "ValidPassword123"
        user_id = str(uuid4())

        mock_activity.async_insert = AsyncMock()

        mock_user = UserDB(
            id=user_id,
            username="testuser",
            email=email,
            name="Test User",
            picture=None,
            user_type="human",
            is_active=True,
            is_admin=False,
            auth_source="local",
            email_verified=True,
            password_hash="$argon2id$v=19$m=65536,t=3,p=4$hash",
            last_login_at=None,
            project_limit=10,
        )

        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService.authenticate_local",
                new_callable=AsyncMock,
            ) as mock_auth,
            patch("codemie.service.user.authentication_service.user_project_repository") as mock_proj_repo,
            patch("codemie.service.project.personal_project_service.personal_project_service") as mock_personal,
            patch("codemie.rest_api.security.jwt_local.generate_access_token") as mock_gen_token,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_auth.return_value = mock_user
            mock_proj_repo.aget_by_user_id = AsyncMock(return_value=[])
            mock_personal.ensure_personal_project_async = AsyncMock()
            mock_gen_token.return_value = "jwt-token-123"

            # Act
            await AuthenticationService.authenticate_and_login(email, password)

        # Assert: async_insert called exactly once
        mock_activity.async_insert.assert_called_once()

        # Verify the event DTO fields
        call_args = mock_activity.async_insert.call_args
        event_dto = call_args[0][0]
        assert event_dto.event_type == UserManagementEvent.USER_LOGIN
        assert event_dto.entity_id == user_id
        assert event_dto.actor_id == user_id
        assert event_dto.project_name is None
        assert event_dto.actor_email == mock_user.email
        assert event_dto.actor_display_name == mock_user.name
        assert event_dto.entity_label == mock_user.name

    @pytest.mark.asyncio
    @patch("codemie.service.user.authentication_service.activity_event_repository")
    async def test_authenticate_and_login_no_event_on_auth_failure(self, mock_activity):
        """Does NOT emit a login event when authentication fails."""
        # Arrange
        mock_activity.async_insert = AsyncMock()

        email = "bad@example.com"
        password = "WrongPassword"
        mock_session = AsyncMock()

        with (
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch(
                "codemie.service.user.authentication_service.AuthenticationService.authenticate_local",
                new_callable=AsyncMock,
            ) as mock_auth,
        ):
            mock_get_session.return_value = _make_async_session_cm(mock_session)
            mock_auth.side_effect = ExtendedHTTPException(code=401, message="Invalid email or password")

            # Act & Assert
            with pytest.raises(ExtendedHTTPException):
                await AuthenticationService.authenticate_and_login(email, password)

        # No event should be emitted on failure
        mock_activity.async_insert.assert_not_called()


class TestAuthenticationPersonalProjectFailure:
    """Test authentication fails when personal project creation fails."""

    @pytest.mark.asyncio
    async def test_finalize_authentication_raises_when_personal_project_fails_for_regular_user(self):
        """Test _finalize_authentication raises when personal project creation fails for regular user."""
        from codemie.core.project_validator import ProjectRequiredException
        from codemie.rest_api.security.user import User

        # Arrange: regular user with personal project creation failing
        user = User(
            id="user-123",
            email="test@example.com",
            username="testuser",
            user_type="regular",
            abilities=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
        )

        with (
            patch("codemie.rest_api.security.user_type_validator.is_personal_project_excluded", return_value=False),
            patch(
                "codemie.service.project.personal_project_service.PersonalProjectService.ensure_personal_project_async",
                new_callable=AsyncMock,
                side_effect=ProjectRequiredException(
                    "Failed to create personal project. Please contact support if this issue persists."
                ),
            ) as mock_ensure,
        ):
            # Act & Assert: should raise ProjectRequiredException
            with pytest.raises(ProjectRequiredException) as exc_info:
                await AuthenticationService._finalize_authentication(user, "test")

            # Verify exception details
            assert exc_info.value.code == 400
            assert "project" in exc_info.value.message.lower()
            mock_ensure.assert_awaited_once_with(user.id, user.email)

    @pytest.mark.asyncio
    async def test_finalize_authentication_succeeds_for_excluded_user_type(self):
        """Test _finalize_authentication succeeds for excluded user types even when project creation fails."""
        from codemie.rest_api.security.user import User

        # Arrange: external user (excluded from personal project requirement)
        user = User(
            id="user-456",
            email="external@example.com",
            username="externaluser",
            user_type="external",
            abilities=[],
            project_names=[],
            admin_project_names=[],
            knowledge_bases=[],
        )

        with (
            patch("codemie.rest_api.security.user_type_validator.is_personal_project_excluded", return_value=True),
            patch(
                "codemie.service.project.personal_project_service.PersonalProjectService.ensure_personal_project_async",
                new_callable=AsyncMock,
                return_value=False,
            ) as mock_ensure,
            patch("codemie.clients.postgres.get_async_session") as mock_get_session,
            patch(
                "codemie.repository.user_project_repository.user_project_repository.aget_by_user_id",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "codemie.repository.user_kb_repository.user_kb_repository.aget_by_user_id",
                new_callable=AsyncMock,
                return_value=[],
            ),
        ):
            mock_session = AsyncMock()
            mock_get_session.return_value = _make_async_session_cm(mock_session)

            # Act: should NOT raise
            result = await AuthenticationService._finalize_authentication(user, "test")

            # Assert: authentication succeeds
            assert result.id == user.id
            assert result.user_type == "external"
            # ensure_personal_project_async should NOT be called for excluded user types
            mock_ensure.assert_not_called()
