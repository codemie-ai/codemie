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

"""Service for managing assistant version operations"""

from types import SimpleNamespace
from typing import Any, Optional
from datetime import datetime, UTC

from codemie.configs.marketplace_management import is_approval_gate_armed
from codemie.configs.logger import logger
from codemie.rest_api.models.assistant import (
    Assistant,
    AssistantConfiguration,
    AssistantRequest,
    AssistantType,
    AssistantVersionHistoryResponse,
    RESERVED_CONFIG_FIELDS,
    derive_assistant_type,
)
from codemie.rest_api.models.mcp_restore import DisabledMcpServer
from codemie.rest_api.security.user import User
from codemie.service.assistant.assistant_share_service import AssistantShareService
from codemie.service.external_agent.kinds import ensure_publishable, kind_of, reserved_config_values
from codemie.service.mcp.access_control import MCPAccessControlService
from codemie.core.models import CreatedByUser
from codemie.core.exceptions import ExtendedHTTPException
from fastapi import status


# The marketplace statuses at which an edit is held for review, as the update route reads them
_LISTED_STATUSES = frozenset({"APPROVED", "PENDING_REVIEW"})


class AssistantVersionService:
    """Service for managing assistant version operations"""

    @classmethod
    def create_initial_version(
        cls, assistant: Assistant, request: AssistantRequest, user: User
    ) -> AssistantConfiguration:
        """
        Create the initial version (version 1) for a new assistant.

        Args:
            assistant: The newly created assistant master record
            request: The assistant creation request
            user: The user creating the assistant

        Returns:
            The created version configuration
        """
        logger.info(f"Creating initial version for assistant {assistant.id}")

        config = AssistantConfiguration(
            assistant_id=assistant.id,
            version_number=1,
            description=request.description or "",
            system_prompt=request.system_prompt or "",
            llm_model_type=request.llm_model_type,
            enable_image_generation=request.enable_image_generation,
            file_attachment_enabled=request.file_attachment_enabled,
            hide_tool_outputs=request.hide_tool_outputs,
            image_generation_model=request.image_generation_model,
            temperature=request.temperature,
            top_p=request.top_p,
            effort=request.effort,
            tools_tokens_size_limit=request.tools_tokens_size_limit,
            context=request.context,
            toolkits=request.toolkits,
            disabled_context_tools=request.disabled_context_tools or [],
            mcp_servers=request.mcp_servers,
            assistant_ids=request.assistant_ids,
            conversation_starters=request.conversation_starters,
            bedrock=request.bedrock,
            agent_card=request.agent_card,
            **reserved_config_values(lambda field: getattr(request, field)),
            custom_metadata=request.custom_metadata,
            created_by=CreatedByUser(id=user.id, username=user.username, name=user.name),
            change_notes="Initial version",
        )

        config.save()
        logger.info(f"Created version 1 for assistant {assistant.id}")
        return config

    @classmethod
    def create_new_version(
        cls, assistant: Assistant, request: AssistantRequest, user: User, change_notes: Optional[str] = None
    ) -> AssistantConfiguration:
        """
        Create a new version when assistant is updated.

        Args:
            assistant: The assistant master record
            request: The update request
            user: The user making the update
            change_notes: Optional notes about the changes

        Returns:
            The new version configuration
        """
        latest_version = AssistantConfiguration.get_latest_version_number(assistant.id)
        new_version_number = latest_version + 1

        logger.debug(f"Creating version {new_version_number} for assistant {assistant.id}")

        # EPMCDME-14150: honor the partial-update contract. Fields the client omitted are
        # absent from request.model_fields_set, so snapshot them from the merged assistant
        # (which already holds the preserved stored value) instead of the request's None/[]
        # defaults; explicitly-set fields still come from the request.
        fields_set = request.model_fields_set

        def versioned(name: str):
            return getattr(request, name) if name in fields_set else getattr(assistant, name)

        config = AssistantConfiguration(
            assistant_id=assistant.id,
            version_number=new_version_number,
            description=versioned('description') or "",
            system_prompt=versioned('system_prompt') or "",
            llm_model_type=versioned('llm_model_type'),
            enable_image_generation=versioned('enable_image_generation'),
            file_attachment_enabled=versioned('file_attachment_enabled'),
            hide_tool_outputs=versioned('hide_tool_outputs'),
            image_generation_model=versioned('image_generation_model'),
            temperature=versioned('temperature'),
            top_p=versioned('top_p'),
            effort=versioned('effort'),
            tools_tokens_size_limit=versioned('tools_tokens_size_limit'),
            context=versioned('context'),
            toolkits=versioned('toolkits'),
            disabled_context_tools=versioned('disabled_context_tools') or [],
            mcp_servers=versioned('mcp_servers'),
            assistant_ids=versioned('assistant_ids'),
            conversation_starters=versioned('conversation_starters'),
            bedrock=versioned('bedrock'),
            agent_card=versioned('agent_card'),
            **reserved_config_values(versioned),
            custom_metadata=versioned('custom_metadata'),
            created_by=CreatedByUser(id=user.id, username=user.username, name=user.name),
            change_notes=change_notes or "Configuration updated",
        )

        config.save()

        # Update master record version count
        assistant.version_count = new_version_number
        assistant.updated_date = datetime.now(UTC)
        assistant.update()

        logger.debug(f"Created version {new_version_number} for assistant {assistant.id}")
        return config

    @classmethod
    def get_version(cls, assistant_id: str, version_number: int) -> AssistantConfiguration:
        """
        Get a specific version of an assistant.

        Args:
            assistant_id: The assistant ID
            version_number: The version number to retrieve

        Returns:
            The version configuration

        Raises:
            ExtendedHTTPException: If version not found
        """
        config = AssistantConfiguration.get_by_assistant_and_version(assistant_id, version_number)

        if not config:
            raise ExtendedHTTPException(
                code=status.HTTP_404_NOT_FOUND,
                message="Version not found",
                details=f"Version {version_number} not found for assistant {assistant_id}",
                help="Please verify the version number and try again",
            )

        return config

    @classmethod
    def get_current_version(cls, assistant_id: str) -> AssistantConfiguration:
        """
        Get the current (latest) version of an assistant.

        Args:
            assistant_id: The assistant ID

        Returns:
            The current version configuration

        Raises:
            ExtendedHTTPException: If no versions found
        """
        config = AssistantConfiguration.get_current_version(assistant_id)

        if not config:
            raise ExtendedHTTPException(
                code=status.HTTP_404_NOT_FOUND,
                message="No versions found",
                details=f"No version configurations found for assistant {assistant_id}",
                help="This may indicate a data consistency issue. Please contact support.",
            )

        return config

    @classmethod
    def get_version_history(
        cls, assistant: Assistant, page: int = 0, per_page: int = 20
    ) -> AssistantVersionHistoryResponse:
        """
        Get version history for an assistant.

        Args:
            assistant: The assistant master record
            page: Page number for pagination
            per_page: Number of versions per page

        Returns:
            Version history response with pagination
        """
        versions = AssistantConfiguration.get_version_history(assistant.id, page, per_page)

        return AssistantVersionHistoryResponse(
            versions=versions,
            total_versions=assistant.version_count,
            assistant_name=assistant.name,
            assistant_id=assistant.id,
        )

    @classmethod
    def rollback_to_version(
        cls, assistant: Assistant, target_version_number: int, user: User, change_notes: Optional[str] = None
    ) -> tuple[AssistantConfiguration, list[DisabledMcpServer]]:
        """
        Rollback assistant to a previous version by creating a new version
        with the target version's configuration.

        Args:
            assistant: The assistant master record
            target_version_number: The version to rollback to
            user: The user performing the rollback
            change_notes: Optional notes about the rollback

        Returns:
            The new version created from the rollback and the MCP links that were
            disabled because their catalogue entry is unavailable

        Raises:
            ExtendedHTTPException: If validation fails
        """
        # Validate rollback
        if target_version_number == assistant.version_count:
            raise ExtendedHTTPException(
                code=status.HTTP_400_BAD_REQUEST,
                message="Cannot rollback to current version",
                details=f"Version {target_version_number} is already the current version",
                help="Please select a different version to rollback to",
            )

        if target_version_number < 1 or target_version_number > assistant.version_count:
            raise ExtendedHTTPException(
                code=status.HTTP_400_BAD_REQUEST,
                message="Invalid version number",
                details=f"Version {target_version_number} does not exist. Valid range: 1 to {assistant.version_count}",
                help="Please verify the version number",
            )

        # Get target version
        target_config = cls.get_version(assistant.id, target_version_number)

        # Derive the restored row on a stand-in, so a refusal leaves the stored row and its versions untouched
        restored = SimpleNamespace(
            id=assistant.id,
            type=assistant.type,
            skill_ids=assistant.skill_ids,
            tool_permissions=assistant.tool_permissions,
        )
        cls.update_assistant_config_fields(restored, target_config)
        cls.ensure_listing_allows(assistant, restored)
        # Restore is a save of the restored kind: the restorer must be able to use every setting the version names
        restored_kind = kind_of(restored)
        if restored_kind is not None and restored_kind.check_settings is not None:
            restored_kind.check_settings(restored, user, assistant.project)

        # A version saved before restricted mode was enabled may hold servers that are no longer allowed
        MCPAccessControlService.validate_on_restore(target_config.mcp_servers)
        # Restoring a version must not reintroduce personal integrations onto a shared assistant
        AssistantShareService.ensure_no_personal_integration_if_shared(assistant.id, target_config)
        # Links to unavailable catalogue entries come back disabled instead of blocking the rollback.
        # The loaded target version is never written: only copies go into the new version and the assistant.
        restored_mcp_servers, disabled_mcp = MCPAccessControlService.restore_mcp_servers(target_config.mcp_servers)

        # Create new version with target configuration
        new_version_number = assistant.version_count + 1

        logger.info(
            f"Rolling back assistant {assistant.id} to version {target_version_number}. "
            f"Creating new version {new_version_number}"
        )

        rollback_notes = change_notes or f"Rolled back to version {target_version_number}"

        new_config = AssistantConfiguration(
            assistant_id=assistant.id,
            version_number=new_version_number,
            # Copy all configuration from target version
            description=target_config.description,
            system_prompt=target_config.system_prompt,
            llm_model_type=target_config.llm_model_type,
            enable_image_generation=target_config.enable_image_generation,
            file_attachment_enabled=target_config.file_attachment_enabled,
            hide_tool_outputs=target_config.hide_tool_outputs,
            image_generation_model=target_config.image_generation_model,
            temperature=target_config.temperature,
            top_p=target_config.top_p,
            effort=target_config.effort,
            tools_tokens_size_limit=target_config.tools_tokens_size_limit,
            context=target_config.context,
            toolkits=target_config.toolkits,
            disabled_context_tools=target_config.disabled_context_tools or [],
            mcp_servers=restored_mcp_servers,
            assistant_ids=target_config.assistant_ids,
            conversation_starters=target_config.conversation_starters,
            bedrock=target_config.bedrock,
            agent_card=target_config.agent_card,
            **reserved_config_values(lambda field: getattr(target_config, field)),
            custom_metadata=target_config.custom_metadata,
            # New metadata
            created_by=CreatedByUser(id=user.id, username=user.username, name=user.name),
            change_notes=rollback_notes,
        )

        new_config.save()

        # Update master record with rollback configuration
        assistant.version_count = new_version_number
        assistant.updated_date = datetime.now(UTC)
        cls.update_assistant_config_fields(
            assistant, target_config.model_copy(update={"mcp_servers": restored_mcp_servers})
        )

        # Refresh first so this merge cannot overwrite a concurrent approve/withdraw
        # with the marketplace columns this object was loaded with.
        assistant.refresh_marketplace_columns_from_db()
        assistant.update()

        # A rollback swaps the live content for an older snapshot, so with the
        # approval gate on an APPROVED assistant goes back for review through the
        # queue service, exactly as an edit does, and a PENDING_REVIEW one is
        # re-submitted so a reviewer cannot approve content swapped under them.
        # With the gate off, an approved assistant's visibility is left alone.
        if (is_approval_gate_armed() and assistant.marketplace_status == "APPROVED") or (
            assistant.marketplace_status == "PENDING_REVIEW"
        ):
            cls._re_submit_after_rollback(assistant, user)

        logger.info(f"Rollback complete. Created version {new_version_number} for assistant {assistant.id}")

        return new_config, disabled_mcp

    @staticmethod
    def ensure_listing_allows(stored: Assistant, derived: Any) -> None:
        """Refuse an edit that leaves a public or reviewed assistant as a kind that cannot be published.

        ``stored`` is the row as saved, ``derived`` the row as the edit will leave it.
        """
        if stored.is_global or stored.marketplace_status in _LISTED_STATUSES:
            ensure_publishable(derived)

    @staticmethod
    def _re_submit_after_rollback(assistant: Assistant, user: User) -> None:
        """RE_SUBMIT an APPROVED or PENDING_REVIEW assistant after a rollback (content already committed)."""
        from codemie.service.marketplace_management.queue_service import (
            MarketplaceConflictError,
            MarketplaceQueueService,
        )

        try:
            MarketplaceQueueService().re_submit(
                assistant_id=str(assistant.id),
                actor=str(getattr(user, "email", None) or getattr(user, "id", "")),
                expected_version=assistant.marketplace_version,
                decided_by_id=str(user.id) if getattr(user, "id", None) else None,
                decided_by_email=getattr(user, "email", None),
            )
        except MarketplaceConflictError as conflict:
            logger.error(f"RE_SUBMIT conflict after rollback of assistant {assistant.id}: {conflict}")
            raise ExtendedHTTPException(
                code=status.HTTP_409_CONFLICT,
                message="Assistant rolled back but marketplace re-review conflicted",
                details=str(conflict),
                help="Another process moved this assistant's marketplace status. Reload the assistant and retry.",
            ) from conflict

    @classmethod
    def update_assistant_config_fields(cls, assistant: Any, config: AssistantConfiguration) -> None:
        """
        Update the assistant's configuration fields from a version configuration.

        This method is used to persist configuration changes to the assistant master record,
        typically during rollback or update operations.

        Args:
            assistant: The assistant master record to update (modified in place)
            config: The version configuration to apply
        """
        # Any: the body only reads/writes scalar config fields, RESERVED_CONFIG_FIELDS (setattr), custom_metadata, id,
        # and what kind_of/derive_assistant_type read (type and the reserved kind config fields)
        assistant.description = config.description
        assistant.system_prompt = config.system_prompt
        assistant.llm_model_type = config.llm_model_type
        assistant.enable_image_generation = config.enable_image_generation
        assistant.file_attachment_enabled = config.file_attachment_enabled
        assistant.hide_tool_outputs = config.hide_tool_outputs
        assistant.image_generation_model = config.image_generation_model
        assistant.temperature = config.temperature
        assistant.top_p = config.top_p
        assistant.effort = config.effort
        assistant.tools_tokens_size_limit = config.tools_tokens_size_limit
        assistant.context = config.context
        assistant.toolkits = config.toolkits
        assistant.disabled_context_tools = config.disabled_context_tools or []
        assistant.mcp_servers = config.mcp_servers
        assistant.assistant_ids = config.assistant_ids
        assistant.conversation_starters = config.conversation_starters
        assistant.bedrock = config.bedrock
        assistant.bedrock_agentcore_runtime = config.bedrock_agentcore_runtime
        assistant.agent_card = config.agent_card
        for field in RESERVED_CONFIG_FIELDS:
            setattr(assistant, field, getattr(config, field, None))
        kind = kind_of(assistant)
        if kind is not None and kind.config_field is not None and getattr(config, kind.config_field, None) is None:
            # The version carries no config for the row's kind, so the row must not stay that kind
            assistant.type = AssistantType.CODEMIE
        derive_assistant_type(assistant, None)
        assistant.custom_metadata = config.custom_metadata

        logger.debug(f"Updated assistant {assistant.id} configuration fields from version {config.version_number}")

    @classmethod
    def apply_version_to_assistant(cls, assistant: Assistant, version_number: int) -> Assistant:
        """
        Apply a specific version configuration to an assistant instance for execution.

        This method creates a new assistant instance with the specified version's configuration,
        allowing the assistant to be used with version-specific settings while maintaining
        the original assistant identity for permissions and tracking.

        This is used for chatting with specific versions without modifying the database.

        Args:
            assistant: The assistant master record
            version_number: The version number to apply

        Returns:
            A new assistant instance with version configuration applied

        Raises:
            ExtendedHTTPException: If version not found
        """
        logger.debug(f"Applying version {version_number} to assistant {assistant.id}")

        # Get the version configuration
        version_config = cls.get_version(assistant.id, version_number)
        # An older version may still hold personal integrations a shared assistant must not run with
        AssistantShareService.ensure_no_personal_integration_if_shared(assistant.id, version_config)

        # Create a new assistant instance with the base data
        asst = Assistant(**assistant.model_dump())

        # Apply version-specific configuration
        cls.update_assistant_config_fields(asst, version_config)
        asst.version = version_config.version_number

        logger.debug(f"Successfully applied version {version_number} configuration to assistant {asst.id}")

        return asst
