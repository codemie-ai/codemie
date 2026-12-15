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

"""Service layer for MCP Configuration Catalog management.

Handles business logic for CRUD operations on MCP server configurations.
"""

from __future__ import annotations

import dataclasses
import uuid
from typing import Any, Dict, Literal, Optional
from collections.abc import Callable

import sqlalchemy as sa
from fastapi import status
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import CreatedByUser
from codemie.repository.mcp_config_repository import mcp_config_repository
from codemie.enterprise.mcp_auth.dependencies import (
    _is_missing_required_value,
    has_any_credentials_for_auth_config,
    invalidate_credentials_for_auth_config,
    is_mcp_auth_enabled,
    validate_auth_config_on_save,
)
from codemie.rest_api.models.mcp_config import (
    ConfigWarning,
    MCPConfig,
    MCPConfigCloneRequest,
    MCPConfigCreateRequest,
    MCPConfigListFilters,
    MCPConfigListResponse,
    MCPConfigResponse,
    MCPConfigSortBy,
    MCPServerConfigData,
    MCPConfigUpdateRequest,
    MCPConfigTestResponse,
    MCPTestStatus,
)
from codemie.rest_api.models.assistant import MCPServerCheckRequest, MCPServerDetails
from codemie.rest_api.models.mcp_server_rows import AssistantMcpServer, SkillMcpServer, WorkflowMcpServer
from codemie.rest_api.security.user import User
from codemie.service.encryption.base_encryption_service import BaseEncryptionService
from codemie.service.encryption.encryption_factory import EncryptionFactory
from codemie.service.mcp.access_control import MCPAccessControlService
from codemie.service.mcp.link_predicate import count_assets_using_config, uses_catalogue_clause
from codemie.service.mcp.mcp_tester import (
    MISSING_CREDENTIALS_CATEGORY,
    RESTRICTED_MODE_CATEGORY,
    MCPServerTester,
)
from codemie.service.mcp.models import missing_required_env_vars


# Constants for error messages
MCP_CONFIG_NOT_FOUND_MESSAGE = "MCP configuration not found"
VERIFY_CONFIG_ID_HELP = "Verify the configuration ID"
_AUTH_CONFIG_ID_INDEX = "ix_mcp_configs_auth_config_id"
_OAUTH2_AUTH_TYPE = "oauth2"
_CONFIDENTIAL_CLIENT_TYPE = "confidential"
_HAS_CLIENT_SECRET_FIELD = "has_client_secret"
_CLIENT_SECRET_FIELD = "client_secret"
_AUTH_CONFIG_ID_FIELD = "id"
_AUTH_CONFIG_ID_IMMUTABLE_MESSAGE = "auth_config.id cannot be changed after credentials have been stored"
_AUTH_CONFIG_ID_IN_USE_MESSAGE = "auth_config.id already in use"
_AUTH_CONFIG_ID_IN_USE_DETAILS = "Another MCP configuration already uses this auth_config.id value"
_TOKEN_INVALIDATION_FAILED_MESSAGE = "Token invalidation failed. Configuration not saved. Please retry."


def _assistant_link_counter() -> Callable[[Session, list[str]], dict[str, int]]:
    # Deferred import: assistant_repository -> ... -> mcp_config_service (circular).
    from codemie.service.assistant.assistant_repository import AssistantRepository

    return AssistantRepository().count_linked_by_mcp_config


def _skill_link_counter() -> Callable[[Session, list[str]], dict[str, int]]:
    from codemie.repository.skill_repository import SkillRepository

    return SkillRepository.count_linked_by_mcp_config


def _count_workflow_links(session: Session, config_ids: list[str]) -> dict[str, int]:
    """Distinct workflows using each config, over all workflows (autonomous included), from the projection table."""
    return count_assets_using_config(session, WorkflowMcpServer, WorkflowMcpServer.workflow_id, config_ids)


def _workflow_link_counter() -> Callable[[Session, list[str]], dict[str, int]]:
    return _count_workflow_links


@dataclasses.dataclass(frozen=True)
class LinkedAssetType:
    """An asset type whose MCP servers live in a row table and can link a catalogue config."""

    asset_type: str
    row_table: str
    response_field: str
    counter: Callable[[], Callable[[Session, list[str]], dict[str, int]]]
    row_model: type
    asset_fk: str


def _is_auth_config_id_conflict(e: IntegrityError) -> bool:
    """Return True when *e* is a uniqueness violation on ix_mcp_configs_auth_config_id.

    Detection strategy (in priority order):

    1. ``diag.constraint_name`` — driver-agnostic structured metadata.  psycopg2
       ``UniqueViolation``, psycopg3, and other PostgreSQL DBAPI drivers all populate
       ``.diag.constraint_name`` for constraint violations.  No ``isinstance`` guard is
       used; any exception that exposes ``.diag.constraint_name`` is handled here.
    2. ``str(e)`` substring search — fallback for DBAPI drivers that do not expose
       structured diagnostics (e.g. asyncpg, plain JDBC wrappers).
    """
    orig = e.orig
    if orig is not None:
        # Primary: driver-agnostic structured diagnostics.
        constraint = getattr(getattr(orig, "diag", None), "constraint_name", None)
        if constraint is not None:
            return constraint == _AUTH_CONFIG_ID_INDEX
        # diag absent or constraint_name is None — fall through to string inspection
    # Fallback: string inspection
    return _AUTH_CONFIG_ID_INDEX in str(e)


_FOREIGN_KEY_VIOLATION_SQLSTATE = "23503"


def _is_foreign_key_violation(e: IntegrityError) -> bool:
    """Return True when *e* is a PostgreSQL foreign key violation (SQLSTATE 23503).

    Reads the SQLSTATE from the driver (psycopg2 ``pgcode``, psycopg3 ``sqlstate``, or ``diag.sqlstate``),
    falling back to the server message text for drivers that expose none.
    """
    orig = e.orig
    if orig is not None:
        code = (
            getattr(orig, "pgcode", None)
            or getattr(orig, "sqlstate", None)
            or getattr(getattr(orig, "diag", None), "sqlstate", None)
        )
        if code is not None:
            return code == _FOREIGN_KEY_VIOLATION_SQLSTATE
    return "violates foreign key constraint" in str(e)


def _get_auth_config_validation_errors(config: MCPServerConfigData | dict[str, Any] | None) -> list[str]:
    if isinstance(config, dict):
        config = MCPServerConfigData.model_validate(config)

    if config is None or config.auth_config is None:
        return []

    is_http_transport = bool(config.url and config.url.strip()) or config.type == "streamable-http"
    transport = "http" if is_http_transport else "stdio"
    return validate_auth_config_on_save(config.auth_config, transport)


def _get_raw_auth_config(config: MCPServerConfigData | dict[str, Any] | None) -> dict[str, Any] | None:
    if config is None:
        return None

    if isinstance(config, dict):
        auth_config = config.get("auth_config")
        return auth_config if isinstance(auth_config, dict) else None

    if isinstance(config, MCPServerConfigData):
        return config.auth_config

    return None


def _is_confidential_oauth2_auth_config(auth_config: dict[str, Any] | None) -> bool:
    return bool(
        auth_config
        and auth_config.get("auth_type") == _OAUTH2_AUTH_TYPE
        and auth_config.get("client_type") == _CONFIDENTIAL_CLIENT_TYPE
    )


def _strip_response_only_auth_metadata(auth_config: dict[str, Any] | None) -> None:
    if auth_config is not None:
        auth_config.pop(_HAS_CLIENT_SECRET_FIELD, None)


def _remove_client_secret_fields(auth_config: dict[str, Any] | None) -> None:
    if auth_config is None:
        return

    auth_config.pop(_CLIENT_SECRET_FIELD, None)


def _get_auth_config_id(auth_config: dict[str, Any] | None) -> str | None:
    if auth_config is None:
        return None

    auth_config_id = auth_config.get(_AUTH_CONFIG_ID_FIELD)
    if _is_missing_required_value(auth_config_id):
        return None

    return auth_config_id


def _ensure_auth_config_id(auth_config: dict[str, Any] | None) -> None:
    if auth_config is None or _get_auth_config_id(auth_config) is not None:
        return

    auth_config[_AUTH_CONFIG_ID_FIELD] = str(uuid.uuid4())


def _invalidate_removed_auth_config(previous_auth_config_id: str | None) -> None:
    if previous_auth_config_id is None:
        return

    # Story 2.5 also reuses this helper for non-removal auth_config modifications.
    try:
        invalidate_credentials_for_auth_config(previous_auth_config_id)
    except Exception as exc:
        logger.warning(
            "Rejecting MCP config save due to token invalidation failure "
            f"auth_config_id={previous_auth_config_id}: {exc}"
        )
        raise ExtendedHTTPException(
            code=status.HTTP_503_SERVICE_UNAVAILABLE,
            message=_TOKEN_INVALIDATION_FAILED_MESSAGE,
            details="Stored credentials could not be invalidated before saving the configuration change",
            help="Retry the save after token invalidation succeeds",
        ) from exc


def _get_stored_encrypted_secret(config: MCPServerConfigData | dict[str, Any] | None) -> str | None:
    auth_config = _get_raw_auth_config(config)
    if not _is_confidential_oauth2_auth_config(auth_config):
        return None

    client_secret = auth_config.get(_CLIENT_SECRET_FIELD)
    if _is_missing_required_value(client_secret):
        return None

    return client_secret


def _validate_auth_config_for_save(
    config: MCPServerConfigData | dict[str, Any] | None,
    config_id: str | None = None,
) -> None:
    errors = _get_auth_config_validation_errors(config)
    if not errors:
        return

    config_ref = f" config_id={config_id}" if config_id else ""
    logger.warning(f"Rejecting MCP config save due to auth_config validation failure{config_ref}")
    raise ExtendedHTTPException(
        code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        message="Invalid auth_config",
        details="; ".join(errors),
        help="Fix the auth_config validation errors and retry the save",
    )


class MCPConfigService:
    """Service for managing MCP server configurations"""

    encryption_service: BaseEncryptionService = EncryptionFactory().get_current_encryption_service()

    @classmethod
    def _encrypt_confidential_client_secret(cls, auth_config: dict[str, Any]) -> None:
        client_secret = auth_config.get(_CLIENT_SECRET_FIELD)
        if _is_missing_required_value(client_secret):
            _remove_client_secret_fields(auth_config)
            return

        auth_config[_CLIENT_SECRET_FIELD] = cls.encryption_service.encrypt(client_secret)

    @classmethod
    def _prepare_auth_config_for_persistence(
        cls,
        auth_config: dict[str, Any] | None,
        existing_encrypted_secret: str | None = None,
        incoming_auth_config: dict[str, Any] | None = None,
    ) -> None:
        if auth_config is None:
            return

        if not _is_confidential_oauth2_auth_config(auth_config):
            _remove_client_secret_fields(auth_config)
            return

        if incoming_auth_config is None:
            cls._encrypt_confidential_client_secret(auth_config)
            return

        incoming_client_secret = incoming_auth_config.get(_CLIENT_SECRET_FIELD)
        if _CLIENT_SECRET_FIELD in incoming_auth_config and not _is_missing_required_value(incoming_client_secret):
            auth_config[_CLIENT_SECRET_FIELD] = cls.encryption_service.encrypt(incoming_client_secret)
            return

        if existing_encrypted_secret is not None:
            auth_config[_CLIENT_SECRET_FIELD] = existing_encrypted_secret
            return

        auth_config.pop(_CLIENT_SECRET_FIELD, None)

    @classmethod
    def create(cls, request: MCPConfigCreateRequest, user: User) -> MCPConfigResponse:
        """
        Create a new MCP configuration.

        Args:
            request: MCP configuration creation request
            user: Authenticated user

        Returns:
            Created MCP configuration

        Raises:
            ExtendedHTTPException: If creation fails or duplicate exists
        """
        logger.info(f"Creating MCP config: {request.name} for user: {user.id}")

        # Check for duplicate name for this user
        existing = MCPConfig.get_by_fields(
            {
                "name": request.name,
                "user_id": user.id,
            }
        )
        if existing:
            raise ExtendedHTTPException(
                code=status.HTTP_400_BAD_REQUEST,
                message="MCP configuration already exists",
                details=f"An MCP configuration with name '{request.name}' already exists",
                help="Use a different name or update the existing configuration",
            )

        auth_config = _get_raw_auth_config(request.config)
        _strip_response_only_auth_metadata(auth_config)
        _ensure_auth_config_id(auth_config)
        _validate_auth_config_for_save(request.config)
        # Intentionally mutate the request config in place before persistence so
        # the stored raw auth_config dict matches the validated/encrypted payload.
        cls._prepare_auth_config_for_persistence(auth_config)

        # Create MCP config
        mcp_config = MCPConfig(
            name=request.name,
            description=request.description,
            server_home_url=request.server_home_url,
            source_url=request.source_url,
            logo_url=request.logo_url,
            categories=request.categories,
            config=request.config,
            required_env_vars=request.required_env_vars,
            user_id=user.id,
            is_public=True,  # Since only administrators can create MCP configs, they are public by default
            is_system=True,  # Since only administrators can create MCP configs, they are system configs
            created_by=CreatedByUser(
                id=user.id,
                name=user.name,
                username=user.username,
            ),
            is_active=True,
        )

        # Save to database — catch unique-index violations for auth_config.id
        try:
            save_response = mcp_config.save()
        except IntegrityError as e:
            if _is_auth_config_id_conflict(e):
                raise ExtendedHTTPException(
                    code=status.HTTP_409_CONFLICT,
                    message=_AUTH_CONFIG_ID_IN_USE_MESSAGE,
                    details=_AUTH_CONFIG_ID_IN_USE_DETAILS,
                    help="Use a unique auth_config.id for this MCP server",
                ) from e
            raise
        logger.info(f"MCP config created: {save_response}")

        response = cls._to_response(mcp_config)
        cls._apply_linked_counts([response])
        return response

    @classmethod
    def clone_from_form(cls, config_id: str, request: MCPConfigCloneRequest, user: User) -> MCPConfigResponse:
        """
        Create an MCP configuration from a submitted clone form payload.

        Mirrors ``create``'s validation/persistence pipeline, but copies ``is_system``/``is_public``
        from the source (never from the request) and carries over the source's encrypted
        ``client_secret`` the same way ``update`` does when the request leaves it unchanged.

        Args:
            config_id: ID of the configuration being cloned (system-provided sources are allowed)
            request: Submitted clone form payload
            user: Cloning user; becomes owner and creator of the copy

        Returns:
            The persisted clone

        Raises:
            ExtendedHTTPException: 404 unknown source, 400 duplicate name, 422 invalid auth_config,
                409 auth_config.id conflict
        """
        logger.info(f"Cloning MCP config: source_id={config_id} user_id={user.id}")

        source = MCPConfig.find_by_id(config_id)
        if not source:
            raise ExtendedHTTPException(
                code=status.HTTP_404_NOT_FOUND,
                message=MCP_CONFIG_NOT_FOUND_MESSAGE,
                details=f"No MCP configuration found with id: {config_id}",
                help=VERIFY_CONFIG_ID_HELP,
            )

        existing = MCPConfig.get_by_fields(
            {
                "name": request.name,
                "user_id": user.id,
            }
        )
        if existing:
            raise ExtendedHTTPException(
                code=status.HTTP_400_BAD_REQUEST,
                message="Name already exists",
                details=f"An MCP configuration with name '{request.name}' already exists",
                help="Use a different name",
            )

        auth_config = _get_raw_auth_config(request.config)
        _strip_response_only_auth_metadata(auth_config)
        if isinstance(auth_config, dict):
            auth_config[_AUTH_CONFIG_ID_FIELD] = str(uuid.uuid4())
        _validate_auth_config_for_save(request.config)
        # Intentionally mutate the request config in place before persistence so
        # the stored raw auth_config dict matches the validated/encrypted payload.
        cls._prepare_auth_config_for_persistence(
            auth_config,
            existing_encrypted_secret=_get_stored_encrypted_secret(source.config),
            incoming_auth_config=auth_config,
        )

        mcp_config = MCPConfig(
            id=str(uuid.uuid4()),
            name=request.name,
            description=request.description,
            server_home_url=request.server_home_url,
            source_url=request.source_url,
            logo_url=request.logo_url,
            categories=request.categories,
            config=request.config,
            required_env_vars=request.required_env_vars,
            user_id=user.id,
            is_public=source.is_public,
            is_system=source.is_system,
            created_by=CreatedByUser(
                id=user.id,
                name=user.name,
                username=user.username,
            ),
            is_active=True,
        )

        # Save to database — catch unique-index violations for auth_config.id
        try:
            save_response = mcp_config.save()
        except IntegrityError as e:
            if _is_auth_config_id_conflict(e):
                raise ExtendedHTTPException(
                    code=status.HTTP_409_CONFLICT,
                    message=_AUTH_CONFIG_ID_IN_USE_MESSAGE,
                    details=_AUTH_CONFIG_ID_IN_USE_DETAILS,
                    help="Retry the clone; a new auth_config.id is generated on every attempt",
                ) from e
            raise
        logger.info(f"MCP config cloned: source_id={config_id} clone_id={mcp_config.id} save_response={save_response}")

        response = cls._to_response(mcp_config)
        cls._apply_linked_counts([response])
        return response

    @classmethod
    def get_by_id(
        cls,
        config_id: str,
        user: User | None = None,  # noqa: ARG003 - kept for call-site stability
        *,
        include_counts: bool,
    ) -> MCPConfigResponse:
        """
        Get MCP configuration by ID.

        Args:
            config_id: MCP configuration ID
            user: Requesting user
            include_counts: Fill the linked assets counts; pass True only after an admin / maintainer
                check. Required on purpose: counts stay null unless the caller asks for them.

        Returns:
            MCP configuration

        Raises:
            ExtendedHTTPException: If not found
        """
        mcp_config = MCPConfig.find_by_id(config_id)
        if not mcp_config:
            raise cls._not_found(config_id)

        response = cls._to_response(mcp_config)
        if include_counts:
            cls._apply_linked_counts([response])
        return response

    @classmethod
    def _not_found(cls, config_id: str) -> ExtendedHTTPException:
        return ExtendedHTTPException(
            code=status.HTTP_404_NOT_FOUND,
            message=MCP_CONFIG_NOT_FOUND_MESSAGE,
            details=f"No MCP configuration found with id: {config_id}",
            help=VERIFY_CONFIG_ID_HELP,
        )

    @classmethod
    def _load_test_integration(cls, settings_id: str, user: User):
        """Load and authorize the integration used for a test run (never trusts client-supplied settings)."""
        # Deferred import: settings_util -> service.assistant -> ... -> mcp.toolkit_service (circular).
        from codemie.service.settings.settings_util import search_settings_by_id, user_can_access_setting
        from codemie_tools.base.models import CredentialTypes

        setting = search_settings_by_id(settings_id)
        if setting is None:
            raise ExtendedHTTPException(
                code=status.HTTP_404_NOT_FOUND,
                message="Integration not found",
                details=f"No integration found with id: {settings_id}",
                help="Select an existing MCP integration or create a new one.",
            )
        if setting.credential_type != CredentialTypes.ENVIRONMENT_VARS:
            raise ExtendedHTTPException(
                code=status.HTTP_400_BAD_REQUEST,
                message="Invalid integration type",
                details="The selected integration is not an MCP integration.",
                help="Select an integration of type MCP.",
            )
        if not user_can_access_setting(setting, user, None, marketplace=True):
            raise ExtendedHTTPException(
                code=status.HTTP_403_FORBIDDEN,
                message="Integration is not accessible",
                details="You do not have access to the selected integration.",
                help="Select an integration you own or one shared with your project.",
            )
        return setting

    @classmethod
    def _missing_required_env_vars(cls, mcp_config: MCPConfig, setting) -> list[str]:
        """Names of required env vars provided neither by config.env literals nor by the integration (keys only)."""
        config_env = (mcp_config.config.env or {}) if mcp_config.config else {}
        setting_env = {cred.key: cred.value for cred in setting.credential_values or []} if setting is not None else {}
        return missing_required_env_vars(mcp_config.required_env_vars, config_env, setting_env)

    @classmethod
    def test(cls, config_id: str, user: User, settings_id: str | None = None) -> MCPConfigTestResponse:
        """
        Test a saved MCP configuration. The outcome is returned and never persisted.

        Args:
            settings_id: Optional MCP integration whose credentials are merged into the server env.

        Raises:
            ExtendedHTTPException: If the config or integration is not found, of the wrong type, or inaccessible
        """
        mcp_config = MCPConfig.find_by_id(config_id)
        if not mcp_config:
            raise cls._not_found(config_id)

        setting = cls._load_test_integration(settings_id, user) if settings_id else None

        missing = cls._missing_required_env_vars(mcp_config, setting)
        if missing:
            # Variable names are not secrets; the server is never contacted.
            return MCPConfigTestResponse(
                status=MCPTestStatus.FAILURE,
                message=f"Missing required credentials: {', '.join(missing)}",
                error_category=MISSING_CREDENTIALS_CATEGORY,
            )

        server = MCPServerDetails(
            name=mcp_config.name,
            mcp_config_id=mcp_config.id,
            config=mcp_config.config.model_dump() if mcp_config.config else None,
            # Explicit admin action: test even inactive configs (a disabled server would be skipped
            # by the toolkit service and yield a false "no tools" warning).
            enabled=True,
            settings=setting,
        )

        # In restricted mode, filter_for_runtime silently drops inactive/non-public catalog
        # entries; without this check that drop surfaces as a misleading "no tools" warning
        # instead of explaining that restricted mode is blocking the test.
        if not MCPAccessControlService.filter_for_runtime([server]):
            return MCPConfigTestResponse(
                status=MCPTestStatus.FAILURE,
                message=(
                    "This configuration is inactive or not public, so restricted mode "
                    "prevents it from being used at runtime."
                ),
                error_category=RESTRICTED_MODE_CATEGORY,
            )

        result = MCPServerTester(MCPServerCheckRequest(mcp_server=server), user).run_test()
        return MCPConfigTestResponse(**dataclasses.asdict(result))

    @classmethod
    def update(cls, config_id: str, request: MCPConfigUpdateRequest) -> MCPConfigResponse:
        """
        Update an existing MCP configuration.

        Args:
            config_id: MCP configuration ID
            request: Update request with fields to change

        Returns:
            Updated MCP configuration

        Raises:
            ExtendedHTTPException: If not found or update fails
        """
        logger.info(f"Updating MCP config: {config_id}")

        # Get existing config
        mcp_config = MCPConfig.find_by_id(config_id)
        if not mcp_config:
            raise cls._not_found(config_id)

        # Check for name conflict if name is being changed
        if request.name and request.name != mcp_config.name:
            existing = MCPConfig.get_by_fields(
                {
                    "name": request.name,
                    "user_id": mcp_config.user_id,
                }
            )
            if existing and existing.id != config_id:
                raise ExtendedHTTPException(
                    code=status.HTTP_400_BAD_REQUEST,
                    message="Name already exists",
                    details=f"An MCP configuration with name '{request.name}' already exists",
                    help="Use a different name",
                )

        # Update fields that are provided
        previous_auth_config = _get_raw_auth_config(mcp_config.config)
        previous_auth_config_for_comparison = dict(previous_auth_config) if previous_auth_config else None
        previous_auth_config_id = _get_auth_config_id(previous_auth_config)
        existing_encrypted_secret = _get_stored_encrypted_secret(mcp_config.config)

        update_data = request.model_dump(exclude_unset=True)
        for field, value in update_data.items():
            setattr(mcp_config, field, value)

        request_fields_set = getattr(request, "model_fields_set", set(update_data))
        cls._apply_config_field_update(
            mcp_config,
            request_fields_set,
            request,
            update_data=update_data,
            previous_auth_config_id=previous_auth_config_id,
            previous_auth_config_for_comparison=previous_auth_config_for_comparison,
            existing_encrypted_secret=existing_encrypted_secret,
            config_id=config_id,
        )

        # Save changes — catch unique-index violations for auth_config.id
        try:
            mcp_config.update()
        except IntegrityError as e:
            if _is_auth_config_id_conflict(e):
                raise ExtendedHTTPException(
                    code=status.HTTP_409_CONFLICT,
                    message=_AUTH_CONFIG_ID_IN_USE_MESSAGE,
                    details=_AUTH_CONFIG_ID_IN_USE_DETAILS,
                    help="Use a unique auth_config.id for this MCP server",
                ) from e
            raise
        logger.info(f"MCP config updated: {config_id}")

        response = cls._to_response(mcp_config)
        cls._apply_linked_counts([response])
        return response

    @classmethod
    def _apply_config_field_update(
        cls,
        mcp_config: Any,
        request_fields_set: set,
        request: Any,
        *,
        update_data: dict,
        previous_auth_config_id: str | None,
        previous_auth_config_for_comparison: dict | None,
        existing_encrypted_secret: str | None,
        config_id: str,
    ) -> None:
        if "config" not in request_fields_set:
            return
        if mcp_config.config is not None:
            auth_config = _get_raw_auth_config(mcp_config.config)
            if auth_config is not None:
                _strip_response_only_auth_metadata(auth_config)
                if previous_auth_config_id is None:
                    _ensure_auth_config_id(auth_config)
                elif _get_auth_config_id(auth_config) is None:
                    auth_config[_AUTH_CONFIG_ID_FIELD] = previous_auth_config_id

                current_auth_config_id = _get_auth_config_id(auth_config)
                if (
                    previous_auth_config_id is not None
                    and current_auth_config_id != previous_auth_config_id
                    and is_mcp_auth_enabled()
                    and has_any_credentials_for_auth_config(previous_auth_config_id)
                ):
                    raise ExtendedHTTPException(
                        code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        message=_AUTH_CONFIG_ID_IMMUTABLE_MESSAGE,
                        details=(
                            "Stored credentials already exist for "
                            f"auth_config.id '{previous_auth_config_id}', "
                            f"requested change to '{current_auth_config_id}'"
                        ),
                        help="Keep the existing auth_config.id or remove stored credentials before changing it",
                    )

                _validate_auth_config_for_save(mcp_config.config, config_id=config_id)
                cls._prepare_auth_config_for_persistence(
                    auth_config,
                    existing_encrypted_secret=existing_encrypted_secret,
                    incoming_auth_config=_get_raw_auth_config(getattr(request, "config", update_data.get("config"))),
                )

            final_auth_config = _get_raw_auth_config(mcp_config.config)
            if previous_auth_config_for_comparison != final_auth_config and previous_auth_config_id is not None:
                _invalidate_removed_auth_config(previous_auth_config_id)
        elif previous_auth_config_for_comparison is not None and previous_auth_config_id is not None:
            _invalidate_removed_auth_config(previous_auth_config_id)

    @classmethod
    def delete(cls, config_id: str) -> Dict[str, str]:
        """
        Delete an MCP configuration.

        Args:
            config_id: MCP configuration ID

        Returns:
            Deletion confirmation

        Raises:
            ExtendedHTTPException: If not found or if system config
        """
        logger.info(f"Deleting MCP config: {config_id}")

        try:
            with Session(MCPConfig.get_engine()) as session:
                # The row lock makes the check atomic with the delete: writers that add a reference take a
                # share lock on this row, so they either finish first and are counted, or wait for us.
                mcp_config = session.exec(select(MCPConfig).where(MCPConfig.id == config_id).with_for_update()).first()
                if not mcp_config:
                    raise cls._not_found(config_id)

                linked = cls._locked_link_counts(session, config_id)
                if any(linked.values()):
                    raise cls._in_use_error(linked)

                cls._clear_unused_rows(session, config_id)
                session.delete(mcp_config)
                session.commit()
        except IntegrityError as exc:
            if not _is_foreign_key_violation(exc):
                raise
            # RESTRICT on a row that appeared after the count: the transaction rolled back, nothing is deleted.
            logger.warning(f"MCP config {config_id} delete refused by a foreign key: {type(exc.orig).__name__}")
            recount = cls._recount_after_conflict(config_id)
            if recount is not None and any(recount.values()):
                raise cls._in_use_error(recount) from exc
            raise ExtendedHTTPException(
                code=status.HTTP_409_CONFLICT,
                message="MCP configuration was modified by another request while deleting. Nothing was deleted. "
                "Please retry.",
                details={asset.response_field: None for asset in cls.LINKED_ASSET_TYPES},
                help="Retry the delete; nothing was changed",
            ) from exc

        logger.info(f"MCP config deleted: {config_id}")
        return {"status": "deleted", "id": config_id}

    @classmethod
    def _in_use_error(cls, linked: dict[str, int]) -> ExtendedHTTPException:
        """The 409 for a config that assets still use, with per-type counts as details."""
        return ExtendedHTTPException(
            code=status.HTTP_409_CONFLICT,
            message=f"Cannot delete MCP configuration in use: {cls._linked_summary(linked)}",
            details=linked,
            help=f"Remove this MCP server from all {cls._asset_names()} before deleting",
        )

    @classmethod
    def _recount_after_conflict(cls, config_id: str) -> dict[str, int] | None:
        """Per-type counts read after the rollback; None when any type could not be read (never a mix)."""
        counts = cls._linked_counts([config_id])
        if any(counts[asset.response_field] is None for asset in cls.LINKED_ASSET_TYPES):
            return None
        return {
            asset.response_field: counts[asset.response_field].get(config_id, 0) for asset in cls.LINKED_ASSET_TYPES
        }

    @classmethod
    def _asset_names(cls) -> str:
        """The linked asset types in prose: "assistants, skills and workflows"."""
        names = [asset.asset_type for asset in cls.LINKED_ASSET_TYPES]
        return f"{', '.join(names[:-1])} and {names[-1]}" if len(names) > 1 else names[0]

    @classmethod
    def _linked_summary(cls, linked: dict[str, int]) -> str:
        """Per-type counts as "Assistants 2, Skills 1, Workflows 0", keyed by each type's response field."""
        return ", ".join(
            f"{asset.asset_type.capitalize()} {linked.get(asset.response_field, 0)}" for asset in cls.LINKED_ASSET_TYPES
        )

    @classmethod
    def _locked_link_counts(cls, session: Session, config_id: str) -> dict[str, int]:
        """Distinct linked assets per type for one config, counted inside the caller's locking transaction."""
        return {
            asset.response_field: asset.counter()(session, [config_id]).get(config_id, 0)
            for asset in cls.LINKED_ASSET_TYPES
        }

    @classmethod
    def _clear_unused_rows(cls, session: Session, config_id: str) -> None:
        """Strip the config from the rows that reference it without using it (`uses_catalogue_clause`).

        Disabled custom copies keep their row and lose the id; other disabled rows are removed. A row that
        does use the config is never touched: the foreign key then refuses the delete.
        Logs asset and config ids, never row content.
        """
        for asset in cls.LINKED_ASSET_TYPES:
            row = asset.row_model
            asset_id_column = getattr(row, asset.asset_fk)
            unused = sa.and_(row.mcp_config_id == config_id, sa.not_(uses_catalogue_clause(row)))
            nulled = session.execute(
                sa.update(row)
                .where(unused, row.use_custom_config.is_(True))
                .values(mcp_config_id=None)
                .returning(asset_id_column),
                execution_options={"synchronize_session": False},
            ).scalars()
            for asset_id in nulled:
                logger.info(
                    f"MCP config delete: custom copy in {asset.row_table} of {asset.asset_type} {asset_id} "
                    f"lost config id {config_id}"
                )
            removed = session.execute(
                sa.delete(row).where(unused).returning(asset_id_column),
                execution_options={"synchronize_session": False},
            ).scalars()
            for asset_id in removed:
                logger.info(
                    f"MCP config delete: removed unused row in {asset.row_table} of {asset.asset_type} "
                    f"{asset_id} for config {config_id}"
                )

    @classmethod
    def list_configs(  # noqa: PLR0913 - filters and sort of the list endpoint
        cls,
        user: User,  # noqa: ARG003 - `user` is kept for call-site stability
        page: int = 0,
        per_page: int = 20,
        category: Optional[str] = None,
        search: Optional[str] = None,
        is_public: Optional[bool] = None,
        active_only: bool = True,
        *,
        include_counts: bool,
        sort_by_usage: Optional[Literal["asc", "desc"]] = None,
        sort_by: MCPConfigSortBy | None = None,
        sort_order: Literal["asc", "desc"] = "asc",
    ) -> MCPConfigListResponse:
        """
        List MCP configurations with filtering, sorting and pagination.

        Filtering, sorting and paging run in SQL through one session: the count and the page use the same filters.

        Args:
            user: Requesting user
            include_counts: Fill the linked assets counts of the page; pass True only after an admin /
                maintainer check. Required on purpose: counts stay null unless the caller asks for them.
            sort_by_usage: "desc" / "asc" orders by the sum of the linked asset counts (ties by name), computed for
                all matching configs before pagination. Honoured only with include_counts; without counts,
                or when a count fails, the order is by name.
            page: Page number (0-indexed)
            per_page: Items per page
            category: Filter by category
            search: Search in name and description
            is_public: Filter by public/private status (None = all)
            active_only: Only return active configurations
            sort_by: Sort key; None keeps the default order (name in code-point order, then id)
            sort_order: Direction for sort_by; ignored when sort_by is None. sort_by_usage, when honoured, wins.

        Returns:
            Paginated list of MCP configurations
        """
        logger.info(f"Listing MCP configs, page: {page}, per_page: {per_page}")

        filters = MCPConfigListFilters(
            category=category,
            search=search,
            is_public=is_public,
            active_only=active_only,
        )

        use_usage_sort = bool(include_counts and sort_by_usage)
        counts: dict[str, dict[str, int] | None] | None = None

        with get_session() as session:
            total = mcp_config_repository.count_configs(session, filters)
            # Usage order needs the counts of every match before paging, so it reads all matches and pages in memory.
            rows = mcp_config_repository.query_configs(
                session,
                filters,
                0 if use_usage_sort else page,
                max(total, 1) if use_usage_sort else per_page,
                sort_by=sort_by,
                sort_order=sort_order,
            )

        if use_usage_sort and rows:
            counts = cls._sort_by_usage(rows, sort_by_usage)
            rows = rows[page * per_page : (page + 1) * per_page]

        config_responses = [cls._to_response(row) for row in rows]
        if include_counts:
            cls._apply_linked_counts(config_responses, counts)

        return MCPConfigListResponse(
            total=total,
            configs=config_responses,
            page=page,
            per_page=per_page,
        )

    @classmethod
    def _sort_by_usage(
        cls, configs: list[MCPConfig], direction: Literal["asc", "desc"]
    ) -> dict[str, dict[str, int] | None]:
        """Order `configs` in place by the sum of their linked asset counts (ties by name); return the counts.

        When a count is unavailable the order is left as it is (by name) and a warning is logged.
        """
        counts = cls._linked_counts([config.id for config in configs])
        if any(by_id is None for by_id in counts.values()):
            logger.warning("Linked counts unavailable, MCP configs listed in name order")
            return counts
        sign = -1 if direction == "desc" else 1
        configs.sort(key=lambda x: (sign * sum(by_id.get(x.id, 0) for by_id in counts.values()), x.name))
        return counts

    @classmethod
    def find_by_name(cls, name: str, user_id: str) -> MCPConfig | None:
        """
        Find MCP configuration by name and user ID.

        Args:
            name: MCP config name
            user_id: User ID who owns the config

        Returns:
            MCPConfig if found, None otherwise
        """
        configs = MCPConfig.get_all_by_fields({"name": name, "user_id": user_id})
        return configs[0] if configs else None

    LINKED_ASSET_TYPES: tuple[LinkedAssetType, ...] = (
        LinkedAssetType(
            "assistants",
            "assistant_mcp_servers",
            "linked_assistants_count",
            _assistant_link_counter,
            AssistantMcpServer,
            "assistant_id",
        ),
        LinkedAssetType(
            "skills", "skill_mcp_servers", "linked_skills_count", _skill_link_counter, SkillMcpServer, "skill_id"
        ),
        LinkedAssetType(
            "workflows",
            "workflow_mcp_servers",
            "linked_workflows_count",
            _workflow_link_counter,
            WorkflowMcpServer,
            "workflow_id",
        ),
    )

    @classmethod
    def _linked_counts(cls, config_ids: list[str]) -> dict[str, dict[str, int] | None]:
        """Link counts per asset type (keyed by response field); None for a type whose count failed.

        One grouped query per type, all in one session of their own, each in a SAVEPOINT, so a failed
        count neither breaks the other type nor touches the caller's transaction.
        """
        counts: dict[str, dict[str, int] | None] = dict.fromkeys(
            (asset.response_field for asset in cls.LINKED_ASSET_TYPES), None
        )
        try:
            with Session(MCPConfig.get_engine()) as session:
                for asset in cls.LINKED_ASSET_TYPES:
                    try:
                        with session.begin_nested():
                            counts[asset.response_field] = asset.counter()(session, config_ids)
                    except Exception as exc:
                        logger.warning(
                            f"Linked {asset.asset_type} count on {asset.row_table} failed, counts left null: {exc}"
                        )
        except Exception as exc:
            logger.warning(f"Linked assets count session failed, counts left null: {exc}")
        return counts

    @classmethod
    def _apply_linked_counts(
        cls,
        responses: list[MCPConfigResponse],
        counts: dict[str, dict[str, int] | None] | None = None,
    ) -> None:
        """Fill the global linked assistants/skills/workflows counts, one grouped query per asset type.

        `counts` are reused when the caller already computed them for these ids (the sorted list does).
        """
        config_ids = [response.id for response in responses]
        if not config_ids:
            return

        if counts is None:
            counts = cls._linked_counts(config_ids)
        for response in responses:
            for field, by_id in counts.items():
                setattr(response, field, None if by_id is None else by_id.get(response.id, 0))

    @classmethod
    def _to_response(cls, mcp_config: MCPConfig) -> MCPConfigResponse:
        """
        Convert MCPConfig model to response model.

        Args:
            mcp_config: MCP configuration database model

        Returns:
            MCPConfigResponse
        """
        response = MCPConfigResponse(**mcp_config.model_dump())

        if response.config and response.config.auth_config is not None:
            response.config = response.config.model_copy(deep=True)
            auth_config = dict(response.config.auth_config)
            if auth_config.get("auth_type") == _OAUTH2_AUTH_TYPE:
                auth_config[_HAS_CLIENT_SECRET_FIELD] = not _is_missing_required_value(
                    auth_config.get(_CLIENT_SECRET_FIELD)
                )
                auth_config.pop(_CLIENT_SECRET_FIELD, None)
            response.config.auth_config = auth_config

        if response.config and response.config.auth_config is not None and not is_mcp_auth_enabled():
            response.warnings.append(
                ConfigWarning(
                    code="inactive_auth_config",
                    message=(
                        f"Auth configuration exists for '{response.name}' but MCP Authorization is not active "
                        "(enterprise package not installed or MCP_AUTH_ENABLED not set)"
                    ),
                    action=(
                        "Enable MCP_AUTH_ENABLED and install the enterprise package, or remove the unused auth_config"
                    ),
                )
            )
        return response
