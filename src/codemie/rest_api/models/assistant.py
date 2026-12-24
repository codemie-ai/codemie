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

import uuid
from collections.abc import Sequence
from datetime import datetime, UTC
from enum import Enum, StrEnum
from typing import Annotated, Any, Literal, Optional, Self, Dict, List

import yaml
from codemie_tools.base.models import ToolKit, Tool
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    model_validator,
    field_serializer,
    computed_field,
    field_validator,
)
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import ColumnElement, Select
from sqlmodel import Field as SQLField, Session, select, Column, and_, Index, text

from codemie.core.ability import Owned, Ability, Action, preloaded_grant_covers
from codemie.core.constants import DEMO_PROJECT
from codemie.core.models import (
    AssistantChatRequest,
    ChatMessage,
    CreatedByUser,
    FileNamesCountValidatorMixin,
    ToolCallAction,
    ToolCallPolicy,
    ToolConfig,
)
from codemie.rest_api.a2a.types import AgentCard
from codemie.core.codeminion_config import CodeMinionConfig, CodeMinionRepository  # noqa: F401
from codemie.rest_api.models.base import (
    CommonBaseModel,
    BaseModelWithSQLSupport,
    PydanticType,
    PydanticListType,
)
from codemie.rest_api.models.guardrail import GuardrailAssignmentItem, GuardrailEntity
from codemie.rest_api.models.hedging import HedgingConfig
from codemie.rest_api.models.index import IndexInfo, IndexTypeByContextTypeMapping
from codemie.rest_api.models.mcp_rows import (
    McpRowsMixin,
    apply_delete_rule,
    attach_mcp_rows,
    load_mcp_rows,
    without_mcp_rows,
)
from codemie.rest_api.models.mcp_server_rows import AssistantMcpServer
from codemie.rest_api.models.settings import SettingsBase
from codemie.rest_api.models.standard import PostResponse
from codemie.core.models import BaseResponse
from codemie.rest_api.security.user import User
from codemie.service.mcp.models import MCPServerConfig, _ALLOWED_MCP_COMMANDS, _ALLOWED_MCP_PATHS
from codemie.configs.llm_effort import EffortLevel
from codemie.configs.logger import logger
from codemie.service.guardrail.guardrail_service import GuardrailService
from codemie.service.headroom.models import HeadroomConfig

from codemie.service.subagents.builtin_subagents import BuiltinSubagent

from codemie.rest_api.models.assistant_generator import RefineGeneratorResponse
from codemie.service.default_tool_names import DEFAULT_CONTEXT_TOOL_NAMES

PROMPT_DATE_FORMAT = '%a, %d %b %Y %H:%M:%S'
LANGCHAIN_VARS_REGEXP = r'{.*?}'


class AgentMode(str, Enum):
    GENERAL = "general"
    PLAN_EXECUTE = "plan_execute"


class AssistantSortBy(str, Enum):
    USAGE = "usage"
    LIKES = "likes"
    DISLIKES = "dislikes"
    NAME = "name"


class AssistantType(str, Enum):
    CODEMIE = "codemie"
    A2A = "A2A"
    BEDROCK_AGENT = "bedrock_agent"
    BEDROCK_AGENTCORE_RUNTIME = "bedrock_agentcore_runtime"
    CODEMINION = "codeminion"


# The types the assistant side runs itself; any other type belongs to a kind registered in
# ``service.external_agent.kinds``.
ASSISTANT_OWNED_TYPES: frozenset[AssistantType] = frozenset(AssistantType) - {AssistantType.CODEMINION}

# Assistant fields that hold a registered kind's config; each is owned by the kind whose ``config_field`` names it.
RESERVED_CONFIG_FIELDS: tuple[str, ...] = ("codeminion",)


class AssistantOrigin(str, Enum):
    UNKNOWN = "unknown"
    BEDROCK_AGENT_CORE = "bedrock_agentcore"


class ContextType(str, Enum):
    KNOWLEDGE_BASE = "knowledge_base"
    CODE = "code"
    PROVIDER = "provider"

    @property
    def is_retrieval_dependent(self) -> bool:
        return self in {ContextType.KNOWLEDGE_BASE, ContextType.CODE}


class SettingsConfigLevel(StrEnum):
    """Level at which settings should be configured for a tool."""

    TOOL = "tool"
    TOOLKIT = "toolkit"


class Context(BaseModel):
    """Source for the assistant sources"""

    context_type: ContextType
    name: str

    def __eq__(self, other):
        if isinstance(other, Context):
            return self.context_type == other.context_type and self.name == other.name
        return False

    @classmethod
    def index_info_type(cls, index: IndexInfo):
        """Detect IndexInfo type to be used as assistant context"""
        return cls.index_info_type_from_index_type(index.index_type)

    @classmethod
    def index_info_type_from_index_type(cls, index_type: str) -> ContextType:
        """Convert index_type string to ContextType enum.

        Args:
            index_type: The index type string from IndexInfo

        Returns:
            The corresponding ContextType enum value
        """
        for mapping in IndexTypeByContextTypeMapping:
            if any(index_type.startswith(prefix) for prefix in mapping.value):
                return ContextType[mapping.name]

        return ContextType.KNOWLEDGE_BASE


class ToolDetails(Tool):
    name: str
    label: Optional[str] = None
    settings_config: bool = False
    settings: Optional[SettingsBase] = None
    user_description: Optional[str] = None
    # Author's choice for slots they did not pin: when enabled, resolution falls through to the
    # consuming user's own integration of that type; when disabled, nothing is resolved and the tool
    # reports a missing integration. Defaults to enabled so assistants created before this field
    # keep resolving exactly as they do today.
    auto_credentials_lookup: bool = True


class ToolKitDetails(ToolKit):
    toolkit: str
    tools: list[ToolDetails]
    label: str = ""
    settings_config: bool = False
    settings: Optional[SettingsBase] = None
    is_external: Optional[bool] = False
    # Toolkit-level counterpart of ToolDetails.auto_credentials_lookup, used for toolkits that carry
    # a single integration for all their tools.
    auto_credentials_lookup: bool = True

    def get_tool_configs(self) -> list[ToolConfig]:
        return [ToolConfig(name=tool.name, integration_id=tool.settings.id) for tool in self.tools if tool.settings]


class MCPServerDetails(BaseModel):
    """
    Configuration details for an MCP server to be used by an assistant.

    This class represents the configuration for an MCP (Model Context Protocol) server
    that can be used by an Assistant to provide tools and capabilities.
    """

    @model_validator(mode="before")
    @classmethod
    def _normalize_empty_config(cls, values: Any) -> Any:
        if isinstance(values, dict) and isinstance(values.get("config"), dict) and not values["config"]:
            values = {**values, "config": None}
        return values

    name: str = Field(description="Name of the MCP server configuration")
    description: Optional[str] = Field(None, description="Optional description of the MCP server")
    enabled: bool = Field(True, description="Whether this MCP server is enabled")
    mcp_config_id: Optional[str] = Field(
        None, description="Reference to MCP configuration in catalog (if selected from marketplace)"
    )
    config: Optional[MCPServerConfig] = Field(
        None, description="The MCP server configuration with command, args and environment variables"
    )
    use_custom_config: bool = Field(False, description="If True, use custom config; if False, use catalog reference")
    allow_user_context: bool | None = Field(
        None,
        description="Per-assistant override of the server's allow_user_context default. "
        "None defers to the server/catalog default. On a catalog-referenced server the catalog value is a "
        "ceiling, so the assistant can only switch it off; on a custom/manual server the value wins "
        "when set (EPMCDME-14984). "
        "Top-level sibling of config — resolve_catalog_config() replaces config wholesale.",
    )
    mcp_connect_url: Optional[str] = Field(None, description="URL of the MCP-Connect server")
    tools_tokens_size_limit: Optional[int] = Field(None, description="Maximum size of the tokens for the tools")
    command: Optional[str] = Field(
        None, description="The command used to invoke the MCP server (e.g., 'npx', 'uvx') using a stdio transport"
    )
    arguments: Optional[str] = Field(None, description="list of arguments to pass to the MCP server command")

    @field_validator("command")
    @classmethod
    def validate_command(cls, v: Optional[str]) -> Optional[str]:
        import os

        if v is None:
            return v
        normalized = v.strip()
        if normalized in _ALLOWED_MCP_PATHS:
            return v
        binary = os.path.basename(normalized)
        if binary not in _ALLOWED_MCP_COMMANDS:
            raise ValueError(
                f"MCP server command '{binary}' is not allowed. Permitted: {sorted(_ALLOWED_MCP_COMMANDS)}"
            )
        if normalized != binary:
            raise ValueError(
                f"MCP server command '{normalized}' must be a plain binary name, not a path. "
                f"Permitted: {sorted(_ALLOWED_MCP_COMMANDS)}"
            )
        return v

    settings: Optional[SettingsBase] = None  # Must be renamed to environment_vars
    integration_alias: Optional[str] = None
    mcp_connect_auth_token: Optional[SettingsBase] = None
    resolve_dynamic_values_in_arguments: bool = False
    tools: Optional[List[str]] = Field(
        None,
        description="Optional list of tool names to use from this MCP server. "
        "If specified, only these tools will be available. "
        "If None or empty, all tools from the server will be used.",
    )

    class Config:
        """Pydantic model configuration."""

        json_schema_extra = {
            "examples": [
                {
                    "name": "Filesystem MCP Server",
                    "description": "MCP server for filesystem operations",
                    "enabled": True,
                    "config": {
                        "command": "npx",
                        "args": ["-y", "@modelcontextprotocol/server-filesystem", "/home/user/workspace"],
                        "env": {},
                    },
                },
                {
                    "name": "CLI MCP Server",
                    "description": "MCP server for CLI operations",
                    "enabled": True,
                    "config": {
                        "command": "uvx",
                        "args": ["cli-mcp-server"],
                        "env": {
                            "ALLOWED_DIR": "/home/user/workspace",
                            "ALLOWED_COMMANDS": "all",
                            "ALLOWED_FLAGS": "all",
                            "MAX_COMMAND_LENGTH": "2048",
                            "COMMAND_TIMEOUT": "300",
                            "TIMEOUT": "300",
                        },
                    },
                },
            ]
        }


class McpServersFieldMixin(BaseModel):
    """Plain `mcp_servers` field for the non-persisted assistants (virtual, IDE, prebuilt).

    The table class `Assistant` keeps its servers as rows (see `McpRowsMixin`) instead.
    """

    mcp_servers: list[MCPServerDetails] = Field(default_factory=list)


# PromptVariable model for defining variables in system prompts
class PromptVariable(BaseModel):
    key: str = Field(..., description="The key that will be replaced in the system prompt", max_length=100)
    description: Optional[str] = Field(None, description="Description of what this variable represents", max_length=200)
    default_value: str = Field("", description="Default value for the variable", max_length=500)
    is_sensitive: bool = Field(
        False,
        description=(
            "Whether this variable contains sensitive data (credentials, tokens, etc.) that should be encrypted"
        ),
    )


class BedrockAgentData(BaseModel):
    bedrock_agent_id: str  # Store the Bedrock agent ID
    bedrock_agent_alias_id: str  # Store the Bedrock agent alias
    bedrock_agent_name: str  # Store the Bedrock agent name
    bedrock_agent_description: Optional[str] = None  # Store the Bedrock agent description
    bedrock_agent_version: str  # Version of the Bedrock agent used for this assistant
    bedrock_aws_settings_id: str  # ID of the AWS settings used for Bedrock agent


class BedrockAgentcoreRuntimeData(BaseModel):
    runtime_id: str
    runtime_arn: str
    runtime_endpoint_id: str
    runtime_endpoint_arn: str
    runtime_endpoint_name: str
    runtime_endpoint_live_version: str
    runtime_endpoint_description: Optional[str] = None
    aws_settings_id: str  # ID of the AWS settings
    configuration_json: Optional[str] = None  # JSON string for invoking the runtime


class ToolPermissionsConfig(BaseModel):
    tool_call_policy: ToolCallPolicy = ToolCallPolicy.AUTO_APPROVE
    allow_override: bool = True


def _apply_explicit_type(assistant: Any, explicit_type: AssistantType) -> None:
    """Set the explicit type and clear every reserved config field its kind does not own."""
    from codemie.service.external_agent import kinds

    assistant.type = explicit_type
    own = kinds.kind_of(assistant)
    own_field = own.config_field if own is not None else None
    for field in RESERVED_CONFIG_FIELDS:
        if field != own_field:
            setattr(assistant, field, None)


def _inferred_assistant_type(assistant: Any) -> AssistantType | None:
    """The type the assistant's reserved config fields point to, or None when none does."""
    from codemie.service.external_agent import kinds

    if owners := kinds.config_owners(assistant):
        return AssistantType(owners[0].name)
    if assistant.agent_card is not None:
        return AssistantType.A2A
    if assistant.bedrock and assistant.bedrock.bedrock_agent_id:
        return AssistantType.BEDROCK_AGENT
    if assistant.bedrock_agentcore_runtime and assistant.bedrock_agentcore_runtime.runtime_endpoint_id:
        return AssistantType.BEDROCK_AGENTCORE_RUNTIME
    return None


def derive_assistant_type(assistant: Any, explicit_type: AssistantType | None) -> None:
    """Set ``type`` from what the assistant carries; works on a request and on a merged row alike.

    An explicit type wins and clears every reserved config field its kind does not own; otherwise a reserved
    config field holding a value gives its owning kind's type, ``agent_card`` an A2A assistant and the Bedrock ids
    a Bedrock one, else the type is kept. The resulting kind's ``normalize`` hook then applies its field defaults.
    """
    from codemie.service.external_agent import kinds

    if explicit_type is not None:
        _apply_explicit_type(assistant, explicit_type)
    elif (inferred := _inferred_assistant_type(assistant)) is not None:
        assistant.type = inferred

    kind = kinds.kind_of(assistant)
    if kind is not None and kind.normalize is not None:
        kind.normalize(assistant)


def codemie_requirement_error(assistant: Any) -> str | None:
    """The message refusing a Codemie assistant without a system prompt or a model, else None."""
    if assistant.system_prompt is None:
        return "system_prompt is required when type is Codemie"
    if assistant.llm_model_type is None:
        return "llm_model_type is required when type is Codemie"
    return None


class AssistantRequest(BaseModel):
    """
    Model for creating or updating an assistant.
    When updating an assistant, only fields that are explicitly set in the request will be updated.
    Fields that use default values (not explicitly set) will not override existing values.
    """

    name: str
    description: Optional[str] = None
    system_prompt: Optional[str] = None

    project: str = DEMO_PROJECT
    context: list[Context] = Field(default_factory=list)
    icon_url: Optional[str] = None
    llm_model_type: Optional[str] = None
    enable_image_generation: Optional[bool] = False
    image_generation_model: Optional[str] = None
    toolkits: list[ToolKitDetails] = Field(default_factory=list)
    disabled_context_tools: list[str] = Field(default_factory=list)
    conversation_starters: list[str] = Field(default_factory=list)
    shared: bool = True
    is_react: bool = True
    agent_mode: Optional[AgentMode] = AgentMode.GENERAL
    plan_prompt: Optional[str] = None
    slug: Optional[str] = None
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    effort: EffortLevel | None = None
    tools_tokens_size_limit: Optional[int] = Field(
        default=None, gt=0, description="Max token size limit for tool outputs for this assistant"
    )
    smart_tool_selection_enabled: Optional[bool] = False
    file_attachment_enabled: Optional[bool] = None
    hedging_config: Optional[HedgingConfig] = None
    headroom_config: HeadroomConfig | None = None
    interactive_enabled: bool = False
    hide_tool_outputs: bool = False
    mcp_servers: list[MCPServerDetails] = Field(default_factory=list)
    assistant_ids: list[str] = Field(default_factory=list)
    enabled_builtin_subagents: list[BuiltinSubagent] = Field(
        default_factory=list,
        description=(
            "Optional list of builtin subagents to enable for this assistant. "
            "These are executed as LangGraph supervisor subagents at runtime."
        ),
    )
    skill_ids: list[str] = Field(default_factory=list)
    bedrock: Optional[BedrockAgentData] = None
    bedrock_agentcore_runtime: Optional[BedrockAgentcoreRuntimeData] = None
    type: AssistantType = Field(default=AssistantType.CODEMIE)
    agent_card: Optional[AgentCard] = Field(default=None)
    codeminion: CodeMinionConfig | None = None
    categories: list[str] = Field(default_factory=list, max_length=3)
    prompt_variables: Optional[list[PromptVariable]] = Field(
        default_factory=list, description="Optional list of variables that can be used in the system prompt"
    )
    custom_metadata: Optional[dict[str, Any]] = None
    tool_permissions: Optional[ToolPermissionsConfig] = None

    # Set when this create request is a clone of an existing assistant; not stored on the
    # Assistant model itself, only used to trigger clone_count tracking on the source assistant.
    source_assistant_id: Optional[str] = None

    # Add guardrail assignments (NOT stored on Assistant model)
    guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None

    # Integration validation flag
    skip_integration_validation: Optional[bool] = Field(
        default=False,
        description="Skip validation of toolkit credentials. Set to True to bypass credential checks.",
    )

    @model_validator(mode='before')
    @classmethod
    def normalize_input_data(cls, data: Any) -> Any:
        """
        Convert category objects to category IDs if they are provided as objects.
        This provides backward compatibility for clients sending full category objects.
        Also sanitizes string fields by removing NULL bytes (0x00) which are not allowed in PostgreSQL.
        """
        if not isinstance(data, dict):
            return data

        cls._sanitize_null_bytes(
            data,
            fields=("name", "description", "system_prompt", "plan_prompt", "slug", "image_generation_model"),
        )
        cls._normalize_category_ids(data)
        cls._dedupe_builtin_subagents(data)
        return data

    @staticmethod
    def _sanitize_null_bytes(data: dict[str, Any], fields: tuple[str, ...]) -> None:
        """Remove NULL bytes from known string fields to prevent PostgreSQL errors."""
        for field in fields:
            value = data.get(field)
            if isinstance(value, str):
                data[field] = value.replace("\x00", "")

    @staticmethod
    def _normalize_category_ids(data: dict[str, Any]) -> None:
        """Convert category objects to category IDs (backward compatibility)."""
        categories = data.get("categories")
        if not categories or not isinstance(categories, list):
            return

        first = categories[0]
        if not isinstance(first, dict) or "id" not in first:
            return

        data["categories"] = [cat["id"] for cat in categories if isinstance(cat, dict) and "id" in cat]

    @staticmethod
    def _dedupe_builtin_subagents(data: dict[str, Any]) -> None:
        """De-duplicate builtin subagents (preserve order)."""
        items = data.get("enabled_builtin_subagents")
        if not isinstance(items, list):
            return
        from codemie.core.utils import dedupe_preserve_order

        data["enabled_builtin_subagents"] = dedupe_preserve_order(
            items,
            key=lambda item: getattr(item, "value", None) or str(item),
        )

    @model_validator(mode='after')
    def validate_and_set_assistant_type(self) -> Self:
        fields_set = set(self.model_fields_set)
        type_is_explicit = "type" in fields_set
        explicit_type = self.type if type_is_explicit else None
        # An agent card or Bedrock ids on the request set the type even over an explicit one, as before.
        derive_assistant_type(self, None if self._has_runtime_config() else explicit_type)
        self._discard_derived_fields_set(fields_set)
        self._check_derived_type(fields_set, type_is_explicit)
        return self

    def _has_runtime_config(self) -> bool:
        return (
            self.agent_card is not None
            or bool(self.bedrock and self.bedrock.bedrock_agent_id)
            or bool(self.bedrock_agentcore_runtime and self.bedrock_agentcore_runtime.runtime_endpoint_id)
        )

    def _discard_derived_fields_set(self, fields_set: set[str]) -> None:
        for derived in ("tool_permissions", "system_prompt"):
            if derived not in fields_set:
                # A derived default is not a client value: an update must keep the stored policy and prompt.
                self.__pydantic_fields_set__.discard(derived)

    def _check_derived_type(self, fields_set: set[str], type_is_explicit: bool) -> None:
        from codemie.service.external_agent.kinds import kind_of

        kind = kind_of(self)
        if self.type == AssistantType.A2A and self.agent_card is not None:
            self.system_prompt = ""
            self.description = self.agent_card.description
        elif kind is not None and kind.request_check is not None:
            # A registered kind's request rules; its ValueError becomes the request's 422.
            kind.request_check(self, fields_set)
        elif self.type == AssistantType.CODEMIE and type_is_explicit:
            # Without an explicit type the validator cannot tell create from update: the create
            # route and the merged row on update enforce the Codemie requirements instead.
            error = codemie_requirement_error(self)
            if error:
                raise ValueError(error)


class MCPServerCheckRequest(BaseModel):
    mcp_server: MCPServerDetails
    assistant_id: str | None = None
    skill_id: str | None = None


class InlineCredential(BaseModel):
    """Model representing an inline credential found in an assistant"""

    toolkit: Optional[str] = None
    tool: Optional[str] = None
    label: Optional[str] = None
    mcp_server: Optional[str] = None
    integration_alias: str | None = Field(default=None, description="Integration alias reference")
    credential_type: str
    env_vars: list[str] | None = Field(default=None, description="List of environment variable names")
    sub_assistant_name: str | None = Field(
        default=None, description="Name of the sub-assistant this credential belongs to (if applicable)"
    )
    sub_assistant_id: str | None = Field(
        default=None, description="ID of the sub-assistant this credential belongs to (if applicable)"
    )


class SubAssistantPublishSettings(BaseModel):
    """Settings for a sub-assistant when publishing to marketplace"""

    assistant_id: str
    is_global: bool = Field(
        default=True,
        description="Whether this sub-assistant should be visible in the marketplace. "
        "If False, the sub-assistant will be kept private but still usable by the orchestrator.",
    )
    toolkits: Optional[List[ToolKitDetails]] = None
    mcp_servers: Optional[List[MCPServerDetails]] = None
    categories: Optional[List[str]] = Field(default_factory=list, max_length=3)


class QualityValidationResult(BaseModel):
    """Model representing the quality validation result from LLM"""

    decision: str = Field(..., description="Validation decision: 'accept' or 'reject'")
    recommendations: Optional[RefineGeneratorResponse] = Field(
        default=None,
        description="Field-level recommendations for improvement (on 'accept', only OPTIONAL ones, to be acknowledged)",
    )


class PublishValidationResponse(BaseModel):
    """Response model for assistant publish validation"""

    requires_confirmation: bool
    message: str
    inline_credentials: list[InlineCredential]
    assistant_id: str
    sub_assistants: Optional[List[Dict[str, Any]]] = Field(
        default_factory=list, description="List of sub-assistants that will also be published"
    )
    prompt_variables: Optional[List[PromptVariable]] = Field(
        default_factory=list, description="List of prompt variables defined in the assistant"
    )


class MissingIntegration(BaseModel):
    """Model representing a single missing tool credential"""

    toolkit: str = Field(..., description="Toolkit name (e.g., 'Data Management')")
    tool: str = Field(..., description="Tool name (e.g., 'sql')")
    label: str = Field(..., description="Display label for the tool (e.g., 'SQL')")
    credential_type: Optional[str] = Field(None, description="Credential type required (e.g., 'AWS', 'Jira')")
    settings_config_level: SettingsConfigLevel = Field(
        default=SettingsConfigLevel.TOOLKIT,
        description="Level at which settings should be configured ('tool' or 'toolkit')",
    )


class MissingIntegrationsByCredentialType(BaseModel):
    """Model representing missing tools grouped by credential type"""

    credential_type: str = Field(..., description="Credential type (e.g., 'AWS', 'Jira', 'Confluence')")
    missing_tools: List[MissingIntegration] = Field(
        ..., description="List of missing tools requiring this credential type"
    )
    # Optional sub-assistant context
    assistant_id: Optional[str] = Field(None, description="Sub-assistant ID (if from sub-assistant)")
    assistant_name: Optional[str] = Field(None, description="Sub-assistant name (if from sub-assistant)")
    icon_url: Optional[str] = Field(None, description="Sub-assistant icon URL (if from sub-assistant)")


class IntegrationValidationResult(BaseModel):
    """Complete validation result for assistant integrations"""

    has_missing_integrations: bool = Field(..., description="Whether any integrations are missing")
    missing_by_credential_type: List[MissingIntegrationsByCredentialType] = Field(
        default_factory=list, description="Missing tools in main assistant grouped by credential type"
    )
    sub_assistants_missing: List[MissingIntegrationsByCredentialType] = Field(
        default_factory=list, description="Missing tools in sub-assistants grouped by credential type"
    )
    message: Optional[str] = Field(None, description="User-friendly message about missing integrations")


class AssistantCreateResponse(BaseResponse):
    """Response model for assistant creation with validation"""

    assistant_id: Optional[str] = Field(
        None, alias="assistantId", description="Created assistant ID (None if validation failed)"
    )
    validation: Optional[IntegrationValidationResult] = Field(
        None, description="Validation result (populated if validation found missing integrations)"
    )


class AssistantUpdateResponse(BaseResponse):
    """Response model for assistant update with validation"""

    validation: Optional[IntegrationValidationResult] = Field(
        None, description="Validation result (populated if validation found missing integrations)"
    )


class PublishValidationErrorResponse(BaseModel):
    requires_confirmation: bool = True
    assistant_id: str
    quality_validation: Optional[QualityValidationResult] = Field(
        default=None, description="Quality validation result from LLM analysis (if applicable)"
    )


class AssistantListResponse(BaseModel):
    id: str
    name: str
    slug: Optional[str]
    # Needed by the UI to build human-readable /assistants/{project}/{slug} URLs.
    project: Optional[str] = None
    type: AssistantType
    description: str
    icon_url: Optional[str] = None
    created_by: Optional[CreatedByUser] = None
    user_abilities: Optional[list] = None
    unique_users_count: Optional[int] = None
    unique_likes_count: Optional[int] = None
    unique_dislikes_count: Optional[int] = None
    clone_count: Optional[int] = None
    categories: Optional[list[str]] = None
    is_global: Optional[bool] = False
    shared: Optional[bool] = False
    origin: Optional[AssistantOrigin] = AssistantOrigin.UNKNOWN
    marketplace_status: Optional[str] = None
    marketplace_decision_reason: Optional[str] = None
    is_verified: bool = False

    @model_validator(mode="after")
    def _normalize_is_verified(self) -> Self:
        """Force is_verified=False whenever marketplace_status is not APPROVED.

        DB rows can carry is_verified=True with a non-APPROVED status (e.g. data
        migrated before a consistency constraint existed).  Normalizing here keeps
        API responses semantically valid regardless of DB state.
        """
        if self.marketplace_status != "APPROVED":
            self.is_verified = False
        return self


class NestedAssistantResponse(BaseModel):
    """Response model for nested assistants (subassistants) with full configuration details.

    This model includes toolkits and MCP servers so that users can configure their
    integration mappings for subassistants without making additional API calls.
    """

    id: str
    name: str
    slug: Optional[str]
    type: AssistantType
    description: str
    icon_url: Optional[str] = None
    created_by: Optional[CreatedByUser] = None
    user_abilities: Optional[list] = None
    is_global: Optional[bool] = False
    shared: Optional[bool] = False
    categories: Optional[list[str]] = None
    project: str
    llm_model_type: Optional[str] = None
    toolkits: list[ToolKitDetails] = Field(default_factory=list)
    mcp_servers: list[MCPServerDetails] = Field(default_factory=list)
    conversation_starters: list[str] = Field(default_factory=list)
    assistant_ids: list[str] = Field(default_factory=list)
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    effort: EffortLevel | None = None


def get_current_time():
    return datetime.now().strftime(PROMPT_DATE_FORMAT)


class SystemPromptHistory(BaseModel):
    system_prompt: str
    date: datetime
    created_by: Optional[CreatedByUser] = None


class AssistantBase(CommonBaseModel, Owned):
    name: str
    description: str
    system_prompt: str
    system_prompt_history: list[SystemPromptHistory] = SQLField(
        default_factory=list, sa_column=Column(PydanticListType(SystemPromptHistory))
    )
    created_by: Optional[CreatedByUser] = SQLField(default=None, sa_column=Column(PydanticType(CreatedByUser)))
    project: str = SQLField(default=DEMO_PROJECT, index=True)
    icon_url: Optional[str] = SQLField(default=None, index=True)
    llm_model_type: Optional[str] = SQLField(default=None, max_length=255)
    enable_image_generation: Optional[bool] = False
    image_generation_model: Optional[str] = None
    toolkits: list[ToolKitDetails] = SQLField(default_factory=list, sa_column=Column(PydanticListType(ToolKitDetails)))
    disabled_context_tools: list[str] = SQLField(
        default_factory=list,
        sa_column=Column(JSONB, nullable=False, server_default="[]"),
    )
    conversation_starters: list[str] = SQLField(default_factory=list, sa_column=Column(JSONB))
    shared: bool = SQLField(default=True, index=True)
    # IMPORTANT: is_react is deprecated and will be removed in future versions. DO NOT USE IT.
    is_react: bool = True
    is_global: Optional[bool] = SQLField(default=False, index=True)
    # DRAFT, not APPROVED (EXECUTION-PLAN 12.3, F-53). `5df1d2e53fbf:29` shipped
    # a server default of 'APPROVED' -- the review state machine's TERMINAL state --
    # so every assistant ever created claimed a moderation decision nobody made.
    # 7.2 (`p7r2i3v4b5f6`) had to backfill 63 rows out of exactly that; leaving the
    # default in place meant the backfill had to be re-run after every deploy.
    #
    # DRAFT rather than NULL because the state machine says so, not by taste:
    # `_SUBMITTABLE_STATUSES` is ('DRAFT', 'REJECTED', 'WITHDRAWN') and
    # `queue_service` guards SUBMIT with `AND marketplace_status = ANY(:allowed)`.
    # NULL equals nothing in SQL, so a NULL row could never be submitted -- its
    # first publish would 409 against its own transition table. NULL stays
    # *permitted* by `ck_assistants_marketplace_status` for the pre-5df1d2e53fbf
    # history that carries it; it is not what a new row should be born as.
    #
    # Both defaults move together: the ORM's `default` covers writers that go
    # through SQLModel, `server_default` covers migrations, bulk imports and psql.
    marketplace_status: Optional[str] = SQLField(
        default='DRAFT', index=True, sa_column_kwargs={'server_default': 'DRAFT'}
    )
    # When this assistant entered the marketplace review queue (EXECUTION-PLAN
    # 5.6, migration s1u2b3m4t5d6). Distinct from `update_date`, which the router
    # used as a proxy and which any edit while pending silently rewrites. NULL
    # for every row published before the approval gate existed, so the queue
    # orders NULLS LAST rather than back-dating that history.
    #
    # `sa_column` is explicit because SQLModel maps a bare `datetime` to a naive
    # column, which disagrees with the migration's `timestamptz` and puts the
    # value the UI renders hours out on any host that is not on UTC.
    marketplace_submitted_at: Optional[datetime] = SQLField(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # --- review decision state (migration o1r2e3v4i5e6, EXECUTION-PLAN 6.1) ---
    #
    # `marketplace_version` is the compare-and-set token. Every review decision
    # is a single `UPDATE ... WHERE marketplace_version = :observed`, so two
    # admins who both read version N produce exactly one winner and one 409
    # instead of a lost update (F-03). It is never assigned in Python: the CAS
    # statement increments it, which is the point.
    marketplace_version: int = SQLField(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    # Only an APPROVED, globally visible assistant is verified. Reject and
    # withdraw clear it together with `is_global` (F-04).
    is_verified: bool = SQLField(default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false")))
    marketplace_decided_at: Optional[datetime] = SQLField(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    marketplace_decided_by: Optional[str] = SQLField(
        default=None,
        sa_column=Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    marketplace_decision_reason: Optional[str] = SQLField(default=None, sa_column=Column(Text, nullable=True))
    created_date: datetime = SQLField(default_factory=lambda: datetime.now(UTC))
    updated_date: Optional[datetime] = None
    agent_mode: Optional[AgentMode] = AgentMode.GENERAL
    plan_prompt: Optional[str] = None
    creator: str = SQLField(default="system", index=True)
    slug: Optional[str] = None
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    effort: EffortLevel | None = SQLField(default=None, sa_type=String)
    tools_tokens_size_limit: Optional[int] = None
    smart_tool_selection_enabled: Optional[bool] = False
    file_attachment_enabled: Optional[bool] = SQLField(default=None)
    hedging_config: Optional[HedgingConfig] = SQLField(default=None, sa_column=Column(PydanticType(HedgingConfig)))
    headroom_config: HeadroomConfig | None = SQLField(default=None, sa_column=Column(PydanticType(HeadroomConfig)))
    interactive_enabled: bool = SQLField(default=False, sa_column_kwargs={"server_default": "false"})
    hide_tool_outputs: bool = SQLField(default=False, sa_column_kwargs={"server_default": "false"})
    context: list[Context] = SQLField(default_factory=list, sa_column=Column(PydanticListType(Context)))
    user_abilities: Optional[list[Action]] = SQLField(default=None, sa_column=Column(JSONB))
    assistant_ids: list[str] = SQLField(default_factory=list, sa_column=Column(JSONB))
    enabled_builtin_subagents: list[BuiltinSubagent] = SQLField(
        default_factory=list,
        sa_column=Column(JSONB, nullable=False, server_default="[]"),
    )
    skill_ids: Optional[list[str]] = SQLField(default_factory=list, sa_column=Column(JSONB))
    nested_assistants: list[NestedAssistantResponse] = SQLField(
        default_factory=list, sa_column=Column(PydanticListType(NestedAssistantResponse))
    )
    bedrock: Optional[BedrockAgentData] = SQLField(default=None, sa_column=Column(PydanticType(BedrockAgentData)))
    bedrock_agentcore_runtime: Optional[BedrockAgentcoreRuntimeData] = SQLField(
        default=None, sa_column=Column(PydanticType(BedrockAgentcoreRuntimeData))
    )
    # A2A specific fields
    type: AssistantType = SQLField(
        default=AssistantType.CODEMIE, sa_column_kwargs={"server_default": AssistantType.CODEMIE.name}
    )
    agent_card: Optional[AgentCard] = SQLField(None, sa_column=Column(PydanticType(AgentCard)))
    codeminion: CodeMinionConfig | None = SQLField(None, sa_column=Column(PydanticType(CodeMinionConfig)))
    prompt_variables: list[PromptVariable] = SQLField(
        default_factory=list, sa_column=Column(PydanticListType(PromptVariable))
    )
    origin: Optional[AssistantOrigin] = SQLField(
        default=AssistantOrigin.UNKNOWN, sa_column_kwargs={"server_default": AssistantOrigin.UNKNOWN.name}
    )
    unique_users_count: Optional[int] = SQLField(default=0, index=False)
    unique_likes_count: Optional[int] = SQLField(default=0, index=False)
    unique_dislikes_count: Optional[int] = SQLField(default=0, index=False)
    clone_count: Optional[int] = SQLField(default=0, index=False)
    categories: list[str] = SQLField(default_factory=list, sa_column=Column(JSONB))
    custom_metadata: Optional[dict[str, Any]] = SQLField(default=None, sa_column=Column(JSONB))
    tool_permissions: Optional[ToolPermissionsConfig] = SQLField(
        default=None, sa_column=Column(PydanticType(ToolPermissionsConfig))
    )

    # Runtime-only flags (never persisted, never exposed via API schemas).
    # NOTE: We intentionally do NOT use Pydantic PrivateAttr here because SQLModel instances
    # can be created in a mode where Pydantic private storage is not initialized.
    _runtime_disable_skill_builtin_subagents: bool = False
    _runtime_builtin_subagent: BuiltinSubagent | None = None
    # Request-scoped precomputed skill contributions (resolved once per request).
    # Kept untyped to avoid service-layer imports in REST API models.
    _runtime_skill_contributions: Any = None
    # A virtual assistant the caller named no project for: its project only selects credentials, and its LLM
    # requests are billed as asset-less, to the user's default project (EPMCDME-16625 rows 12 and 14).
    _runtime_bills_as_asset_less: bool = False

    # Custom PostgreSQL indexes
    __table_args__ = (
        Index('ix_assistants_context', 'context', postgresql_using="gin"),
        Index('ix_assistants_created_by_id', text("(created_by->>'id')")),
        Index('ix_assistants_update_date', 'update_date'),
        Index('ix_assistants_created_by_name', text("(created_by->>'name') gin_trgm_ops"), postgresql_using='gin'),
        Index('ix_assistants_name', "name", postgresql_using='gin', postgresql_ops={"name": "gin_trgm_ops"}),
        Index(
            'ix_assistants_description',
            "description",
            postgresql_using='gin',
            postgresql_ops={"description": "gin_trgm_ops"},
        ),
        Index('ix_assistants_id', "id", postgresql_using='gin', postgresql_ops={"id": "gin_trgm_ops"}),
        Index('ix_assistants_categories', 'categories', postgresql_using='gin'),
        Index('ix_assistants_skill_ids', 'skill_ids', postgresql_using='gin'),
        # The moderation queue: a handful of rows out of the whole table, always
        # read oldest-submitted-first (EXECUTION-PLAN 5.6, specs D-53 / P2-18).
        Index(
            'ix_assistants_marketplace_pending_queue',
            'marketplace_status',
            'marketplace_submitted_at',
            postgresql_where=text("marketplace_status = 'PENDING_REVIEW'"),
        ),
        # Bedrock Agent indexes
        Index(
            'ix_assistants_bedrock_aws_settings_id',
            text("(bedrock->>'bedrock_aws_settings_id')"),
            postgresql_using='btree',
        ),
        Index(
            'uq_assistants_bedrock_settings_agent_alias_unique',
            text("(bedrock->>'bedrock_aws_settings_id')"),
            text("(bedrock->>'bedrock_agent_id')"),
            text("(bedrock->>'bedrock_agent_alias_id')"),
            unique=True,
            postgresql_where=text(
                "(bedrock->>'bedrock_aws_settings_id') IS NOT NULL AND "
                "(bedrock->>'bedrock_agent_id') IS NOT NULL AND "
                "(bedrock->>'bedrock_agent_alias_id') IS NOT NULL"
            ),
        ),
        # Human-readable URLs: slug is unique within a project (NULL slugs are exempt)
        Index(
            'uq_assistants_project_slug',
            'project',
            'slug',
            unique=True,
            postgresql_where=text("slug IS NOT NULL"),
        ),
        # Bedrock AgentCore Runtime indexes
        Index(
            'ix_assistants_bedrock_runtime_aws_settings_id',
            text("(bedrock_agentcore_runtime->>'aws_settings_id')"),
            postgresql_using='btree',
        ),
        Index(
            'uq_assistants_bedrock_runtime_settings_endpoint_unique',
            text("(bedrock_agentcore_runtime->>'aws_settings_id')"),
            text("(bedrock_agentcore_runtime->>'runtime_id')"),
            text("(bedrock_agentcore_runtime->>'runtime_endpoint_id')"),
            unique=True,
            postgresql_where=text(
                "(bedrock_agentcore_runtime->>'aws_settings_id') IS NOT NULL AND "
                "(bedrock_agentcore_runtime->>'runtime_id') IS NOT NULL AND "
                "(bedrock_agentcore_runtime->>'runtime_endpoint_id') IS NOT NULL"
            ),
        ),
    )

    @computed_field(return_type=Optional[List[GuardrailAssignmentItem]])
    @property
    def guardrail_assignments(self) -> Optional[List[GuardrailAssignmentItem]]:
        """
        Transient guardrail_assignments field - not stored in database

        ! Get object request scope only !
        """
        return getattr(self, '_guardrail_assignments', None)

    @guardrail_assignments.setter
    def guardrail_assignments(self, value: Optional[List[GuardrailAssignmentItem]]):
        self._guardrail_assignments = value

    @computed_field(return_type=Optional[int])
    @property
    def version(self) -> Optional[int]:
        """Transient version field - not stored in database"""
        return getattr(self, '_version', None)

    @version.setter
    def version(self, value: Optional[int]):
        self._version = value

    @computed_field(return_type=Optional[str])
    @property
    def display_name(self) -> Optional[str]:
        """Transient display_name field - not stored in database, populated at fetch time"""
        return getattr(self, '_display_name', None)

    @display_name.setter
    def display_name(self, value: Optional[str]):
        self._display_name = value

    def model_post_init(self, __context):
        """Initialize transient fields after model creation"""
        super().model_post_init(__context)
        # Initialize _version as instance attribute if not already set
        if not hasattr(self, '_version'):
            object.__setattr__(self, '_version', None)

    @field_serializer("categories")
    def serialize_categories(self, categories_list):
        """Filter out invalid category IDs when serializing the model for API responses."""
        from codemie.service.assistant.category_service import category_service

        # Check if we have enriched categories set (from API enrichment)
        if hasattr(self, '_enriched_categories'):
            return getattr(self, '_enriched_categories')

        if not categories_list:
            return categories_list

        return category_service.filter_valid_category_ids(categories_list)

    @classmethod
    def from_yaml(cls, yaml_str: str, project: str = DEMO_PROJECT):
        """Instantiate an Assistant object from a YAML string"""
        try:
            yaml_dict = yaml.safe_load(yaml_str)
            return cls(**yaml_dict, project=project)
        except yaml.YAMLError as e:
            return f"Error parsing YAML workflow. Yaml: {yaml_str} {e}"

    def is_owned_by(self, user: User):
        if not self.created_by:
            return self.creator == user.id
        return self.created_by.id == user.id

    def is_managed_by(self, user: User):
        return self.project in user.admin_project_names

    def is_shared_with(self, user: User):
        if self.is_global:
            # For marketplace (global) assistants, check if external users have project access
            if user.is_external_user:
                from codemie.configs import config

                allowed_projects = list(set(config.EXTERNAL_USER_ALLOWED_PROJECTS + user.project_names))
                return self.project in allowed_projects
            # Internal users can access all marketplace assistants
            return True
        # Project-wide sharing (original predicate — evaluated first, no DB call)
        return bool(self.project in user.project_names and self.shared)

    def is_granted_to(self, user: User, action, grants) -> bool:
        """Named grant (``Role.GRANTED``), read from grants preloaded by the caller; never for external users."""
        if user.is_external_user or not self.id:
            return False
        return preloaded_grant_covers(grants, self.id, action)

    @staticmethod
    def _should_update_field(field: str, fields_set: set | None) -> bool:
        """Check if a field should be updated based on whether it was explicitly set."""
        return fields_set is None or field in fields_set

    @staticmethod
    def _get_field_value_for_update(field: str, field_value: Any) -> Any:
        """Get the appropriate value for a field update, handling special cases."""
        if field in ('prompt_variables', 'categories') and field_value is None:
            return []
        return field_value

    def _should_update_system_prompt(self, request: AssistantRequest, fields_set: set | None) -> bool:
        """Determine if system_prompt should be updated."""
        if self.system_prompt == request.system_prompt:
            return False
        return fields_set is None or 'system_prompt' in fields_set

    def _map_assistant_request(self, request: AssistantRequest):
        """
        Maps values from an AssistantRequest to this assistant instance.
        Only updates fields that were explicitly set in the request.
        Args:
            request: The AssistantRequest containing the new values
        """
        # Required fields are always updated
        self.name = request.name
        self.updated_date = datetime.now(UTC)

        # Type-safe field mapping using reflection
        fields_set = request.model_fields_set
        request_fields = request.model_fields

        # Get all updatable fields except special cases that need custom handling
        updatable_fields = [
            field
            for field in request_fields
            if field
            not in (
                'name',
                'system_prompt',
                'guardrail_assignments',
                'skip_integration_validation',
                'source_assistant_id',
            )  # type: ignore[union-attr]
        ]

        # Update fields based on whether they were explicitly set or we're in legacy mode
        for field in updatable_fields:
            field_value = getattr(request, field)
            if self._should_update_field(field, fields_set):
                value_to_set = self._get_field_value_for_update(field, field_value)
                setattr(self, field, value_to_set)

        # Special handling for system_prompt
        # Note: system_prompt_history is now populated from AssistantConfiguration versions
        if self._should_update_system_prompt(request, fields_set):
            self.system_prompt = request.system_prompt

        derive_assistant_type(self, request.type if "type" in fields_set else None)
        if self.type == AssistantType.CODEMIE:
            error = codemie_requirement_error(self)
            if error:
                raise ValueError(error)

    def validate_fields(self) -> str:
        for check in (
            self._check_slug_uniqueness,
            self._check_categories,
            self._validate_assistant_ids,
            self._validate_prompt_variables,
            self._validate_mcp_server_names,
            self._validate_disabled_context_tools,
        ):
            error = check()
            if error:
                return error

        return ""

    def _check_slug_uniqueness(self) -> Optional[str]:
        if self.slug:
            # Without a project the check can't be scoped (the partial unique index is
            # on (project, slug)), so there's nothing to enforce — treat as valid.
            if not self.project:
                return ""
            # Per-project, not global: the same slug may exist in different projects.
            assistant_by_slug = self.get_by_fields({"slug.keyword": self.slug, "project.keyword": self.project})
            if assistant_by_slug and assistant_by_slug.id != self.id:
                return (
                    f"Slug '{self.slug}' is already used by another assistant in this project. "
                    "Slugs must be unique within a project — please choose a different slug."
                )
            return ""
        return None

    def _check_categories(self) -> Optional[str]:
        from codemie.service.assistant.category_service import category_service

        if not self.categories:
            return None
        try:
            self.categories = category_service.validate_category_ids(self.categories)
        except Exception as e:
            return str(e)

        return ""

    def _validate_prompt_variables(self) -> Optional[str]:
        """Validate that prompt variables have unique keys"""
        if not self.prompt_variables:
            return None

        keys = [var.key for var in self.prompt_variables]
        duplicate_keys = {key for key in keys if keys.count(key) > 1}

        if duplicate_keys:
            return f'Duplicate prompt variable keys detected: {", ".join(duplicate_keys)}'

        return None

    def _validate_mcp_server_names(self) -> Optional[str]:
        names = [s.name for s in (self.mcp_servers or [])]
        duplicates = {n for n in names if names.count(n) > 1}
        if duplicates:
            return f"Duplicate MCP server names detected: {', '.join(sorted(duplicates))}"
        return None

    def _validate_disabled_context_tools(self) -> str | None:
        invalid = {n for n in (self.disabled_context_tools or []) if n not in DEFAULT_CONTEXT_TOOL_NAMES}
        if invalid:
            return f"Unknown deselected default tools detected: {', '.join(sorted(invalid))}"
        return None

    def _validate_assistant_ids(self) -> Optional[str]:
        """
        Validate sub-assistant IDs for this assistant.

        Returns:
            None if validation passes, error message string if validation fails

        Validation rules:
            - Admins bypass all validation
            - Marketplace assistants (is_global=True) can always be used
            - Private assistants require project match
            - No circular references allowed
            - No nested assistants allowed (sub-assistants cannot have their own sub-assistants)

        Optimization:
            - Only validates newly added assistant IDs (not previously validated ones)
            - Skip validation if no new assistants were added
        """
        if not self.assistant_ids:
            return None

        # Get only the newly added assistant IDs that need validation
        changed_assistant_ids = self._get_changed_assistant_ids()

        # Skip validation if no new IDs were added (only removals or no changes)
        if not changed_assistant_ids:
            return None

        from codemie.rest_api.security.user_context import get_current_user

        user = get_current_user()
        if not user:
            return "User context is required for assistant validation"

        from codemie.service.assistant.sub_assistant_validator import SubAssistantValidator

        # Validate only newly added assistants
        return SubAssistantValidator().validate_sub_assistants(
            parent=self, sub_assistant_ids=list(changed_assistant_ids), user=user
        )

    def _get_changed_assistant_ids(self) -> set[str]:
        """
        Get the diff of newly added assistant IDs by comparing with database value.

        Returns:
            Set of newly added assistant IDs that need validation.
            Returns all current IDs if this is a new object or if comparison fails (safe default).
        """
        # New object (no id) → validate all current IDs
        if not self.id:
            return set(self.assistant_ids or [])

        try:
            # Create a fresh session and query database value
            with Session(self.get_engine()) as session:
                # Query only the assistant_ids field from the database
                statement = select(Assistant.assistant_ids).where(Assistant.id == self.id)
                db_assistant_ids = session.exec(statement).first()

                # If not found in DB, validate all current IDs (new object being saved)
                if db_assistant_ids is None:
                    return set(self.assistant_ids or [])

                # Get current and DB IDs as sets
                current_ids = set(self.assistant_ids or [])
                db_ids = set(db_assistant_ids or [])

                # Return only newly added IDs (diff: current - db)
                changed_assistant_ids = current_ids - db_ids
                return changed_assistant_ids

        except Exception:
            # If we can't determine (DB error, etc.), validate all current IDs
            # This is the safe default to ensure validation runs when needed
            return set(self.assistant_ids or [])


# The 7 columns a marketplace moderation transition owns. `BaseModelWithSQLSupport.update()`
# does a full-row `session.merge(self)`, so any caller holding a copy of `self` loaded
# before a concurrent moderation decision committed would otherwise revert that decision
# on its own next save. Callers that are not themselves performing a moderation transition
# must call `Assistant.refresh_marketplace_columns_from_db()` immediately before `update()`
# to pick up the current committed values first. Module-level (not a class attribute) so
# Pydantic's metaclass doesn't mistake a leading-underscore name for a private model field.
MARKETPLACE_COLUMNS = (
    "is_global",
    "marketplace_status",
    "marketplace_submitted_at",
    "marketplace_version",
    "is_verified",
    "marketplace_decided_at",
    "marketplace_decided_by",
    "marketplace_decision_reason",
)


class Assistant(BaseModelWithSQLSupport, AssistantBase, McpRowsMixin, table=True):
    """SQLModel version of Assistant for PostgreSQL storage"""

    __tablename__ = "assistants"

    # Version tracking field
    version_count: int = SQLField(default=1, index=True, sa_column_kwargs={"server_default": "1"})

    # Same property as McpRowsMixin, re-declared only to give the API schema a typed list.
    @computed_field(return_type=list[MCPServerDetails])
    @property
    def mcp_servers(self) -> list[MCPServerDetails]:
        return self._read_mcp_servers()

    @mcp_servers.setter
    def mcp_servers(self, entries: list[MCPServerDetails] | list[dict] | None) -> None:
        self._write_mcp_servers(entries)

    @classmethod
    def lookup_select(cls, id_: str | ColumnElement[str], *, id_column: str = "id") -> Select:
        from codemie.core.models import Application

        return (
            select(cls, Application.display_name)
            .outerjoin(Application, cls.project == Application.name)
            .where(cls.__table__.c[id_column] == id_)
            .options(without_mcp_rows(cls))
        )

    @classmethod
    def lookup_row(cls, row: Sequence[Any]) -> "Assistant":
        assistant, display_name = row[0], row[1]
        assistant.display_name = display_name
        load_mcp_rows(assistant)
        return assistant

    @classmethod
    def get_by_id(cls, id_: str) -> "Assistant":
        from codemie.clients.postgres import get_session
        from codemie.core.models import Application
        from sqlmodel import select

        with get_session() as session:
            result = session.exec(
                select(cls, Application.display_name)
                .outerjoin(Application, cls.project == Application.name)
                .where(cls.id == id_)
            ).first()

        if not result:
            raise KeyError(f"No {cls.__tablename__} found with id {id_}")

        assistant, display_name = result
        assistant.display_name = display_name
        return assistant

    def refresh_marketplace_columns_from_db(self) -> None:
        """Overwrite the in-memory marketplace columns with the current committed
        DB values, so a subsequent `update()` merge cannot clobber a concurrent
        moderation decision with stale data this object was loaded with."""
        from codemie.clients.postgres import get_session
        from sqlmodel import select

        with get_session() as session:
            row = session.exec(
                select(*(getattr(Assistant, col) for col in MARKETPLACE_COLUMNS)).where(Assistant.id == self.id)
            ).first()
        if row is None:
            return
        for col, value in zip(MARKETPLACE_COLUMNS, row, strict=True):
            setattr(self, col, value)

    def update_assistant(self, request: AssistantRequest, user: User, change_notes: Optional[str] = None):
        """
        Update assistant and create a new version.

        NOTE: This method now creates a version record using AssistantVersionService.
        Import is done inside method to avoid circular dependency.
        """
        # Import here to avoid circular dependency
        from codemie.service.assistant.assistant_version_service import AssistantVersionService
        from codemie.service.assistant.assistant_version_compare_service import AssistantVersionCompareService

        has_content_changes = AssistantVersionCompareService.has_configuration_changes(self.id, request)

        # Update master record fields (only non-versioned fields like name, slug, etc.)
        self._map_assistant_request(request)

        # Owner edits never touch marketplace columns themselves, but update()'s
        # full-row merge would otherwise overwrite a concurrent moderation
        # decision with the stale values this object was loaded with.
        self.refresh_marketplace_columns_from_db()

        # Invalidating an open review or an approval is NOT done here: it is a queue-service
        # transition (RE_SUBMIT -- CAS on the version, ledger row, activity event) that the
        # caller runs once this edit is committed; see `update_assistant` in the assistants
        # router. A silent status write from this generic merge took a pending submission
        # out of the queue with no record and no CAS against a concurrent decision.

        self.update()

        if has_content_changes:
            # Create new version with configuration changes
            AssistantVersionService.create_new_version(
                assistant=self, request=request, user=user, change_notes=change_notes
            )

    @classmethod
    def delete_assistant(cls, assistant_id: str, user: User | None = None):
        from codemie.service.assistant.assistant_share_service import AssistantShareService  # circular at import time
        from codemie.service.settings.scheduler_settings_service import SchedulerSettingsService
        from codemie.rest_api.models.settings import Settings
        from codemie_tools.base.models import CredentialTypes

        assistant = cls.find_by_id(assistant_id)
        if assistant:
            assistant_project = assistant.project
            assistant_internal_id = str(assistant.id)

            for credential_type in (CredentialTypes.SCHEDULER, CredentialTypes.WEBHOOK):
                try:
                    deleted = SchedulerSettingsService.delete_integrations_by_resource(
                        resource_id=assistant_internal_id,
                        project_name=assistant_project,
                        credential_type=credential_type,
                    )
                    if deleted:
                        logger.info(
                            f"Deleted {deleted} {credential_type.value} integration(s) for assistant {assistant_id}"
                        )
                except Exception as e:
                    logger.warning(
                        f"Failed to delete {credential_type.value} integrations for assistant {assistant_id}: {e}"
                    )

            try:
                pruned = Settings.prune_ms_teams_assistant_id(assistant_internal_id)
                if pruned:
                    logger.info(f"Pruned assistant {assistant_id} from {pruned} ms_teams settings row(s)")
            except Exception as e:
                logger.warning(f"Failed to prune ms_teams assistant_ids for assistant {assistant_id}: {e}")

            # Strict audit: a failure here aborts the delete so grants are never dropped unaudited.
            # One transaction for grants + audit + the row itself: any failure rolls all of it back.
            with Session(cls.get_engine()) as session:
                AssistantShareService.remove_all_grants(
                    user, assistant_internal_id, assistant_project, session, label=assistant.name
                )
                session.delete(assistant)
                session.commit()
            GuardrailService.remove_guardrail_assignments_for_entity(GuardrailEntity.ASSISTANT, assistant_internal_id)
            cls._purge_marketplace_moderation_data(assistant_id)
            return
        return {"status": "not found"}

    @staticmethod
    def _purge_marketplace_moderation_data(assistant_id: str) -> None:
        """Remove this assistant's moderation history (EXECUTION-PLAN 8.7; F-39, R12, S16).

        POLICY -- this is a deliberate decision, not a cascade. `design-persistence.md`
        2.4 gives `mm_audit_verdict.assistant_id` NO foreign key to `assistants.id` on
        purpose: moderation history has to be able to outlive the entity, so that a
        reviewer cannot erase the record of what they decided by deleting the thing they
        decided about. A cascade would destroy exactly that guarantee, so the cleanup is
        an explicit call here, and the policy is split by what the row is a record OF:

          * machine-generated assessments of the deleted content -- verdicts, findings,
            similarity rows, LLM assessments, events -- are PURGED. They quote the
            assistant's own prompt and description, they say nothing about any person,
            and they are what makes a deleted assistant reappear as a Cleanup row with a
            NULL name and 404 when clicked (F-39);
          * `mm_review_decision` rows are ANONYMISED, not deleted: which administrator
            decided what, from which state, when, survives; the free text that quoted the
            deleted content is replaced by a redaction tombstone and the row is stamped
            `redacted_at`.

        The statements live in `service/marketplace_management/audit_retention.py`, which
        is also where the sweep that catches historic orphans lives.

        Failures are logged and swallowed. A moderation table that is unreachable must
        not make assistants undeletable -- the daily sweep reclaims anything this call
        misses, so failing closed here would trade a retention lag for an outage on a
        core endpoint.
        """
        try:
            import sqlmodel

            from codemie.clients.postgres import PostgresClient
            from codemie.service.marketplace_management import audit_retention

            with sqlmodel.Session(PostgresClient.get_engine()) as session:
                audit_retention.marketplace_moderation_purge_repository.purge_entity(
                    entity_kind="ASSISTANT", entity_id=assistant_id, session=session
                )
                session.commit()
        except Exception as exc:  # noqa: BLE001 - see the docstring
            logger.warning(f"Failed to purge marketplace moderation data for assistant {assistant_id}: {exc}")

    # noinspection PyMethodOverriding
    @classmethod
    def get_by_ids(cls, user: User, ids: list[str], parent_assistant: Optional['Assistant'] = None):  # type: ignore[override]
        """
        Get assistants by IDs with proper permission filtering.
        Override base method to add user-based authorization filtering.

        Args:
            user: The user requesting access
            ids: List of assistant IDs to retrieve
            parent_assistant: Optional parent assistant. If provided and is_global=True,
                             subassistants will be accessible even if they're not published

        Returns:
            List of assistants the user has READ access to
        """
        with Session(cls.get_engine()) as session:
            statement = select(cls).where(cls.id.in_(ids))  # type: ignore[attr-defined]
            statement = statement.order_by(cls.update_date.desc())  # type: ignore[attr-defined]
            entries = session.exec(statement).all()

        # If parent assistant is global (published to marketplace), allow access to all its subassistants
        if parent_assistant and parent_assistant.is_global:
            return list(entries)

        ability = Ability(user)
        return [entry for entry in entries if ability.can(Action.READ, entry)]

    @classmethod
    def get_by_ids_no_permission_check(cls, ids: List[str]) -> List['Assistant']:
        return super().get_by_ids(ids)  # type: ignore

    @classmethod
    def get_ids_by_names(cls, names: List[str]) -> List[tuple[str, str]]:
        """Every live `(id, name)` pair whose name is one of `names` - the directory read behind the
        name-keyed agents-usage table.

        Names are neither unique nor immutable, so one name may come back with several ids and a
        caller decides what that means; this only reports what is live. Projected to the two columns
        rather than loading whole rows, because the caller hands in every bucket a table formed.
        """
        with Session(cls.get_engine()) as session:
            statement = select(cls.id, cls.name).where(cls.name.in_(names))  # type: ignore[arg-type]
            return [tuple(row) for row in session.exec(statement).all()]

    @classmethod
    def get_by_icon_url(cls, icon_url: str):
        with Session(cls.get_engine()) as session:
            statement = select(cls).where(cls.icon_url == icon_url)
            return session.exec(statement).all()

    @classmethod
    def get_global_parents(cls, sub_assistant_id: str) -> List['Assistant']:
        """Marketplace (is_global) assistants that list ``sub_assistant_id`` in their ``assistant_ids``."""
        with Session(cls.get_engine()) as session:
            statement = select(cls).where(
                cls.is_global == True,  # noqa: E712
                cls.assistant_ids.contains([sub_assistant_id]),  # type: ignore[attr-defined]
            )
            return list(session.exec(statement).all())

    @classmethod
    def get_uploaded_icon_batch(cls, after_id: str | None, limit: int) -> List['Assistant']:
        """Assistants whose icon_url references a stored file, ordered by id, strictly after ``after_id``."""
        with Session(cls.get_engine()) as session:
            statement = select(cls).where(cls.icon_url.contains("/v1/files/"))  # type: ignore[union-attr]
            if after_id is not None:
                statement = statement.where(cls.id > after_id)
            return list(session.exec(statement.order_by(cls.id).limit(limit)).all())

    @classmethod
    def get_by_bedrock_aws_settings_id(cls, bedrock_aws_settings_id: str):
        """
        Retrieve all assistants filtered by bedrock_aws_settings_id.
        """
        with Session(cls.get_engine()) as session:
            statement = select(cls).where(
                cls.bedrock["bedrock_aws_settings_id"].astext == bedrock_aws_settings_id  # type: ignore
            )
            return session.exec(statement).all()

    @classmethod
    def get_by_bedrock_runtime_aws_settings_id(cls, aws_settings_id: str):
        """
        Retrieve all assistants filtered by bedrock_agentcore_runtime aws setting id.
        """
        with Session(cls.get_engine()) as session:
            statement = select(cls).where(
                cls.bedrock_agentcore_runtime["aws_settings_id"].astext == aws_settings_id  # type: ignore
            )
            return session.exec(statement).all()

    @classmethod
    def by_datasource_run(cls, datasource: IndexInfo):
        with Session(cls.get_engine()) as session:
            statement = select(cls).where(
                and_(
                    cls.project == datasource.project_name,
                    cls.context.cast(JSONB).contains(  # type: ignore[attr-defined]
                        [{'name': datasource.repo_name, 'context_type': Context.index_info_type(datasource)}]
                    ),
                )
            )
            entries = session.exec(statement).all()
        return [AssistantListResponse(**entry.model_dump()) for entry in entries]


# ============================================================================
# Assistant Versioning Models
# ============================================================================


attach_mcp_rows(Assistant, AssistantMcpServer, on_flush=apply_delete_rule)


class AssistantConfiguration(BaseModelWithSQLSupport, table=True):
    """
    Version configuration record for an assistant.

    Each record represents a snapshot of the assistant's configuration
    at a specific point in time. Configurations are immutable once created.
    """

    __tablename__ = "assistant_configurations"

    # Primary identification
    id: Optional[str] = SQLField(default=None, primary_key=True)
    assistant_id: str = SQLField(foreign_key="assistants.id", index=True, ondelete="CASCADE")
    version_number: int = SQLField(index=True)

    # Timestamps and attribution
    created_date: datetime = SQLField(default_factory=lambda: datetime.now(UTC))
    created_by: Optional[CreatedByUser] = SQLField(default=None, sa_column=Column(PydanticType(CreatedByUser)))

    # Versioned configuration fields
    description: str
    system_prompt: str
    llm_model_type: Optional[str] = None
    enable_image_generation: Optional[bool] = False
    file_attachment_enabled: Optional[bool] = SQLField(default=None)
    hide_tool_outputs: bool = SQLField(default=False, sa_column_kwargs={"server_default": "false"})
    image_generation_model: Optional[str] = None
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    effort: EffortLevel | None = SQLField(default=None, sa_type=String)
    tools_tokens_size_limit: Optional[int] = None

    # Complex configuration (JSONB)
    context: list[Context] = SQLField(default_factory=list, sa_column=Column(PydanticListType(Context)))
    toolkits: list[ToolKitDetails] = SQLField(default_factory=list, sa_column=Column(PydanticListType(ToolKitDetails)))
    disabled_context_tools: list[str] = SQLField(
        default_factory=list,
        sa_column=Column(JSONB, nullable=False, server_default="[]"),
    )
    mcp_servers: list[MCPServerDetails] = SQLField(
        default_factory=list, sa_column=Column(PydanticListType(MCPServerDetails))
    )
    assistant_ids: list[str] = SQLField(default_factory=list, sa_column=Column(JSONB))
    conversation_starters: list[str] = SQLField(default_factory=list, sa_column=Column(JSONB))

    # Optional fields
    bedrock: Optional[BedrockAgentData] = SQLField(default=None, sa_column=Column(PydanticType(BedrockAgentData)))
    bedrock_agentcore_runtime: Optional[BedrockAgentcoreRuntimeData] = SQLField(
        default=None, sa_column=Column(PydanticType(BedrockAgentcoreRuntimeData))
    )
    agent_card: Optional[AgentCard] = SQLField(default=None, sa_column=Column(PydanticType(AgentCard)))
    codeminion: CodeMinionConfig | None = SQLField(default=None, sa_column=Column(PydanticType(CodeMinionConfig)))
    custom_metadata: Optional[dict[str, Any]] = SQLField(default=None, sa_column=Column(JSONB))

    # Change tracking
    change_notes: Optional[str] = None

    # Indexes
    __table_args__ = (
        Index(
            'ix_assistant_configs_assistant_version',
            'assistant_id',
            'version_number',
            unique=True,
            postgresql_ops={'version_number': 'DESC'},
        ),
        Index('ix_assistant_configs_created_date', 'created_date', postgresql_ops={'created_date': 'DESC'}),
        Index('ix_assistant_configs_created_by_id', text("(created_by->>'id')")),
    )

    @classmethod
    def get_by_assistant_and_version(cls, assistant_id: str, version_number: int) -> Optional['AssistantConfiguration']:
        """Get specific version of assistant configuration"""
        with Session(cls.get_engine()) as session:
            statement = select(cls).where(and_(cls.assistant_id == assistant_id, cls.version_number == version_number))
            return session.exec(statement).first()

    @classmethod
    def get_current_version(cls, assistant_id: str) -> Optional['AssistantConfiguration']:
        """Get the latest version for an assistant"""
        with Session(cls.get_engine()) as session:
            statement = select(cls).where(cls.assistant_id == assistant_id).order_by(cls.version_number.desc())  # type: ignore[attr-defined]
            return session.exec(statement).first()

    @classmethod
    def get_version_history(
        cls, assistant_id: str, page: int = 0, per_page: int = 20
    ) -> list['AssistantConfiguration']:
        """Get version history for an assistant with pagination"""
        with Session(cls.get_engine()) as session:
            statement = (
                select(cls)
                .where(cls.assistant_id == assistant_id)
                .order_by(cls.version_number.desc())  # type: ignore[attr-defined]
                .offset(page * per_page)
                .limit(per_page)
            )
            return list(session.exec(statement).all())

    @classmethod
    def count_versions(cls, assistant_id: str) -> int:
        """Count total versions for an assistant"""
        from sqlmodel import func

        with Session(cls.get_engine()) as session:
            statement = select(func.count()).select_from(cls).where(cls.assistant_id == assistant_id)
            return session.exec(statement).one()

    @classmethod
    def get_latest_version_number(cls, assistant_id: str) -> int:
        """
        Get the latest version number for an assistant by querying the database.
        Returns 0 if no versions exist yet.

        Args:
            assistant_id: The assistant ID

        Returns:
            Latest version number, or 0 if no versions exist
        """
        from sqlmodel import func

        with Session(cls.get_engine()) as session:
            statement = select(func.max(cls.version_number)).where(cls.assistant_id == assistant_id)
            result = session.exec(statement).one()
            return result if result is not None else 0


class AssistantVersionHistoryResponse(BaseModel):
    """Response model for version history listing"""

    versions: list[AssistantConfiguration]
    total_versions: int
    assistant_name: str
    assistant_id: str


class AssistantVersionCompareResponse(BaseModel):
    """Response model for version comparison"""

    assistant_id: str
    version1: AssistantConfiguration
    version2: AssistantConfiguration
    differences: dict[str, Any]  # Output from deepdiff
    change_summary: str  # Human-readable summary


class AssistantRollbackRequest(BaseModel):
    """Request model for version rollback"""

    change_notes: Optional[str] = Field(default=None, description="Notes explaining why this rollback was performed")


class VirtualAssistant(AssistantBase, McpServersFieldMixin):
    execution_id: Optional[str] = None
    # True only for the temporary assistant of a workflow tool step; set by trusted workflow code, never from a
    # request. A tool step has no model that wrote the script, so its script runs get no savings estimate.
    is_tool_step: bool = False


class VirtualIdeAssistant(AssistantBase, McpServersFieldMixin):
    def save(self, refresh=False, validate=True) -> PostResponse:
        # NOOP, Virtual IDE assistant should not persist
        pass

    def delete(self):
        # NOOP, Virtual IDE assistant should not persist
        pass

    def update(self, refresh=False, validate=True):
        # NOOP, Virtual IDE assistant should not persist
        pass


class AssistantHealthCheckRequest(BaseModel):
    """Request model for assistant health check"""

    version: Optional[int] = Field(default=None, description="Optional version to test")


class AssistantHealthCheckError(BaseModel):
    """Error details for assistant health check"""

    message: str
    details: Optional[str] = None
    help: Optional[str] = None
    error_type: Optional[str] = None


class AssistantHealthCheckResponse(BaseModel):
    """Response model for assistant health check"""

    model_config = {"exclude_none": True}

    is_healthy: bool = Field(description="Whether the assistant is healthy and functional")
    assistant_id: str = Field(description="ID of the checked assistant")
    assistant_name: Optional[str] = Field(default=None, description="Name of the checked assistant")
    configuration_valid: bool = Field(description="Whether the assistant configuration is valid")
    execution_successful: bool = Field(
        default=False, description="Whether the assistant successfully executed and generated a response"
    )
    tools_available: Optional[set[str]] = Field(
        default=None, description="Set of tool names actually loaded in the agent"
    )
    tools_available_count: Optional[int] = Field(
        default=None, description="Number of tools actually loaded in the agent"
    )
    tools_misconfigured: Optional[set[str]] = Field(
        default=None, description="Set of expected tool names that failed to load in the agent"
    )
    tools_misconfigured_count: Optional[int] = Field(
        default=None, description="Number of misconfigured tools that failed to load"
    )
    error: Optional[AssistantHealthCheckError] = Field(default=None, description="Error details if health check failed")


class VirtualAssistantChatRequest(FileNamesCountValidatorMixin, BaseModel):
    """
    Request model for ephemeral virtual assistant inference.
    The assistant definition is provided inline; no database record is used.
    History is never persisted regardless of save_history value.
    """

    # --- Assistant definition fields ---
    system_prompt: str = Field(
        default='',
        description='System prompt for the virtual assistant.',
    )
    llm_model_type: Optional[str] = Field(
        default=None,
        description="LLM model identifier (e.g. 'gpt-4o', 'claude-3-5-sonnet'). "
        'Falls back to deployment default if omitted.',
    )
    temperature: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=2.0,
        description='Sampling temperature. Uses model default if omitted.',
    )
    top_p: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description='Top-p nucleus sampling parameter.',
    )
    effort: EffortLevel | None = Field(
        default=None,
        description='Reasoning effort level. Uses model default if omitted or unsupported.',
    )
    tools_tokens_size_limit: Optional[int] = Field(
        default=None,
        gt=0,
        description='Max token size limit for tool outputs for this virtual assistant.',
    )
    toolkits: list[ToolKitDetails] = Field(
        default_factory=list,
        description='Toolkits to enable for this request.',
    )
    context: list[Context] = Field(
        default_factory=list,
        description='Knowledge base or code context sources.',
    )
    mcp_servers: list[MCPServerDetails] = Field(
        default_factory=list,
        description='MCP server definitions to attach.',
    )
    skill_ids: list[str] = Field(
        default_factory=list,
        description='Skill IDs to include in addition to inline configuration.',
    )
    assistant_ids: list[str] = Field(
        default_factory=list,
        description='Sub-assistant IDs to include (orchestrator pattern).',
    )
    enabled_builtin_subagents: list[BuiltinSubagent] = Field(
        default_factory=list,
        description=(
            "Builtin subagents to enable for this virtual assistant. "
            "They will be created as LangGraph supervisor subagents at runtime."
        ),
    )
    agent_mode: AgentMode = Field(
        default=AgentMode.GENERAL,
        description="Agent execution mode: 'general' or 'plan_execute'.",
    )
    plan_prompt: Optional[str] = Field(
        default=None,
        description="Planning prompt used when agent_mode is 'plan_execute'.",
    )
    smart_tool_selection_enabled: bool = Field(
        default=False,
        description='Enable LLM-driven smart tool selection.',
    )
    prompt_variables: list[PromptVariable] = Field(
        default_factory=list,
        description='Variables to interpolate into system_prompt.',
    )

    # --- Chat parameters (same semantics as AssistantChatRequest) ---
    conversation_id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        description='Conversation identifier. Auto-generated if omitted.',
    )
    text: Optional[str] = Field(
        default=None,
        description='User message text.',
    )
    content_raw: Optional[str] = Field(
        default='',
        description='Raw content string (e.g. IDE content).',
    )
    file_names: Optional[list[str]] = Field(
        default_factory=list,
        description='File URLs previously uploaded via the files endpoint.',
    )

    history: list[ChatMessage] | str = Field(
        default_factory=list,
        description='Conversation history messages or serialized string.',
    )
    stream: Optional[bool] = Field(
        default=False,
        description='Whether to stream the response as NDJSON.',
    )
    stream_format: Optional[Literal["sse", "ndjson"]] = Field(
        default=None,
        description=(
            "Stream encoding: 'sse' for Server-Sent Events (also selected by an Accept: text/event-stream header), "
            "'ndjson' (default) otherwise."
        ),
    )
    output_schema: Annotated[
        Optional[dict],
        AfterValidator(AssistantChatRequest.validate_structured_output),
    ] = Field(
        default=None,
        description='JSON Schema for structured output validation.',
    )
    tools_config: Optional[list[ToolConfig]] = Field(
        default=None,
        description='Per-tool credential overrides.',
    )
    metadata: Optional[dict[str, Any]] = Field(
        default=None,
        description='Arbitrary metadata passed through to the agent.',
    )
    top_k: int = Field(
        default=10,
        description='Number of context chunks to retrieve.',
    )
    disable_cache: Optional[bool] = Field(
        default=False,
        description='Disable prompt caching for this request.',
    )
    mcp_server_single_usage: bool | None = Field(
        default=None,
        description='Override conversation-level MCP single-usage setting.',
    )

    # save_history is accepted for signature symmetry but always treated as False.
    save_history: bool = Field(
        default=False,
        description='Always False for virtual assistants. Field is accepted but ignored.',
    )


class ToolCallDecision(BaseModel):
    """One user decision on a shown call of a paused tool-call confirmation."""

    thought_id: str
    action: ToolCallAction


class ToolCallResumeRequest(BaseModel):
    """Resume body: either `decisions` for every shown call, or the single-call `action` form."""

    conversation_id: str
    decisions: list[ToolCallDecision] | None = None
    action: ToolCallAction | None = None
    stream: bool = True
    stream_format: Literal["sse", "ndjson"] | None = None
    thought_id: str | None = None

    def shape_error(self) -> str | None:
        """Why the body is not one of the two forms; the resume handler answers it with 422 after authorising."""
        if self.decisions is not None:
            if self.action is not None or self.thought_id is not None:
                return "send either decisions or action, not both; thought_id is not allowed with decisions"
        elif self.action is None:
            return "send either decisions or action"
        return None
