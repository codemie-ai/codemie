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

import hashlib
import hmac as _hmac
import secrets
import time
import uuid as _uuid
from typing import TYPE_CHECKING

from fastapi import Depends, Request, status
from fastapi.security import APIKeyHeader

from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.security.idp.local import USER_ID_HEADER, LocalIdp
from codemie.rest_api.security.idp_sync_access import enforce_idp_sync_scope
from codemie.rest_api.security.provisioning_access import enforce_provisioning_scope
from codemie.rest_api.security.user import User
from codemie.rest_api.security.user_context import (
    set_current_user,
    set_current_auth_token,
    set_current_client_access_token,
)
from codemie.rest_api.security.idp.factory import IdpFactory  # EPMCDME-10160

if TYPE_CHECKING:
    from codemie_acs.api import AcsChannel

BEARER_AUTHORIZATION_HEADER = "Authorization"

ACCESS_DENIED_MESSAGE = "Access denied"
_ADMIN_OR_PROJECT_ADMIN_REQUIRED = "This action requires administrator or project administrator privileges."
_CONTACT_ADMIN_HELP = "If you believe you should have access, please contact your system administrator."
_ADMIN_OR_MAINTAINER_REQUIRED = "This action requires administrator or maintainer privileges."
_ELEVATED_ACCESS_HELP = (
    "If you believe you should have elevated access, please contact your"
    " system administrator or check your account settings."
)
BIND_KEY_HEADER = "X-Bind-Key"

user_id_header = APIKeyHeader(name=USER_ID_HEADER, auto_error=False, scheme_name=USER_ID_HEADER)
bind_key_header = APIKeyHeader(name=BIND_KEY_HEADER, auto_error=False, scheme_name=BIND_KEY_HEADER)

__bind_key: str = secrets.token_hex(32)


def _create_auth_error(details: str) -> ExtendedHTTPException:
    """Create a standardized authentication error with helpful message."""
    return ExtendedHTTPException(
        code=status.HTTP_401_UNAUTHORIZED,
        message="Authentication failed",
        details=details,
        help=(
            "Please ensure you're logged in and your session hasn't expired. "
            "If you're using an API key, make sure it's valid and correctly included in the request headers."
        ),
    )


def get_bind_key() -> str:
    return __bind_key


def _make_canonical(nonce: str, timestamp: str, user_id: str) -> bytes:
    return f"{nonce}\n{timestamp}\n{user_id}".encode()


def sign_internal_request(user_id: str) -> dict[str, str]:
    """Build signed headers for outbound loopback calls. Called by actors."""
    nonce = str(_uuid.uuid4())
    ts = str(int(time.time()))
    sig = _hmac.new(__bind_key.encode(), _make_canonical(nonce, ts, user_id), hashlib.sha256).hexdigest()
    return {
        BIND_KEY_HEADER: sig,
        "X-Bind-Nonce": nonce,
        "X-Bind-Timestamp": ts,
        USER_ID_HEADER: user_id,
    }


def _verify_internal_request(sig: str, nonce: str, timestamp: str, user_id: str) -> None:
    try:
        ts_int = int(timestamp)
    except (ValueError, TypeError):
        raise _create_auth_error("Invalid internal request timestamp.")
    if abs(time.time() - ts_int) > 30:
        raise _create_auth_error("Internal request timestamp expired.")
    expected = _hmac.new(__bind_key.encode(), _make_canonical(nonce, str(ts_int), user_id), hashlib.sha256).hexdigest()
    if not _hmac.compare_digest(sig, expected):
        raise _create_auth_error("Invalid internal service signature.")


def finish_authentication(
    request: Request,
    user: User,
    *,
    caller: User | None = None,
    channel: "AcsChannel | None" = None,
) -> User:
    request.state.user = user
    set_current_user(user)
    if user.auth_token:
        set_current_auth_token(user.auth_token)
    if user.client_access_token:
        set_current_client_access_token(user.client_access_token)

    from codemie.configs.logger import set_logging_info
    from codemie.service.llm.model_access_context import set_scope_user
    from codemie_acs.api import attach_request_context

    correlation_id = getattr(request.state, "uuid", None)
    set_logging_info(
        uuid=correlation_id,
        user_id=user.id,
        conversation_id='-',
        username=user.username,
    )
    attach_request_context(
        user,
        correlation_id,
        caller=caller,
        channel=channel,
        route=request.scope.get("route"),
    )
    set_scope_user(user.id)

    return user


async def authenticate(
    request: Request,
    internal_user_id: str | None = Depends(user_id_header),
    bind_key: str | None = Depends(bind_key_header),
) -> User:
    """Authenticate request and return User (EPMCDME-10160)

    Delegates to PersistentUserProvider (database-backed).

    Args:
        request: FastAPI request object

    Returns:
        security.User object

    Raises:
        ExtendedHTTPException: On authentication failure
    """
    try:
        from codemie_acs.api import AcsChannel

        caller: User | None = None
        channel: AcsChannel | None = None
        if bind_key is not None:
            # Internal service-to-service call (e.g. trigger actors calling loopback API).
            # Trusted via HMAC signature alone: never subject to the unsigned Teams-header
            # swap below, which is scoped exclusively to the external auth branch.
            nonce = request.headers.get("X-Bind-Nonce", "")
            timestamp = request.headers.get("X-Bind-Timestamp", "")
            if not internal_user_id or not nonce or not timestamp:
                raise _create_auth_error("Missing required headers for internal auth.")
            _verify_internal_request(bind_key, nonce, timestamp, internal_user_id)
            user = await LocalIdp().authenticate(request)
            channel = AcsChannel.SIGNED_LOOPBACK
        else:
            # Standard external authentication flow
            from codemie.rest_api.security.user_providers.persistent import PersistentUserProvider

            provider = PersistentUserProvider()
            idp = IdpFactory.create()
            user = await provider.authenticate_and_load_user(request, idp)

            from codemie.rest_api.security.teams_authentication_resolver import (
                is_teams_bot_request,
                impersonate_teams_bot_request,
            )

            if is_teams_bot_request(user, request):
                caller = user
                channel = AcsChannel.TEAMS
                user = await impersonate_teams_bot_request(user, request)

            enforce_provisioning_scope(user, request)
            enforce_idp_sync_scope(user, request)

        return finish_authentication(request, user, caller=caller, channel=channel)

    except Exception as e:
        if isinstance(e, ExtendedHTTPException):
            logger.warning(f"Authentication failed with HTTP {e.code}: {e.message}", exc_info=True)
            raise e
        # Do not leak internal exception details in API response
        logger.error(f"Authentication failed with unexpected error: {type(e).__name__}: {e}", exc_info=True)
        raise _create_auth_error("No valid authentication credentials were provided with this request.")


async def admin_access_only(request: Request):
    """
    Checks if current user is admin or maintainer
    """
    if not request.state.user.is_admin_or_maintainer:
        logger.warning(f"access_denied_admin: actor_user_id={request.state.user.id}, domain=user_management")
        raise ExtendedHTTPException(
            code=status.HTTP_403_FORBIDDEN,
            message=ACCESS_DENIED_MESSAGE,
            details=_ADMIN_OR_MAINTAINER_REQUIRED,
            help=_ELEVATED_ACCESS_HELP,
        )


def _deny_unless_admin_or_maintainer(request: Request, domain: str) -> None:
    """Raise 403 unless the caller holds global elevated permissions."""
    if request.state.user.is_admin_or_maintainer:
        return

    logger.warning(f"access_denied_admin: actor_user_id={request.state.user.id}, domain={domain}")
    raise ExtendedHTTPException(
        code=status.HTTP_403_FORBIDDEN,
        message=ACCESS_DENIED_MESSAGE,
        details=_ADMIN_OR_MAINTAINER_REQUIRED,
        help=_ELEVATED_ACCESS_HELP,
    )


async def require_customer_config_write(request: Request):
    """Guards writes to dynamic customer configuration.

    Single substitution point for the future RBAC permission: today it resolves to
    admin-or-maintainer, so a project admin does not qualify.
    """
    _deny_unless_admin_or_maintainer(request, "customer_config")


def require_admin_or_maintainer(user: User) -> None:
    """Raise 403 unless the given user is admin or maintainer."""
    if not user.is_admin_or_maintainer:
        logger.warning(f"access_denied_admin: actor_user_id={user.id}, domain=user_management")
        raise ExtendedHTTPException(
            code=status.HTTP_403_FORBIDDEN,
            message=ACCESS_DENIED_MESSAGE,
            details=_ADMIN_OR_MAINTAINER_REQUIRED,
            help=_ELEVATED_ACCESS_HELP,
        )


async def admin_or_maintainer_access_only(request: Request):
    """Checks if current user is admin or maintainer."""
    require_admin_or_maintainer(request.state.user)


async def maintainer_access_only(request: Request):
    """Checks if current user is maintainer."""
    if not request.state.user.is_maintainer:
        logger.warning(f"access_denied_maintainer: actor_user_id={request.state.user.id}, domain=user_management")
        raise ExtendedHTTPException(
            code=status.HTTP_403_FORBIDDEN,
            message=ACCESS_DENIED_MESSAGE,
            details="This action requires maintainer privileges.",
            help="If you believe you should have maintainer access, please contact your system administrator.",
        )


async def admin_or_maintainer_or_auditor_access(request: Request):
    """Checks if current user is admin, maintainer, or auditor (read-only analytics/budget/user guard)."""
    user = request.state.user
    if user.is_admin_or_maintainer or user.is_auditor:
        return
    logger.warning(f"access_denied_auditor: actor_user_id={user.id}, domain=analytics")
    raise ExtendedHTTPException(
        code=status.HTTP_403_FORBIDDEN,
        message=ACCESS_DENIED_MESSAGE,
        details="This action requires administrator, maintainer, or auditor privileges.",
        help="If you believe you should have elevated access, please contact your system administrator.",
    )


async def project_admin_or_admin_user_detail_access(request: Request):
    """Check if user is admin or project admin with access to target user (Story 18)

    Authorization for user detail endpoint (GET /v1/admin/users/{user_id}).

    Authorization logic:
    - Admins: Full access to any user
    - Project admins: Can view users who exist in projects they admin
    - Regular users: Denied (403)

    Note: User existence is checked in the service layer (returns 404 if not found).
    This dependency focuses on authorization (403) for existing users.

    Args:
        request: FastAPI request with authenticated user in state

    Raises:
        ExtendedHTTPException: 403 if user lacks required privileges or target user not in admin's projects

    Returns:
        None if authorized
    """
    from codemie.clients.postgres import get_session
    from codemie.repository.user_project_repository import user_project_repository
    from codemie.repository.user_repository import user_repository

    user = request.state.user

    # Admins and maintainers have full access
    if user.is_admin_or_maintainer:
        return

    # Auditors have read-only access to all user details
    if getattr(user, "is_auditor", False):
        return

    # Project admins need to check if target user is in projects they admin
    if user.is_applications_admin:
        # Extract target_user_id from path parameters
        target_user_id = request.path_params.get("user_id")
        if not target_user_id:
            logger.warning(f"access_denied_missing_target_user_id: actor_user_id={user.id}, domain=user_management")
            raise ExtendedHTTPException(
                code=status.HTTP_403_FORBIDDEN,
                message=ACCESS_DENIED_MESSAGE,
                details=_ADMIN_OR_PROJECT_ADMIN_REQUIRED,
                help=_CONTACT_ADMIN_HELP,
            )

        # Check if target user exists first (to distinguish 404 from 403)
        with get_session() as session:
            target_user_exists = user_repository.get_by_id(session, target_user_id) is not None

            if not target_user_exists:
                # User doesn't exist - let service layer return 404
                # We return here to allow the request to proceed
                return

            # User exists - check if project admin can view them
            can_view = user_project_repository.can_project_admin_view_user(session, user.id, target_user_id)

        if can_view:
            return

        # Project admin cannot view this user (user exists but not in their projects)
        actor_id = user.id
        msg = (
            f"access_denied_project_scope: actor_user_id={actor_id},"
            f" target_user_id={target_user_id}, domain=user_management"
        )
        logger.warning(msg)
        raise ExtendedHTTPException(
            code=status.HTTP_403_FORBIDDEN,
            message="User not found in your projects",
            details="You can only view details for users who are members of projects you administer.",
            help="Contact an administrator if you need access to this user's information.",
        )

    # Regular users are denied
    logger.warning(f"access_denied_user_detail: actor_user_id={user.id}, domain=user_management")
    raise ExtendedHTTPException(
        code=status.HTTP_403_FORBIDDEN,
        message=ACCESS_DENIED_MESSAGE,
        details=_ADMIN_OR_PROJECT_ADMIN_REQUIRED,
        help=_CONTACT_ADMIN_HELP,
    )


def project_activity_instance_access(request: Request, project_instance_id: _uuid.UUID):
    """Allow platform roles any non-personal generation and project admins active generations only."""
    from codemie.clients.postgres import get_session
    from codemie.repository.application_repository import application_repository
    from codemie.repository.user_project_repository import user_project_repository
    from codemie.service.activity.activity_repository import activity_event_repository

    user = request.state.user
    with get_session() as session:
        project = application_repository.get_by_project_instance_id(session, project_instance_id)
        has_events = activity_event_repository.has_project_instance_events(project_instance_id, session)
        is_personal = project is not None and project.project_type == "personal"
        if not is_personal and (project is not None or has_events):
            if user.is_admin_or_maintainer:
                return
            if (
                project is not None
                and project.deleted_at is None
                and user_project_repository.is_admin(session, user.id, project.name)
            ):
                return

    logger.warning(f"access_denied_project_instance_scope: actor_user_id={user.id}, domain=activity_events")
    raise ExtendedHTTPException(
        code=status.HTTP_404_NOT_FOUND,
        message="Project activity history not found",
    )


def application_access_check(request: Request, app_name: str):
    """
    Checks if current user has access to application
    """
    if not request.state.user.has_access_to_application(app_name):
        actor_id = request.state.user.id
        msg = f"access_denied_application: actor_user_id={actor_id}, resource={app_name}, domain=user_management"
        logger.warning(msg)
        raise ExtendedHTTPException(
            code=status.HTTP_403_FORBIDDEN,
            message=ACCESS_DENIED_MESSAGE,
            details=f"You do not have permission to access the application '{app_name}'.",
            help="If you believe you should have access to this application, "
            "please contact your system administrator or the application owner.",
        )


def project_access_check(user: User, project_name: str):
    if not user.has_access_to_application(project_name):
        logger.warning(
            f"access_denied_project: actor_user_id={user.id}, resource={project_name}, domain=user_management"
        )
        raise ExtendedHTTPException(
            code=status.HTTP_403_FORBIDDEN,
            message=ACCESS_DENIED_MESSAGE,
            details=f"You do not have permission to access the project '{project_name}'.",
            help="If you believe you should have access to this project, "
            "please contact your system administrator or the project owner.",
        )


def kb_access_check(request: Request, name: str):
    """
    Checks if current user has access to knowledge base
    """
    if not request.state.user.has_access_to_kb(name):
        logger.warning(
            f"access_denied_kb: actor_user_id={request.state.user.id}, resource={name}, domain=user_management"
        )
        raise ExtendedHTTPException(
            code=status.HTTP_403_FORBIDDEN,
            message=ACCESS_DENIED_MESSAGE,
            details=f"You do not have permission to access the knowledge base '{name}'.",
            help="If you believe you should have access to this knowledge base, "
            "please contact your system administrator or the knowledge base owner.",
        )
