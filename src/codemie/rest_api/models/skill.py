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
Skill models for the Skills system.

Skills are modular knowledge units that provide domain-specific instructions,
best practices, and code examples to AI assistants.
"""

from __future__ import annotations

from datetime import datetime, UTC
from enum import Enum
from typing import Optional
from uuid import uuid4

from pydantic import BaseModel, Field, computed_field, field_validator
from sqlalchemy import Index, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field as SQLField, Column

from codemie.core.ability import Owned
from codemie.core.constants import DEMO_PROJECT
from codemie.core.models import CreatedByUser
from codemie.rest_api.models.base import BaseModelWithSQLSupport, CommonBaseModel, PydanticType, PydanticListType
from codemie.rest_api.security.user import User
from codemie.service.dynamic_config_service import DynamicConfigService
from codemie.service.file_service.workspace_path_rules import (
    MAX_SKILL_NAME_LENGTH,
)

# ToolKitDetails and MCPServerDetails are imported here to avoid duplication; assistant.py does not
# import skill.py so there is no circular dependency.
from codemie.rest_api.models.assistant import MCPServerDetails, ToolKitDetails
from codemie.rest_api.models.mcp_rows import McpRowsMixin, apply_delete_rule, attach_mcp_rows
from codemie.rest_api.models.mcp_server_rows import SkillMcpServer

from codemie.service.subagents.builtin_subagents import BuiltinSubagent
from codemie.core.utils import dedupe_preserve_order


class SkillVisibility(str, Enum):
    """Visibility levels for skills"""

    PRIVATE = "private"  # Only creator can access
    PROJECT = "project"  # All users in same project can access
    PUBLIC = "public"  # All users can access


class SkillScopeFilter(str, Enum):
    """Scope filters for skill listing"""

    MARKETPLACE = "marketplace"
    PROJECT = "project"
    PROJECT_WITH_MARKETPLACE = "project_with_marketplace"
    # Note: Individual project names are handled dynamically


class MarketplaceFilter(str, Enum):
    """Marketplace filtering mode for skill queries"""

    DEFAULT = "default"  # Normal behavior (include marketplace unless project filter set)
    EXCLUDE = "exclude"  # Exclude marketplace (PUBLIC) skills
    INCLUDE = "include"  # Include marketplace skills even when project filter is set


class SkillSortBy(str, Enum):
    """Sort options for skill listing"""

    CREATED_DATE = "created_date"
    ASSISTANTS_COUNT = "assistants_count"
    RELEVANCE = "relevance"


class SkillCategory(str, Enum):
    """Predefined categories for skills"""

    # Core development categories
    DEVELOPMENT = "development"
    ENGINEERING = "engineering"
    TESTING = "testing"
    QUALITY_ASSURANCE = "quality_assurance"
    CODE_REVIEW = "code_review"
    DOCUMENTATION = "documentation"

    # Operations & infrastructure
    DEVOPS = "devops"
    SECURITY = "security"
    COMPLIANCE = "compliance"
    MONITORING_ALERTS = "monitoring_alerts"

    # Architecture & design
    ARCHITECTURE = "architecture"
    UI_UX_DESIGN = "ui_ux_design"

    # Data & analytics
    DATA_ANALYSIS = "data_analysis"
    DATA_ANALYTICS = "data_analytics"

    # Business & management
    PROJECT_MANAGEMENT = "project_management"
    PRODUCT_MANAGEMENT = "product_management"
    BUSINESS_ANALYSIS = "business_analysis"

    # Migration & modernization
    MIGRATION_MODERNIZATION = "migration_modernization"

    # Support & customer
    SUPPORT = "support"
    CUSTOMER_EXPERIENCE = "customer_experience"

    # Knowledge & training
    KNOWLEDGE_MANAGEMENT = "knowledge_management"
    TRAINING = "training"

    # Sales & presales
    PRESALES = "presales"

    # Other
    INTERVIEW = "interview"
    TALENT_ACQUISITION = "talent_acquisition"
    OTHER = "other"


# =============================================================================
# Constants
# =============================================================================

# Validation constants
MAX_CATEGORIES_PER_SKILL = 3
MAX_CATEGORIES_ERROR_MSG = "Maximum 3 categories allowed per skill"
# Default maximum skill content length used when the DynamicConfig key is unset
# or misconfigured. Not an absolute ceiling: the effective limit is resolved at
# runtime via get_skill_max_content_length() and the DynamicConfig key
# SKILL_MAX_CONTENT_LENGTH; write validators call the accessor, not this constant.
DEFAULT_CONTENT_LENGTH = 30000
# Minimum allowed content length — mirrored in Field(min_length=...) on write models
# and in the /skills/config response so clients see a consistent range.
MIN_CONTENT_LENGTH = 100
SKILL_MAX_CONTENT_LENGTH_CONFIG_KEY = "SKILL_MAX_CONTENT_LENGTH"


def get_skill_max_content_length() -> int:
    """Return the effective maximum allowed skill content length.

    Configurable per deployment/environment via the DynamicConfig key
    ``SKILL_MAX_CONTENT_LENGTH``. Falls back to ``DEFAULT_CONTENT_LENGTH`` (30000)
    when the key is unset or the lookup fails, so validation never breaks on a
    configuration/DB error.

    The returned value is always >= MIN_CONTENT_LENGTH so misconfiguration can
    never produce an impossible constraint (max < min) or DoS all writes.
    """
    result = DynamicConfigService.get_typed_value_safe(
        SKILL_MAX_CONTENT_LENGTH_CONFIG_KEY, int, default=DEFAULT_CONTENT_LENGTH
    )
    # bool is a subclass of int; a bool-valued config entry (True=1, False=0) is
    # always a type misconfiguration and must not silently become the effective limit.
    if isinstance(result, bool) or result < MIN_CONTENT_LENGTH:
        return DEFAULT_CONTENT_LENGTH
    return result


def _enforce_content_length(value: str | None) -> str | None:
    """Validate content against the effective (configurable) maximum length.

    Only enforced when a value is provided, so partial updates that omit
    ``content`` are never blocked and pre-existing oversized skills stay usable.
    """
    if value is None:
        return value
    limit = get_skill_max_content_length()
    if len(value) > limit:
        raise ValueError(f"Skill content must not exceed {limit} characters (was {len(value)}).")
    return value


class SkillCompanionFileMetadata(BaseModel):
    """Companion file metadata exposed by the API and agent tools."""

    path: str = Field(description="Relative file path inside the skill bundle")
    mime_type: str = Field(default="text/plain", description="Detected MIME type")
    encoding: str = Field(default="text", description="Stored payload encoding: text or base64")
    size_bytes: int = Field(default=0, description="Stored file size in bytes")


class SkillCompanionFileRef(SkillCompanionFileMetadata):
    """Companion file metadata plus where its bytes live; server-side only, never exposed by the API."""

    storage_key: str | None = Field(default=None, description="Blob key; None for legacy inline files")
    checksum: str = Field(default="", description="sha-256 of the content when known")


class SkillCompanionFileResponse(SkillCompanionFileMetadata):
    """Companion file content response."""

    content: str = Field(description="Stored companion file payload")


class SkillCompanionFilePayload(SkillCompanionFileResponse):
    """Companion file payload accepted by create/update requests and bundle preview responses."""


# =============================================================================
# Request Models
# =============================================================================


class SkillCreateRequest(BaseModel):
    """Request model for creating a skill"""

    name: str = Field(
        description="Unique skill identifier (kebab-case)",
        min_length=3,
        max_length=MAX_SKILL_NAME_LENGTH,
    )
    description: str = Field(
        description="Brief description of when to use this skill",
        min_length=10,
        max_length=1000,
    )
    content: str = Field(
        description="Markdown content (skill instructions)",
        min_length=MIN_CONTENT_LENGTH,
    )
    project: str = Field(description="Project this skill belongs to")
    visibility: SkillVisibility = Field(
        default=SkillVisibility.PRIVATE,
        description="Access visibility level",
    )
    categories: list[SkillCategory] = Field(
        default_factory=list,
        description="Categories for categorization (max 3)",
    )
    toolkits: list[ToolKitDetails] = Field(
        default_factory=list,
        description="Optional list of tools required for this skill to execute correctly",
    )
    mcp_servers: list[MCPServerDetails] = Field(
        default_factory=list,
        description="Optional list of MCP servers required for this skill to execute correctly",
    )
    companion_files: list[SkillCompanionFilePayload] = Field(
        default_factory=list,
        description="Optional bundled files stored alongside the main skill instructions",
    )

    enabled_builtin_subagents: list[BuiltinSubagent] = Field(
        default_factory=list,
        description=(
            "Optional list of builtin subagents to enable when this skill is attached to an assistant. "
            "Merged into the assistant's enabled builtin subagents at runtime (deduped)."
        ),
    )

    @field_validator("name")
    @classmethod
    def validate_name_format(cls, v: str) -> str:
        """Validate name is kebab-case"""
        import re

        if not re.match(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$", v):
            raise ValueError(
                "Name must be kebab-case (lowercase letters, numbers, and hyphens). "
                "Must start and end with a letter or number."
            )
        return v

    @field_validator("content")
    @classmethod
    def validate_content_length(cls, v: str) -> str:
        """Validate content against the configurable maximum length."""
        # content is a required str on SkillCreateRequest (no default), so v is never None here
        # and the helper's None branch is unreachable. Narrow the return so mypy --strict is happy.
        result = _enforce_content_length(v)
        assert result is not None
        return result

    @field_validator("categories")
    @classmethod
    def validate_categories_count(cls, v: list[SkillCategory]) -> list[SkillCategory]:
        """Validate maximum 3 categories"""
        if len(v) > MAX_CATEGORIES_PER_SKILL:
            raise ValueError(MAX_CATEGORIES_ERROR_MSG)
        return v

    @field_validator("enabled_builtin_subagents")
    @classmethod
    def validate_enabled_builtin_subagents_unique(cls, v: list[BuiltinSubagent]) -> list[BuiltinSubagent]:
        return dedupe_preserve_order(v or [], key=lambda item: item.value)


class SkillUpdateRequest(BaseModel):
    """Request model for updating a skill"""

    name: str | None = Field(default=None, min_length=3, max_length=MAX_SKILL_NAME_LENGTH)
    description: str | None = Field(default=None, min_length=10, max_length=1000)
    content: str | None = Field(default=None, min_length=MIN_CONTENT_LENGTH)
    project: str | None = Field(default=None, description="Project this skill belongs to")
    visibility: SkillVisibility | None = None
    categories: list[SkillCategory] | None = None
    toolkits: list[ToolKitDetails] | None = Field(
        default=None,
        description="Optional list of tools required for this skill to execute correctly",
    )
    mcp_servers: list[MCPServerDetails] | None = Field(
        default=None,
        description="Optional list of MCP servers required for this skill to execute correctly",
    )
    companion_files: list[SkillCompanionFilePayload] | None = Field(
        default=None,
        description="Optional replacement set of bundled files stored alongside the skill",
    )

    enabled_builtin_subagents: list[BuiltinSubagent] | None = Field(
        default=None,
        description=(
            "Optional list of builtin subagents to enable when this skill is attached to an assistant. "
            "Merged into the assistant's enabled builtin subagents at runtime (deduped)."
        ),
    )

    @field_validator("name")
    @classmethod
    def validate_name_format(cls, v: str | None) -> str | None:
        """Validate name is kebab-case if provided"""
        if v is None:
            return v
        import re

        if not re.match(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$", v):
            raise ValueError(
                "Name must be kebab-case (lowercase letters, numbers, and hyphens). "
                "Must start and end with a letter or number."
            )
        return v

    @field_validator("content")
    @classmethod
    def validate_content_length(cls, v: str | None) -> str | None:
        """Validate content against the configurable maximum length (only when provided)."""
        return _enforce_content_length(v)

    @field_validator("enabled_builtin_subagents")
    @classmethod
    def validate_enabled_builtin_subagents_unique(cls, v: list[BuiltinSubagent] | None) -> list[BuiltinSubagent] | None:
        if v is None:
            return None
        return dedupe_preserve_order(v or [], key=lambda item: item.value)

    @field_validator("categories")
    @classmethod
    def validate_categories_count(cls, v: list[SkillCategory] | None) -> list[SkillCategory] | None:
        """Validate maximum 3 categories if provided"""
        if v is not None and len(v) > MAX_CATEGORIES_PER_SKILL:
            raise ValueError(MAX_CATEGORIES_ERROR_MSG)
        return v


class SkillImportRequest(BaseModel):
    """Request model for importing skill from .md file"""

    file_content: str = Field(description="Base64-encoded .md file content")
    filename: str
    project: str = Field(description="Project to import skill into")
    visibility: SkillVisibility = SkillVisibility.PRIVATE


class SkillBundlePreviewResponse(BaseModel):
    """Response returned when a skill bundle zip is unpacked for UI preview."""

    name: str = Field(description="Parsed skill name from SKILL.md frontmatter")
    description: str = Field(description="Parsed skill description from SKILL.md frontmatter")
    content: str = Field(description="Main skill instructions extracted from SKILL.md")
    companion_files: list[SkillCompanionFilePayload] = Field(
        default_factory=list,
        description="Bundled files extracted from the uploaded skill archive",
    )
    bundle_warning: str | None = Field(
        default=None,
        description="Advisory naming the files an assistant workspace would not receive, when any would be skipped",
    )


class SkillAttachRequest(BaseModel):
    """Request model for attaching a skill to an assistant"""

    skill_id: str = Field(description="ID of the skill to attach")


class SkillBulkAttachRequest(BaseModel):
    """Request model for attaching a skill to multiple assistants"""

    assistant_ids: list[str] = Field(description="List of assistant IDs to attach skill to", min_length=1)


class PublishToMarketplaceRequest(BaseModel):
    """Request model for publishing a skill to marketplace"""

    categories: list[SkillCategory] | None = Field(
        default=None,
        description="Optional categories to update when publishing",
    )

    @field_validator("categories")
    @classmethod
    def validate_categories_count(cls, v: list[SkillCategory] | None) -> list[SkillCategory] | None:
        """Validate maximum 3 categories if provided"""
        if v is not None and len(v) > MAX_CATEGORIES_PER_SKILL:
            raise ValueError(MAX_CATEGORIES_ERROR_MSG)
        return v


class SkillInstructionsGenerateRequest(BaseModel):
    """Request model for generating skill instructions with AI"""

    description: str | None = Field(
        default=None,
        description="User description/instructions (can be empty for automatic quality review in refine mode)",
        max_length=10000,
    )

    existing_instructions: str | None = Field(
        default=None,
        description="Existing instructions to refine/improve (if provided, triggers refine mode)",
    )

    skill_name: str | None = Field(
        default=None,
        description="Optional skill name for context",
        max_length=MAX_SKILL_NAME_LENGTH,
    )

    llm_model: str | None = Field(
        default=None,
        description="Optional LLM model to use (defaults to system default)",
    )

    @field_validator("description")
    @classmethod
    def validate_description_length(cls, v: str | None) -> str | None:
        """Validate description length with custom error message"""
        if v is not None and len(v) > 10000:
            raise ValueError("Prompt must not exceed 10000 characters")
        return v

    # CR-002: no field_validator on existing_instructions.
    # The generate/refine endpoint reads existing skill content back from storage; enforcing the
    # current effective limit here strands users whose skills exceed a newly-lowered limit — the
    # exact case where AI-assisted trimming is most useful. Length gating is a write-path concern
    # and lives on SkillCreateRequest.content / SkillUpdateRequest.content; the service layer may
    # add generate-time budgeting separately. Mirrors CR-005 (no validator on the response model).


class SkillInstructionsGenerateResponse(BaseModel):
    """Response model for generated skill instructions"""

    instructions: str = Field(
        ...,
        description="Generated skill instructions in Anthropic Claude-compatible format",
    )

    metadata: dict = Field(
        default_factory=dict,
        description="Additional metadata about generation (model used, tokens, etc.)",
    )


# =============================================================================
# Response Models
# =============================================================================


class SkillCategoryResponse(BaseModel):
    """Category response model"""

    value: str
    label: str


class SkillConfigResponse(BaseModel):
    """Response model exposing the effective skill content-length and bundle-seed limits."""

    max_content_length: int
    min_content_length: int
    bundle_seed_max_file_count: int
    bundle_seed_max_file_size_bytes: int
    bundle_seed_max_total_size_bytes: int


class SkillBasicInfo(BaseModel):
    """Basic skill information for assistant responses"""

    id: str
    name: str
    description: str


class SkillListResponse(BaseModel):
    """Response model for skill list item"""

    id: str
    name: str
    description: str
    project: str
    visibility: SkillVisibility
    created_by: CreatedByUser | None = None
    categories: list[SkillCategory]
    created_date: datetime = Field(serialization_alias="createdDate")
    updated_date: datetime | None = Field(default=None, serialization_alias="updatedDate")
    is_attached: bool = Field(default=False)
    assistants_count: int = Field(default=0)
    user_abilities: list[str] = Field(default_factory=list)  # ["read", "write", "delete"]
    unique_likes_count: int = Field(default=0)
    unique_dislikes_count: int = Field(default=0)


class SkillDetailResponse(BaseModel):
    """Response model for skill details"""

    id: str
    name: str
    description: str
    content: str
    project: str
    display_name: str | None = None
    visibility: SkillVisibility
    created_by: CreatedByUser | None = None
    categories: list[SkillCategory]
    created_date: datetime = Field(serialization_alias="createdDate")
    updated_date: datetime | None = Field(default=None, serialization_alias="updatedDate")
    assistants_count: int = Field(default=0)
    user_abilities: list[str] = Field(default_factory=list)  # ["read", "write", "delete"]
    unique_likes_count: int = Field(default=0)
    unique_dislikes_count: int = Field(default=0)
    toolkits: list[ToolKitDetails] = Field(default_factory=list)
    mcp_servers: list[MCPServerDetails] = Field(default_factory=list)
    companion_files: list[SkillCompanionFileMetadata] = Field(default_factory=list)
    enabled_builtin_subagents: list[BuiltinSubagent] = Field(default_factory=list)
    bundle_warning: str | None = Field(
        default=None,
        description="Advisory warning when the bundle exceeds workspace-seed ceilings.",
    )


class SkillListPaginatedResponse(BaseModel):
    """Paginated response for skill list"""

    skills: list[SkillListResponse]
    page: int
    per_page: int = Field(serialization_alias="perPage")
    total: int
    pages: int


# =============================================================================
# Database Models
# =============================================================================


class SkillBase(CommonBaseModel, Owned):
    """Base model for Skill"""

    id: str = SQLField(default_factory=lambda: str(uuid4()), primary_key=True)
    name: str = SQLField(index=True, max_length=MAX_SKILL_NAME_LENGTH)
    description: str = SQLField(max_length=1000)
    content: str  # Markdown content

    # Project and visibility
    project: str = SQLField(default=DEMO_PROJECT, index=True)
    visibility: SkillVisibility = SQLField(
        default=SkillVisibility.PRIVATE,
        index=True,
    )

    # Author information
    created_by: CreatedByUser | None = SQLField(default=None, sa_column=Column(PydanticType(CreatedByUser)))

    # Categories as enum array
    categories: list[str] = SQLField(default_factory=list, sa_column=Column(JSONB))

    # Required tools for this skill (optional)
    toolkits: list[ToolKitDetails] = SQLField(
        default_factory=list,
        sa_column=Column(PydanticListType(ToolKitDetails), nullable=False, server_default="[]"),
    )

    # Optional bundled files for the skill (references, assets)
    companion_files: list[dict] = SQLField(
        default_factory=list,
        sa_column=Column(JSONB, nullable=False, server_default="[]"),
    )

    enabled_builtin_subagents: list[BuiltinSubagent] = SQLField(
        default_factory=list,
        sa_column=Column(JSONB, nullable=False, server_default="[]"),
    )

    # Reaction counts
    unique_likes_count: int = SQLField(default=0, index=False)
    unique_dislikes_count: int = SQLField(default=0, index=False)

    # Timestamps
    created_date: datetime = SQLField(default_factory=lambda: datetime.now(UTC))
    updated_date: datetime | None = SQLField(default=None)

    __table_args__ = (
        Index("uix_skill_name_author_project", "name", text("(created_by->>'id')"), "project", unique=True),
        Index("ix_skill_name", "name"),
        Index("ix_skill_visibility", "visibility"),
        Index("ix_skill_created_by_id", text("(created_by->>'id')")),
        Index("ix_skill_created_by_name", text("(created_by->>'name') gin_trgm_ops"), postgresql_using="gin"),
        Index("ix_skill_project", "project"),
        Index("ix_skill_categories", "categories", postgresql_using="gin"),
    )

    def is_owned_by(self, user: User) -> bool:
        """Check if skill is owned by user"""
        if not self.created_by:
            return False
        return self.created_by.id == user.id

    def is_managed_by(self, user: User) -> bool:
        """Check if user is manager of skill's project"""
        return self.project in user.admin_project_names

    def is_shared_with(self, user: User) -> bool:
        """
        Check if skill is shared with user based on visibility.

        - PUBLIC: Shared with everyone
        - PROJECT: Shared with project members
        - PRIVATE: Not shared (only owner access)
        """
        if self.visibility == SkillVisibility.PUBLIC:
            return True

        if self.visibility == SkillVisibility.PROJECT:
            return self.project in user.project_names

        # PRIVATE visibility - not shared
        return False


class Skill(BaseModelWithSQLSupport, SkillBase, McpRowsMixin, table=True):
    """SQLModel version of Skill for PostgreSQL storage"""

    __tablename__ = "skills"

    # Same property as McpRowsMixin, re-declared only to give the API schema a typed list.
    @computed_field(return_type=list[MCPServerDetails])
    @property
    def mcp_servers(self) -> list[MCPServerDetails]:
        return self._read_mcp_servers()

    @mcp_servers.setter
    def mcp_servers(self, entries: list[MCPServerDetails] | list[dict] | None) -> None:
        self._write_mcp_servers(entries)

    @computed_field(return_type=Optional[str])
    @property
    def display_name(self) -> Optional[str]:
        """Transient display_name field - not stored in database, populated at fetch time"""
        return getattr(self, '_display_name', None)

    @display_name.setter
    def display_name(self, value: Optional[str]):
        self._display_name = value

    @classmethod
    def get_by_id(cls, id_: str) -> "Skill":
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

        skill, display_name = result
        skill.display_name = display_name
        return skill

    def to_list_response(
        self,
        is_attached: bool = False,
        assistants_count: int = 0,
        user_abilities: list[str] | None = None,
    ) -> SkillListResponse:
        """Convert to list response model"""
        return SkillListResponse(
            id=self.id,
            name=self.name,
            description=self.description,
            project=self.project,
            visibility=self.visibility,
            created_by=self.created_by,
            categories=[SkillCategory(c) for c in self.categories if c in [e.value for e in SkillCategory]],
            created_date=self.created_date,
            updated_date=self.updated_date,
            is_attached=is_attached,
            assistants_count=assistants_count,
            user_abilities=user_abilities or [],
            unique_likes_count=self.unique_likes_count or 0,
            unique_dislikes_count=self.unique_dislikes_count or 0,
        )

    def to_detail_response(
        self,
        assistants_count: int = 0,
        user_abilities: list[str] | None = None,
        bundle_warning: str | None = None,
    ) -> SkillDetailResponse:
        """Convert to detail response model; the caller supplies the policy-derived ``bundle_warning``."""
        from codemie.service.assistant.mcp_secrets import mask_mcp_servers

        return SkillDetailResponse(
            id=self.id,
            name=self.name,
            description=self.description,
            content=self.content,
            project=self.project,
            display_name=self.display_name,
            visibility=self.visibility,
            created_by=self.created_by,
            categories=[SkillCategory(c) for c in self.categories if c in [e.value for e in SkillCategory]],
            created_date=self.created_date,
            updated_date=self.updated_date,
            assistants_count=assistants_count,
            user_abilities=user_abilities or [],
            unique_likes_count=self.unique_likes_count or 0,
            unique_dislikes_count=self.unique_dislikes_count or 0,
            toolkits=self.toolkits or [],
            mcp_servers=mask_mcp_servers(self.mcp_servers) or [],
            companion_files=self.get_companion_file_metadata(),
            enabled_builtin_subagents=self.enabled_builtin_subagents or [],
            bundle_warning=bundle_warning,
        )

    def get_companion_file_metadata(self) -> list[SkillCompanionFileMetadata]:
        """Return companion file metadata without embedding payload content."""
        companion_files: list[SkillCompanionFileMetadata] = []
        for file_data in self.companion_files or []:
            metadata = {key: value for key, value in file_data.items() if key != "content"}
            companion_files.append(SkillCompanionFileMetadata.model_validate(metadata))
        return companion_files

    def get_companion_file_refs(self) -> list[SkillCompanionFileRef]:
        """Return companion file metadata with blob keys, for server-side use such as workspace seeding."""
        return [
            SkillCompanionFileRef.model_validate({key: value for key, value in file_data.items() if key != "content"})
            for file_data in self.companion_files or []
        ]

    def to_basic_info(self) -> SkillBasicInfo:
        """Convert to basic info response model (for assistant responses)"""
        return SkillBasicInfo(
            id=self.id,
            name=self.name,
            description=self.description,
        )


attach_mcp_rows(Skill, SkillMcpServer, on_flush=apply_delete_rule)
