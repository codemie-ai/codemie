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

import secrets
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from collections.abc import Iterable, Iterator, Sequence
from typing import Any, Literal, Optional, List, ClassVar, Dict
from typing_extensions import Annotated
from uuid import uuid4

from codemie.clients.elasticsearch import ElasticSearchClient
from fastapi import UploadFile
from fastapi.exceptions import RequestValidationError
from pydantic import computed_field, model_validator, BaseModel, Field, field_validator, StringConstraints

from codemie.configs import logger, config
from codemie.core.ability import Ability, Owned, Action
from codemie.core.models import CreatedByUser, GitRepo, KnowledgeBase, TokensUsage, sanitize_es_index_name
from codemie.datasource.datasources_config import CONFLUENCE_CONFIG, FILE_CONFIG, STORAGE_CONFIG
from codemie.core.utils import get_file_extension, format_file_size
from codemie.rest_api.models.base import BaseModelWithSQLSupport, PydanticType
from codemie.rest_api.models.guardrail import GuardrailAssignmentItem, GuardrailEntity
from codemie.rest_api.security.user import User
from codemie.service.constants import FullDatasourceTypes
from codemie.service.llm_service.llm_service import llm_service
from sqlmodel import Field as SQLField, Session, select, Column, and_, or_, Index, text as sqltext
from sqlalchemy import ColumnElement, case, func, type_coerce
from sqlalchemy import update as sa_update
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.orm.attributes import flag_modified

from codemie.service.guardrail.guardrail_service import GuardrailService
from codemie.service.settings.scheduler_settings_service import (
    SchedulerSettingsService,
    validate_cron_expression,
    validate_timezone_string,
)


class SearchFields(str, Enum):
    PROJECT_NAME = "project_name.keyword"
    REPO_NAME = "repo_name.keyword"
    CREATED_BY_ID = "created_by.id.keyword"
    CREATED_BY_USER_ID = "created_by.user_id.keyword"
    PROJECT_SPACE_VISIBLE = "project_space_visible"


class SortOrder(str, Enum):
    ASC = "asc"
    DESC = "desc"


class SortKey(str, Enum):
    DATE = "date"
    UPDATE_DATE = "update_date"


class IndexInfoStatus(str, Enum):
    COMPLETED = "completed"
    IN_PROGRESS = "in_progress"
    FAILED = "failed"
    QUEUED = "queued"


class IndexInfoType(str, Enum):
    KB_BEDROCK = "knowledge_base_bedrock"


class LifecycleState(str, Enum):
    ACTIVE = "ACTIVE"
    STALE = "STALE"
    ARCHIVED = "ARCHIVED"


class IndexTypeByContextTypeMapping(Enum):
    CODE = ("code", "summary", "chunk-summary", "svn")
    KNOWLEDGE_BASE = (
        "knowledge_base_bedrock",
        "knowledge_base_confluence",
        "knowledge_base_jira",
        "knowledge_base_xray",
        "knowledge_base_azure_devops_wiki",
        "knowledge_base_azure_devops_work_item",
        "knowledge_base_xwiki",
        "knowledge_base_sharepoint",
        "knowledge_base_file",
        "llm_routing_google",
        "knowledge_base_git_faq",
        "platform_marketplace_assistant",
    )
    PROVIDER = ("provider",)


class IndexDeletedException(Exception): ...


class StaleRunException(Exception):
    """Raised when a guarded write or `ensure_current_run()` finds the row's persisted
    run_token no longer matches the token this instance is bound to -- a newer job has
    rotated it, so this (older) job must stop touching the row."""


class GuardrailBlockedException(Exception): ...


class IncompatibleIndexTypeException(Exception): ...


class CronExpressionValidatorMixin:
    """Mixin to add cron_expression and optional timezone validation to request models."""

    timezone: Optional[str] = None

    @model_validator(mode='after')
    def validate_cron_expression_field(self):
        if 'cron_expression' in self.model_fields_set:
            validate_cron_expression(self.cron_expression)
        if 'timezone' in self.model_fields_set:
            validate_timezone_string(self.timezone)
        return self


class ConfluenceIndexInfo(BaseModel):
    cql: str
    include_restricted_content: Optional[bool] = False
    include_archived_content: Optional[bool] = False
    include_attachments: Optional[bool] = False
    include_comments: Optional[bool] = False
    keep_markdown_format: Optional[bool] = False
    keep_newlines: Optional[bool] = False
    max_pages: Optional[int] = CONFLUENCE_CONFIG.loader_max_pages
    pages_per_request: Optional[int] = CONFLUENCE_CONFIG.loader_pages_per_request


class JiraIndexInfo(BaseModel):
    jql: str
    custom_fields: list[str] | None = None


class JiraFieldInfo(BaseModel):
    """A Jira field available for custom-field indexing."""

    id: str
    name: str
    custom: bool = False
    type: str | None = None


class XrayIndexInfo(BaseModel):
    jql: str


class ElasticsearchStatsResponse(BaseModel):
    """Response model for Elasticsearch index statistics."""

    index_name: str = Field(..., description="Name of the index in Elasticsearch")
    size_in_bytes: int = Field(..., ge=0, description="Size of the index in bytes")


class AzureDevOpsWikiIndexInfo(BaseModel):
    wiki_query: str  # Query to filter wiki pages (e.g., path filter or page title filter)
    wiki_name: Optional[str] = None  # Optional: specific wiki name to filter


class AzureDevOpsWorkItemIndexInfo(BaseModel):
    wiql_query: str = ""


class XWikiIndexInfo(BaseModel):
    space: str  # dotted space id as shown in the URL: "KB", or "KB.Onboarding" for a subtree
    wiki: str = "xwiki"  # wiki id; part of every REST path, non-default only on subwiki farms


_HTTPS_SCHEME = "https://"
_SITE_URL_SCHEME_ERROR = "site_url must start with https://"


class SharePointIndexInfo(BaseModel):
    site_url: str  # e.g., https://tenant.sharepoint.com/sites/sitename
    include_pages: Optional[bool] = True
    include_documents: Optional[bool] = True
    include_lists: Optional[bool] = True
    max_file_size_mb: Optional[int] = Field(default=50, gt=0, le=500)
    files_filter: Optional[str] = ""  # Gitignore-style extension/name filter for documents
    auth_type: Literal["integration", "oauth_codemie", "oauth_custom"] = "integration"
    oauth_client_id: Optional[str] = None  # Azure app client ID for oauth_custom
    oauth_tenant_id: Optional[str] = None  # Azure AD tenant ID for single-tenant custom apps
    # Data source is bound to a read-only token scope. Absent in stored rows (created before the flag) means False:
    # full access, exactly as before. Every create path stores an explicit value.
    read_only: bool = False
    # True only once an OAuth token passed the read-only scope check at create or reindex. Absent means unverified.
    read_only_verified: bool = False
    # OAuth token fields — populated at indexing start for watchdog resume support
    access_token: str = ""  # Stored only for oauth_codemie / oauth_custom auth types
    expires_at: int = 0  # Unix timestamp; 0 means unknown / not set

    @field_validator("site_url")
    @classmethod
    def validate_site_url(cls, v: str) -> str:
        if not v.startswith(_HTTPS_SCHEME):
            raise ValueError(_SITE_URL_SCHEME_ERROR)
        return v


def sharepoint_read_only_fields(sharepoint: "SharePointIndexInfo") -> dict[str, bool]:
    """Derived response fields for a SharePoint source, shared by the list and the details responses.

    Enforced only when an OAuth token passed the scope check (read_only_verified); legacy rows never did, and
    integration auth is declared, not enforced.
    """
    return {
        "read_only": sharepoint.read_only,
        "read_only_enforced": (
            sharepoint.auth_type in ("oauth_codemie", "oauth_custom")
            and sharepoint.read_only
            and sharepoint.read_only_verified
        ),
    }


class IndexListItem(BaseModel):
    id: str
    project_name: str
    display_name: Optional[str] = None
    repo_name: str
    index_type: str
    created_by: Optional[Dict] = None
    project_space_visible: bool = True
    link: Optional[str] = None
    date: Optional[datetime] = None
    update_date: Optional[datetime] = None
    setting_id: Optional[str] = None

    text: str = ""
    full_name: str = ""

    current_state: int = 0
    complete_state: int = 0
    current__chunks_state: Optional[int] = 0
    error: bool = False
    completed: bool = False
    is_fetching: Optional[bool] = False
    is_queued: bool = False

    user_abilities: Optional[List[Action]] = []

    jira: Optional[JiraIndexInfo] = None
    xray: Optional[XrayIndexInfo] = None
    sharepoint: Optional[SharePointIndexInfo] = None
    aice_datasource_id: Optional[str] = None
    cron_expression: Optional[str] = None
    # Derived from `sharepoint` (never stored): the flag, and whether the token scope enforces it.
    # Only OAuth auth binds the flag to the token; integration auth is declared, not enforced.
    read_only: Optional[bool] = None
    read_only_enforced: bool = False

    @model_validator(mode="after")
    def _derive_sharepoint_read_only(self) -> "IndexListItem":
        if self.sharepoint is not None:
            fields = sharepoint_read_only_fields(self.sharepoint)
            self.read_only = fields["read_only"]
            self.read_only_enforced = fields["read_only_enforced"]
        return self


class IndexInfoProviderFields(BaseModel):
    """Store provider fields for IndexInfo object"""

    provider_id: str
    toolkit_id: str

    base_params: Optional[Dict] = Field(default_factory=dict)
    create_params: Optional[Dict] = Field(default_factory=dict)

    otp: Optional[str] = None

    @staticmethod
    def otp_matches(stored: str | None, received: str | None) -> bool:
        if not stored or not received:
            return False
        return secrets.compare_digest(stored.encode("utf-8"), received.encode("utf-8"))


RESPONSE_WITHHELD_FIELDS: dict[str, set[str]] = {
    "sharepoint": {"access_token", "expires_at"},
    "provider_fields": {"otp"},
}


class BedrockKnowledgeBaseData(BaseModel):
    bedrock_knowledge_base_id: str
    bedrock_name: str
    bedrock_model_arn: Optional[str] = None
    bedrock_kendra_index_arn: Optional[str] = None
    bedrock_status: str
    bedrock_type: str
    bedrock_created_at: datetime
    bedrock_updated_at: Optional[datetime] = None
    bedrock_storage_type: Optional[str] = None
    bedrock_aws_settings_id: str


@dataclass
class ProgressUpdate:
    """Parameter object for IndexInfo.update_progress() to avoid long parameter lists."""

    current_state: Optional[int] = None
    complete_state: Optional[int] = None
    completed: Optional[bool] = None
    error: Optional[bool] = None
    is_fetching: Optional[bool] = None
    is_queued: Optional[bool] = None
    current__chunks_state: Optional[int] = None
    processing_info: Optional[dict] = None
    processed_files: Optional[list] = None
    uploaded_files: Optional[list] = None
    text: Optional[str] = None
    last_reindex_triggered_at: Optional[datetime] = None
    tokens_usage: Optional[dict] = None
    lifecycle_state: Optional["LifecycleState"] = None
    clear_marked_stale_at: bool = False
    fetch_started_at: datetime | None = None


def _error_columns(text: str) -> dict[str, object]:
    """Columns written when a run ends in error: shared by `set_error` and
    `IndexInfo.rotate_run_token`'s `error_text` mode (Task 7 reuses this set)."""
    return {"error": True, "text": text, "is_fetching": False, "is_queued": False}


class IndexInfo(BaseModelWithSQLSupport, Owned, table=True):
    """
    A base class for both Code and KnowledgeBase index types
    """

    __tablename__ = "index_info"
    project_name: str = SQLField(index=True)
    description: str = SQLField(max_length=500, default="")

    repo_name: str
    index_type: str
    prompt: Optional[str] = None
    embeddings_model: Optional[str] = None
    summarization_model: Optional[str] = None
    current_state: int = 0
    complete_state: int = 0
    current__chunks_state: Optional[int] = 0
    processed_files: Optional[List] = SQLField(default_factory=list, sa_column=Column(MutableList.as_mutable(JSONB())))
    uploaded_files: Optional[List] = SQLField(default_factory=list, sa_column=Column(MutableList.as_mutable(JSONB())))
    error: bool = SQLField(default=False, index=True)
    completed: bool = SQLField(default=False, index=True)
    text: str = ""
    full_name: str = ""
    created_by: Optional[CreatedByUser] = SQLField(default=None, sa_column=Column(PydanticType(CreatedByUser)))
    updated_by: Optional[CreatedByUser] = SQLField(default=None, sa_column=Column(PydanticType(CreatedByUser)))
    project_space_visible: bool = True
    docs_generation: bool = False
    branch: Optional[str] = None
    link: Optional[str] = None
    files_filter: Optional[str] = SQLField(default="")
    google_doc_link: str = ""
    user_abilities: Optional[List[Action]] = SQLField(default=None, sa_column=Column(JSONB))
    confluence: Optional[ConfluenceIndexInfo] = SQLField(
        default=None, sa_column=Column(PydanticType(ConfluenceIndexInfo))
    )
    jira: Optional[JiraIndexInfo] = SQLField(default=None, sa_column=Column(PydanticType(JiraIndexInfo)))
    xray: Optional[XrayIndexInfo] = SQLField(default=None, sa_column=Column(PydanticType(XrayIndexInfo)))
    azure_devops_wiki: Optional[AzureDevOpsWikiIndexInfo] = SQLField(
        default=None, sa_column=Column(PydanticType(AzureDevOpsWikiIndexInfo))
    )
    azure_devops_work_item: Optional[AzureDevOpsWorkItemIndexInfo] = SQLField(
        default=None, sa_column=Column(PydanticType(AzureDevOpsWorkItemIndexInfo))
    )
    xwiki: Optional[XWikiIndexInfo] = SQLField(default=None, sa_column=Column(PydanticType(XWikiIndexInfo)))
    sharepoint: Optional[SharePointIndexInfo] = SQLField(
        default=None, sa_column=Column(PydanticType(SharePointIndexInfo))
    )
    is_fetching: Optional[bool] = False
    is_queued: bool = SQLField(default=False)
    run_token: str | None = SQLField(
        default=None,
        exclude=True,
        nullable=True,
        description="Opaque token of the job currently allowed to write fetch/progress state for this row",
    )
    fetch_started_at: datetime | None = SQLField(
        default=None,
        exclude=True,
        nullable=True,
        description="When the current fetch run started; used to detect a stuck fetch",
    )
    last_reindex_triggered_at: Optional[datetime] = SQLField(default=None, nullable=True)
    setting_id: Optional[str] = None
    vcs_type: str = SQLField(default="git")
    tokens_usage: Optional[TokensUsage] = SQLField(default=None, sa_column=Column(PydanticType(TokensUsage)))
    processing_info: Optional[Dict] = SQLField(default_factory=dict, sa_column=Column(JSONB))
    provider_fields: Optional[IndexInfoProviderFields] = SQLField(
        default=None, sa_column=Column(PydanticType(IndexInfoProviderFields))
    )
    bedrock: Optional[BedrockKnowledgeBaseData] = SQLField(
        default=None, sa_column=Column(PydanticType(BedrockKnowledgeBaseData))
    )
    uses_legacy_es_naming: bool = SQLField(
        default=False,
        description=(
            "If True, uses legacy ES index naming (repo_name only) "
            "for backward compatibility with pre-EPMCDME-10809 datasources"
        ),
    )
    lifecycle_state: str = SQLField(
        default=LifecycleState.ACTIVE,
        sa_column=Column(
            SAEnum(LifecycleState, native_enum=True, name="lifecyclestate"),
            nullable=False,
            default=LifecycleState.ACTIVE,
            index=True,
        ),
        description=(
            "Lifecycle state of the datasource: "
            "'active' (default, in use), "
            "'stale' (unused beyond threshold), "
            "'archived' (marked for deletion)"
        ),
    )
    marked_stale_at: Optional[datetime] = SQLField(
        default=None,
        index=True,
        description="Timestamp when datasource was marked as stale (for traceability and reporting)",
    )
    # Custom PostgreSQL indexes

    __table_args__ = (
        Index(
            'ix_index_info_repo_name', "repo_name", postgresql_using='gin', postgresql_ops={"repo_name": "gin_trgm_ops"}
        ),
        Index(
            'ix_index_info_index_type',
            "index_type",
            postgresql_using='gin',
            postgresql_ops={"index_type": "gin_trgm_ops"},
        ),
        Index('ix_index_info_created_by_id', sqltext("(created_by->>'id')")),
        Index('ix_index_info_created_by_name', sqltext("(created_by->>'name') gin_trgm_ops"), postgresql_using='gin'),
        Index('ix_index_info_date', 'date'),
        Index('ix_index_info_update_date', 'update_date'),
        Index(
            'ix_index_info_bedrock_aws_settings_id',
            sqltext("(bedrock->>'bedrock_aws_settings_id')"),
            postgresql_using='btree',
        ),
        Index(
            'uq_index_info_bedrock_settings_knowledge_base_unique',
            sqltext("(bedrock->>'bedrock_aws_settings_id')"),
            sqltext("(bedrock->>'bedrock_knowledge_base_id')"),
            unique=True,
            postgresql_where=sqltext(
                "(bedrock->>'bedrock_aws_settings_id') IS NOT NULL AND "
                "(bedrock->>'bedrock_knowledge_base_id') IS NOT NULL"
            ),
        ),
        Index('ix_index_info_provider_fields_provider_id', sqltext("(provider_fields->>'provider_id')")),
    )

    @field_validator("link")
    def trim_link(cls, link_value: Optional[str]) -> Optional[str]:
        return link_value.strip() if link_value else link_value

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

    @computed_field(return_type=Optional[datetime])
    @property
    def last_reindex_date(self) -> Optional[datetime]:
        """
        Transient snapshot of the stateful update_date from database before it gets modified.

        This captures the persisted update_date timestamp right before update_index()
        overwrites it with the current time, allowing incremental reindex to query
        changes that occurred since the last successful reindex.

        Unlike update_date (which is stateful and stored in DB), this field is:
        - Not persisted to database
        - Only populated at runtime during update_index()
        - Cleared after the request completes
        """
        return getattr(self, '_last_reindex_date', None)

    @last_reindex_date.setter
    def last_reindex_date(self, value: Optional[datetime]):
        self._last_reindex_date = value

    @property
    def repo_type(self) -> Literal["git", "svn"]:
        return self.vcs_type

    def bind_job_token(self, token: str | None) -> None:
        """Bind the run token this in-memory instance's guarded writers must match to persist.

        Set with `object.__setattr__` rather than a `PrivateAttr` default: pydantic private
        attributes live in `__pydantic_private__`, which is `None` (not a dict) on instances
        SQLAlchemy hydrates from the database, so indexing into it raises. Guarded writers read
        the bound token with `getattr(self, "_job_token", None)`, so an instance that was never
        bound guards with `None` -- NULL-safe for tokenless rows, but it drops a write to a row
        that already carries a token as stale.
        """
        object.__setattr__(self, "_job_token", token)

    def ensure_current_run(self) -> None:
        """Verify this instance's bound run token still matches the persisted row.

        A no-op when unbound (`bind_job_token` was never called): tokenless callers and shared
        paths exercised with a bare `MagicMock()` index must not be guarded. The name avoids an
        `assert`-prefixed name on purpose -- `MagicMock` raises `AttributeError` for those,
        treating them as a likely typo on an unconfigured mock.

        Raises:
            IndexDeletedException: the row no longer exists.
            StaleRunException: a newer job has rotated the row's run_token.
        """
        token = getattr(self, "_job_token", None)
        if token is None:
            return
        with Session(self.get_engine()) as session:
            row = session.get(type(self), self.id)
        if row is None:
            raise IndexDeletedException(f"Index {self.id} was deleted")
        if row.run_token != token:
            raise StaleRunException(f"Index {self.id} run token no longer current")

    def _raise_for_missed_write(self) -> None:
        """Called when a guarded UPDATE affects 0 rows.

        Distinguishes "row deleted" from "a newer job holds a different token" by checking
        whether the row still exists.
        """
        with Session(self.get_engine()) as session:
            row = session.get(type(self), self.id)
        if row is None:
            raise IndexDeletedException(f"Index {self.id} was deleted during update")
        raise StaleRunException(f"Index {self.id} run token no longer current")

    @classmethod
    def create_from_repo(cls, repo, user):
        return cls.new(
            project_name=repo.app_id,
            repo_name=repo.name,
            description=repo.description,
            branch=repo.branch,
            link=repo.link,
            files_filter=repo.files_filter,
            index_type=repo.index_type.value,
            prompt=repo.prompt,
            project_space_visible=repo.project_space_visible,
            docs_generation=repo.docs_generation,
            embeddings_model=repo.embeddings_model,
            summarization_model=repo.summarization_model,
            user=user,
            setting_id=repo.setting_id,
        )

    @classmethod
    def create_from_file_processor(cls, file_processor, user):
        return cls.new(
            repo_name=file_processor.datasource_name,
            full_name=file_processor.datasource_name,
            project_name=file_processor.project_name,
            description=file_processor.description,
            project_space_visible=file_processor.project_space_visible,
            index_type=file_processor.INDEX_TYPE,
            current_state=0,
            complete_state=0,
            error=False,
            completed=False,
            user=user,
            embeddings_model=file_processor.embedding_model or llm_service.default_embedding_model,
            uploaded_files=file_processor.uploaded_files,
        )

    # Written only by targeted UPDATEs (guarded writers, rotate_run_token(), try_expire_fetch()):
    # the base class's full merge leaves them out of its UPDATE, so a rotation committed after
    # this instance was loaded is never overwritten with the stale in-memory value.
    _MERGE_EXCLUDED_COLUMNS: ClassVar[tuple[str, ...]] = ("run_token", "fetch_started_at")

    # Run state a plain config save must not write back over a concurrent sweep or rotation.
    _RUN_STATE_COLUMNS: ClassVar[tuple[str, ...]] = ("is_fetching", "is_queued", "error", "text")

    @contextmanager
    def preserving_run_state(self) -> Iterator[None]:
        """Within the block, update() writes config only: the persisted run state columns and the
        stored SharePoint OAuth token (access_token/expires_at) are kept from the row and copied
        back onto this instance. Other update() calls are unaffected."""
        object.__setattr__(self, "_preserve_run_state", True)
        try:
            yield
        finally:
            object.__setattr__(self, "_preserve_run_state", False)

    def _columns_kept_on_merge(self, existing: Any) -> tuple[str, ...]:
        columns = super()._columns_kept_on_merge(existing)
        if not getattr(self, "_preserve_run_state", False):
            return columns
        if self.sharepoint is not None and existing.sharepoint is not None:
            # The sharepoint column also carries config, so it is merged, but with the row's token.
            self.sharepoint = self.sharepoint.model_copy(
                update={
                    "access_token": existing.sharepoint.access_token,
                    "expires_at": existing.sharepoint.expires_at,
                }
            )
        return columns + self._RUN_STATE_COLUMNS

    def _merge_row_lock(self) -> dict[str, bool] | None:
        # A token cleanup between the read and the commit would otherwise be undone by the merge.
        # FOR NO KEY UPDATE: foreign-key checks on the row are not blocked.
        return {"key_share": True} if getattr(self, "_preserve_run_state", False) else None

    def update(self, refresh=False, validate=True):
        """Full merge-based update; run_token/fetch_started_at are never written by it."""
        try:
            super().update(refresh=refresh, validate=validate)
        except StaleDataError:
            raise IndexDeletedException

    def start_fetching(self, is_incremental: bool = False):
        self._reset_state(is_incremental=is_incremental, is_fetching=True)
        self.fetch_started_at = datetime.now()
        self.update_progress(
            ProgressUpdate(
                completed=self.completed,
                error=self.error,
                is_fetching=self.is_fetching,
                is_queued=self.is_queued,
                current_state=self.current_state,
                complete_state=self.complete_state,
                current__chunks_state=self.current__chunks_state,
                processed_files=self.processed_files,
                fetch_started_at=self.fetch_started_at,
            )
        )

    def start_progress(self, complete_state: int, processing_info=None, is_incremental: bool = False):
        """Prepare the index for processing"""
        self._reset_state(is_incremental=is_incremental, is_fetching=False, complete_state=complete_state)

        self.processing_info = processing_info or {}
        self.update_progress(
            ProgressUpdate(
                completed=self.completed,
                error=self.error,
                is_fetching=self.is_fetching,
                is_queued=self.is_queued,
                current_state=self.current_state,
                complete_state=self.complete_state,
                current__chunks_state=self.current__chunks_state,
                processed_files=self.processed_files,
                processing_info=self.processing_info,
            )
        )

    def _reset_state(self, is_incremental: bool = False, is_fetching: bool = False, complete_state: int = 0):
        """Set initial state before indexing / reindexing starts"""
        self.completed = False
        self.error = False
        self.is_fetching = is_fetching
        self.is_queued = False

        if is_incremental and complete_state:
            self.current_state = self.complete_state
            self.complete_state = self.complete_state + complete_state

        if not is_incremental:
            self.current_state = 0
            self.complete_state = complete_state
            self.processed_files = []
            self.current__chunks_state = 0

    def move_progress(self, count=1, chunks_count=1, processed_file: str = None, complete_state: int = None):
        self.current_state += count
        self.current__chunks_state += chunks_count
        self.is_fetching = False

        if processed_file:
            self.processed_files.append(processed_file)
        if complete_state is not None:
            self.complete_state = complete_state

        self.update_progress(
            ProgressUpdate(
                current_state=self.current_state,
                current__chunks_state=self.current__chunks_state,
                is_fetching=False,
                processed_files=self.processed_files,
                complete_state=self.complete_state if complete_state is not None else None,
            )
        )

    def decrease_progress(self, count=1, chunks_count=1, processed_file: str = None, complete_state: int = None):
        """
        Decrease progress counters when removing documents from the index.

        This method is the counterpart to move_progress() and is used when documents are removed
        from the index (e.g., unpublishing marketplace assistants).

        Args:
            count (int): Decrement for the current_state. Default is 1.
            chunks_count (int): Decrement for the current_chunks_state. Default is 1.
            processed_file (Optional[str]): The file path to remove from processed_files list.
                If None, no file is removed.
            complete_state (Optional[int]): If provided, sets complete_state to this value.
                Otherwise, decrements complete_state by count.
        """
        self.current_state = max(0, self.current_state - count)
        self.current__chunks_state = max(0, self.current__chunks_state - chunks_count)
        self.is_fetching = False

        if processed_file and processed_file in self.processed_files:
            self.processed_files.remove(processed_file)

        if complete_state is not None:
            self.complete_state = complete_state
        else:
            self.complete_state = max(0, self.complete_state - count)

        self.update_progress(
            ProgressUpdate(
                current_state=self.current_state,
                current__chunks_state=self.current__chunks_state,
                is_fetching=False,
                processed_files=self.processed_files,
                complete_state=self.complete_state,
            )
        )

    def gather_stats(self, count=1, chunks_count=1, processed_document: str = None):
        """
        Gather stats by updating the object's state without writing to DB.

        This method is designed to update the internal state of the object without committing the changes
        to DB. It helps in avoiding frequent writes to the DB, which can be
        overwhelming and inefficient, especially in concurrent processing scenarios where the list of
        processed documents might contain thousands of document paths.

        Args:
            count (int): Increment for the current_state. Default is 1.
            chunks_count (int): Increment for the current_chunks_state. Default is 1.
            processed_document (Optional[str]): The document path to add to the processed_documents list.
            If None, no document is added.
        """
        self.current_state += count
        self.current__chunks_state += chunks_count
        if processed_document and STORAGE_CONFIG.processed_documents_threshold >= len(self.processed_files):
            self.processed_files.append(processed_document)

    def commit_stats(self):
        """
        Commit the current state to DB.

        This method is designed to write the current state of the object to DB. It should be
        called after a batch of operations has been completed to efficiently update the DB,
        reducing the frequency of writes and thereby avoiding the risk of overwhelming the index
        during concurrent processing of large datasets.
        """
        logger.info(
            f"IndexDatasource. CommittingStats. "
            f"Datasource={self.repo_name}. "
            f"ProcessedSources={self.current_state}/{self.complete_state}. "
            f"ProcessedChunks={self.current__chunks_state}"
        )
        self.update_progress(
            ProgressUpdate(
                current_state=self.current_state,
                current__chunks_state=self.current__chunks_state,
                complete_state=self.complete_state,
                processed_files=self.processed_files,
            )
        )

    def complete_progress(self, complete_state: int = None):
        if complete_state:
            self.complete_state = complete_state
            self.current_state = complete_state
        else:
            self.current_state = self.complete_state
        self.completed = True
        self.is_fetching = False
        self.is_queued = False
        self.error = False
        self.lifecycle_state = LifecycleState.ACTIVE
        self.marked_stale_at = None
        self.update_progress(
            ProgressUpdate(
                current_state=self.current_state,
                complete_state=self.complete_state,
                completed=True,
                is_fetching=False,
                is_queued=False,
                error=False,
                lifecycle_state=LifecycleState.ACTIVE,
                clear_marked_stale_at=True,
            )
        )

    def set_error(self, message: str):
        self.error = True
        self.text = message
        self.is_fetching = False
        self.is_queued = False
        self.update_progress(ProgressUpdate(**_error_columns(message)))

    def set_queued(self):
        self.is_queued = True
        self.completed = False
        self.error = False
        self.is_fetching = False
        self.update_progress(ProgressUpdate(is_queued=True, completed=False, error=False, is_fetching=False))

    def clear_queued(self):
        self.is_queued = False
        self.update_progress(ProgressUpdate(is_queued=False))

    def generate_otp(self):
        otp = secrets.token_urlsafe(32)
        if self.provider_fields:
            self.provider_fields.otp = otp
            flag_modified(self, 'provider_fields')
            self.update()
        else:
            raise IncompatibleIndexTypeException("OTP can be generated only for Provider type indexes")
        return otp

    def reset_otp(self):
        if self.provider_fields:
            self.provider_fields.otp = None
            flag_modified(self, 'provider_fields')
            self.update()

    @model_validator(mode='before')
    @classmethod
    def set_full_name(cls, data):
        identifier = data.get("id", str(uuid4()))
        project_name = data["project_name"]
        repo_name = data["repo_name"]
        index_type = data["index_type"]

        data["full_name"] = f"{identifier}-{project_name}-{repo_name}-{index_type}"
        return data

    @classmethod
    def new(  # noqa: PLR0913  # existing factory; run_token adds one argument
        cls,
        project_name: str,
        repo_name: str,
        index_type: str,
        user: User,
        project_space_visible: bool = False,
        description: str = "",
        branch: Optional[str] = None,
        link: Optional[str] = None,
        embeddings_model: str | None = None,
        summarization_model: str | None = None,
        setting_id: Optional[str] = None,
        run_token: str | None = None,
        **kwargs,
    ) -> "IndexInfo":
        # Resolved lazily rather than as a default argument: default_embedding_model/default_llm_model
        # read the model catalog, which is database-backed, and a default argument would run that
        # query at module-import time.
        if embeddings_model is None:
            embeddings_model = llm_service.default_embedding_model
        if summarization_model is None:
            summarization_model = llm_service.default_llm_model
        prompt = kwargs.get("prompt")
        docs_generation = kwargs.get("docs_generation", False)
        files_filter = kwargs.get("files_filter")
        confluence = kwargs.get("confluence")
        jira = kwargs.get("jira")
        xray = kwargs.get("xray")
        azure_devops_wiki = kwargs.get("azure_devops_wiki")
        azure_devops_work_item = kwargs.get("azure_devops_work_item")
        xwiki = kwargs.get("xwiki")
        sharepoint = kwargs.get("sharepoint")
        google_doc_link = kwargs.get("google_doc_link", "")
        uploaded_files = kwargs.get("uploaded_files", [])
        vcs_type = kwargs.get("vcs_type", "git")
        obj = cls(
            project_name=project_name,
            repo_name=repo_name,
            description=description,
            index_type=index_type,
            prompt=prompt,
            branch=branch,
            link=link,
            files_filter=files_filter,
            project_space_visible=project_space_visible,
            docs_generation=docs_generation,
            embeddings_model=embeddings_model,
            summarization_model=summarization_model,
            created_by=CreatedByUser(id=user.id, username=user.username, name=user.name),
            id=str(uuid4()),
            setting_id=setting_id,
            confluence=confluence,
            jira=jira,
            xray=xray,
            azure_devops_wiki=azure_devops_wiki,
            azure_devops_work_item=azure_devops_work_item,
            xwiki=xwiki,
            sharepoint=sharepoint,
            google_doc_link=google_doc_link,
            uploaded_files=uploaded_files,
            vcs_type=vcs_type,
            run_token=run_token,
        )
        obj.save(refresh=True)
        return obj

    def _reindex_to_new_project(self, new_project_name: str) -> None:
        """Copy ES documents from old project-scoped index to new one when KB is moved."""
        old_index = self.get_index_identifier()
        # Temporarily compute new index name using the new project_name
        new_index = KnowledgeBase(name=f"{new_project_name}-{self.repo_name}", type=self.index_type).get_identifier()
        if old_index == new_index:
            return
        es = ElasticSearchClient.get_client()
        try:
            if not es.indices.exists(index=old_index):
                logger.info(f"ES index {old_index} does not exist, skipping reindex for KB move")
                return
            es.reindex(
                body={"source": {"index": old_index}, "dest": {"index": new_index}},
                wait_for_completion=True,
                refresh=True,
            )
            es.indices.delete(index=old_index, ignore_unavailable=True)
            logger.info(f"Reindexed KB from {old_index} to {new_index} for project move")

            # Migrate legacy datasources to new naming convention when moved
            if self.uses_legacy_es_naming:
                self.uses_legacy_es_naming = False
                logger.info(f"Migrated KB {self.repo_name} from legacy to new ES naming convention")
        except Exception as e:
            logger.error(f"Failed to reindex KB from {old_index} to {new_index} on project move: {e}")

    def _update_query_fields(
        self,
        cql: Optional[str] = None,
        jql: Optional[str] = None,
        wiki_query: Optional[str] = None,
        custom_fields: list[str] | None = None,
    ) -> None:
        """Update query fields for different datasource types."""
        if cql:
            self.confluence.cql = cql
            flag_modified(self, 'confluence')

        if jql:
            if self.index_type == "knowledge_base_xray":
                self.xray.jql = jql
                flag_modified(self, 'xray')
            else:
                self.jira.jql = jql
                flag_modified(self, 'jira')

        # None means "leave unchanged"; an empty list clears configured custom fields
        if custom_fields is not None and self.index_type != "knowledge_base_xray" and self.jira:
            self.jira.custom_fields = custom_fields
            flag_modified(self, 'jira')

        if wiki_query:
            self.azure_devops_wiki.wiki_query = wiki_query
            flag_modified(self, 'azure_devops_wiki')

    def _update_xwiki_fields(self, **kwargs) -> None:
        """Update xWiki-specific fields."""
        if not self.xwiki:
            return

        space = kwargs.get("space")
        wiki = kwargs.get("wiki")

        if space is not None:
            self.xwiki.space = space
        if wiki is not None:
            self.xwiki.wiki = wiki
        if space is not None or wiki is not None:
            flag_modified(self, 'xwiki')

    def _clear_read_only_verification(self, auth_type: Optional[str], read_only: Optional[bool]) -> None:
        """A changed auth type or access mode means the stored token no longer vouches for the flag."""
        sp = self.sharepoint
        auth_changed = auth_type is not None and auth_type != sp.auth_type
        mode_changed = read_only is not None and read_only != sp.read_only
        if auth_changed or mode_changed:
            sp.read_only_verified = False

    def _update_sharepoint_fields(self, **kwargs) -> None:
        """Update SharePoint-specific fields."""
        if not self.sharepoint:
            return

        site_url = kwargs.get("site_url")
        include_pages = kwargs.get("include_pages")
        include_documents = kwargs.get("include_documents")
        include_lists = kwargs.get("include_lists")
        max_file_size_mb = kwargs.get("max_file_size_mb")
        files_filter = kwargs.get("files_filter")
        auth_type = kwargs.get("auth_type")
        oauth_client_id = kwargs.get("oauth_client_id")
        oauth_tenant_id = kwargs.get("oauth_tenant_id")
        read_only = kwargs.get("read_only")

        if site_url is not None:
            self.sharepoint.site_url = site_url
        if include_pages is not None:
            self.sharepoint.include_pages = include_pages
        if include_documents is not None:
            self.sharepoint.include_documents = include_documents
        if include_lists is not None:
            self.sharepoint.include_lists = include_lists
        if max_file_size_mb is not None:
            self.sharepoint.max_file_size_mb = max_file_size_mb
        if files_filter is not None:
            self.sharepoint.files_filter = files_filter
        self._clear_read_only_verification(auth_type, read_only)
        if auth_type is not None:
            self.sharepoint.auth_type = auth_type
        if oauth_client_id is not None:
            self.sharepoint.oauth_client_id = oauth_client_id
        if oauth_tenant_id is not None:
            self.sharepoint.oauth_tenant_id = oauth_tenant_id
        if read_only is not None:
            self.sharepoint.read_only = read_only

        flag_modified(self, 'sharepoint')

    def _apply_if_not_none(self, **fields) -> None:
        for attr, value in fields.items():
            if value is not None:
                setattr(self, attr, value)

    def update_index(
        self,
        user: User,
        project_space_visible: Optional[bool] = None,
        description: Optional[str] = None,
        branch: Optional[str] = None,
        link: Optional[str] = None,
        embeddings_model: Optional[str] = None,
        summarization_model: Optional[str] = None,
        cql: Optional[str] = None,
        jql: Optional[str] = None,
        custom_fields: list[str] | None = None,
        wiki_query: Optional[str] = None,
        wiql_query: Optional[str] = None,
        reset_error: bool = True,
        setting_id: Optional[str] = None,
        project_name: Optional[str] = None,
        guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None,
        updated_by: Optional[CreatedByUser] = None,
        **kwargs,
    ) -> "IndexInfo":
        docs_generation = kwargs.get("docs_generation")

        # Preserve date before update for incremental reindex
        self.last_reindex_date = self.update_date

        if description:
            self.description = description
        if "prompt" in kwargs:
            self.prompt = kwargs["prompt"]

        if embeddings_model:
            self.embeddings_model = embeddings_model
        if "files_filter" in kwargs:
            self.files_filter = kwargs["files_filter"]
        self._apply_if_not_none(
            project_space_visible=project_space_visible,
            docs_generation=docs_generation,
            summarization_model=summarization_model,
            branch=branch,
            link=link,
        )

        if reset_error:
            self.error = False

        self._update_query_fields(cql=cql, jql=jql, wiki_query=wiki_query, custom_fields=custom_fields)

        if wiql_query and self.azure_devops_work_item:
            self.azure_devops_work_item.wiql_query = wiql_query
            flag_modified(self, 'azure_devops_work_item')

        self._update_sharepoint_fields(**kwargs)
        self._update_xwiki_fields(**kwargs)

        if setting_id:
            self.setting_id = setting_id
        elif setting_id == "" and self._integration_is_optional():
            self.setting_id = None

        # Handle project_name change if provided
        if project_name and project_name != self.project_name:
            if self.index_type.startswith("knowledge_base") or self.index_type.startswith("llm_routing"):
                self._reindex_to_new_project(project_name)
            self.project_name = project_name
        self._apply_if_not_none(updated_by=updated_by)

        self.update()

        # Keep the datasource schedule's ownership type and project in line with sharing and project changes
        from codemie.service.settings.scheduler_settings_service import SchedulerSettingsService

        SchedulerSettingsService.sync_datasource_schedule(self)

        GuardrailService.sync_guardrail_assignments_for_entity(
            user=user,
            entity_type=GuardrailEntity.KNOWLEDGEBASE,
            entity_id=str(self.id),
            entity_project_name=self.project_name,
            guardrail_assignments=guardrail_assignments,
        )

        return self

    @classmethod
    def get_all_for_user(cls, user: User, project_name: str) -> list[IndexListItem]:
        result = (
            IndexInfo.get_all_by_fields({"error": False, "project_name": project_name})
            if user.is_admin_or_maintainer
            else cls.filter_for_user(user=user, project_name=project_name)
        )

        for entry in result:
            entry.user_abilities = Ability(user).list(entry)

        return [
            IndexListItem(
                id=index.id,
                date=index.date,
                update_date=index.update_date,
                project_name=index.project_name,
                repo_name=index.repo_name,
                index_type=index.index_type,
                created_by={
                    'id': index.created_by.id,
                    'username': index.created_by.username,
                    'name': index.created_by.name,
                },
                project_space_visible=index.project_space_visible,
                link=index.link,
                text=index.text,
                full_name=index.full_name,
                current_state=index.current_state,
                complete_state=index.complete_state,
                current__chunks_state=index.current__chunks_state,
                error=index.error,
                completed=index.completed,
                is_fetching=index.is_fetching,
                is_queued=index.is_queued,
                user_abilities=index.user_abilities,
                jira=index.jira,
                xray=index.xray,
            )
            for index in result
        ]

    @classmethod
    def get_by_bedrock_aws_settings_id(cls, bedrock_aws_settings_id: str):
        """
        Retrieve all indexes filtered by bedrock_aws_settings_id.
        """
        with Session(cls.get_engine()) as session:
            statement = select(cls).where(
                cls.bedrock["bedrock_aws_settings_id"].astext == bedrock_aws_settings_id  # type: ignore
            )
            return session.exec(statement).all()

    @classmethod
    def filter_by_projects(cls, projects_names) -> Sequence["IndexInfo"]:
        with Session(cls.get_engine()) as session:
            statement = select(cls)
            statement = statement.where(cls.project_name.in_(projects_names))
            statement = statement.order_by(cls.date.desc())
            return session.exec(statement).all()

    @classmethod
    def filter_for_user(cls, user: User, project_name: str) -> Sequence["IndexInfo"]:
        """
        Returns indices that match any of these conditions:
        - Project name is in user's applications AND project is space visible
        - Project name is in user's admin applications
        - User is the creator of the index
        """
        with Session(cls.get_engine()) as session:
            statement = select(cls).where(
                and_(
                    cls.project_name == project_name,
                    cls.error.is_(False),
                    or_(
                        and_(cls.project_name.in_(user.project_names), cls.project_space_visible),
                        cls.project_name.in_(user.admin_project_names),
                        cls.created_by['id'].astext == user.id,
                    ),
                )
            )
            statement = statement.order_by(cls.date.desc())
            return session.exec(statement).all()

    @classmethod
    def filter_for_user_repo_names(cls, user: User, project_name: str, repo_names: List[str]) -> Sequence["IndexInfo"]:
        with Session(cls.get_engine()) as session:
            statement = select(cls).where(
                and_(
                    cls.project_name == project_name,
                    cls.error.is_(False),
                    cls.repo_name.in_(repo_names),
                    or_(
                        and_(cls.project_name.in_(user.project_names), cls.project_space_visible),
                        cls.project_name.in_(user.admin_project_names),
                        cls.created_by['id'].astext == user.id,
                    ),
                )
            )
            statement = statement.order_by(cls.date.desc())
            entries = session.exec(statement).all()

        for entry in entries:
            entry.user_abilities = Ability(user).list(entry)

        return entries

    @classmethod
    def _not_queued_sharepoint(cls) -> ColumnElement[bool]:
        """Excludes queued SharePoint rows from the stale-job watchdog.

        A queued SharePoint job waits for a slot without refreshing update_date. Resuming it would
        rotate its run token, and the queued full reprocess would then run nothing when its slot opens.
        """
        return or_(cls.index_type != "knowledge_base_sharepoint", cls.is_queued.is_not(True))

    @classmethod
    def get_stale_in_progress(cls, threshold_seconds: int, limit: int = 5) -> list["IndexInfo"]:
        """Return IndexInfo records stuck in IN_PROGRESS for longer than threshold.

        Excludes is_fetching=True records: a job actively fetching a large remote
        dataset (Confluence export, large Jira query) may legitimately exceed
        threshold_seconds without refreshing update_date — it is not stuck.
        """
        with Session(cls.get_engine()) as session:
            cutoff = datetime.now() - timedelta(seconds=threshold_seconds)
            statement = (
                select(cls)
                .where(cls.completed == False)  # noqa: E712
                .where(cls.error == False)  # noqa: E712
                .where(cls.is_fetching == False)  # noqa: E712
                .where(cls._not_queued_sharepoint())
                .where(or_(cls.update_date.is_(None), cls.update_date < cutoff))
                .order_by(cls.update_date.asc())
                .limit(limit)
            )
            return session.exec(statement).all()

    @classmethod
    def try_claim_for_resume(cls, index_id: str, threshold_seconds: int) -> bool:
        """Atomically claim a stale IN_PROGRESS record for resume.

        Uses a conditional UPDATE so only one caller (pod) wins when multiple
        pods detect the same stale job simultaneously. Returns True if this
        caller successfully claimed the record (rowcount == 1), False if another
        caller already claimed or the record is no longer stale.

        Sets update_date to one second past the staleness cutoff rather than
        datetime.now() to avoid corrupting the incremental reindex watermark:
        update_date is read back as last_reindex_date by incremental processors
        (Jira, Confluence, etc.) to determine which documents to fetch.
        """

        cutoff = datetime.now() - timedelta(seconds=threshold_seconds)
        # Stay just inside the stale window so the claim timestamp does not
        # drift the incremental watermark far into the future.
        claim_timestamp = cutoff + timedelta(seconds=1)
        stmt = (
            sa_update(cls)
            .where(cls.id == index_id)
            .where(cls.completed == False)  # noqa: E712
            .where(cls.error == False)  # noqa: E712
            .where(cls._not_queued_sharepoint())
            .where(or_(cls.update_date.is_(None), cls.update_date < cutoff))
            .values(update_date=claim_timestamp)
        )
        with Session(cls.get_engine()) as session:
            result = session.execute(stmt)
            session.commit()
            return result.rowcount == 1

    @classmethod
    def _sharepoint_fetch_expired_filters(cls, timeout_seconds: int) -> tuple[ColumnElement[bool], ...]:
        cutoff = datetime.now() - timedelta(seconds=timeout_seconds)
        return (
            cls.index_type == "knowledge_base_sharepoint",
            cls.is_fetching == True,  # noqa: E712
            or_(cls.fetch_started_at.is_(None), cls.fetch_started_at < cutoff),
        )

    @classmethod
    def get_expired_sharepoint_fetching(cls, timeout_seconds: int, limit: int) -> list["IndexInfo"]:
        """Return SharePoint datasources still Fetching past the time limit (NULL fetch_started_at counts)."""
        with Session(cls.get_engine()) as session:
            statement = (
                select(cls)
                .where(*cls._sharepoint_fetch_expired_filters(timeout_seconds))
                .order_by(cls.fetch_started_at.asc())
                .limit(limit)
            )
            return list(session.exec(statement).all())

    @classmethod
    def try_expire_fetch(cls, index_id: str, timeout_seconds: int, message: str) -> bool:
        """Atomically move an expired SharePoint fetch to Error, rotating the run token so the
        hung job's later writes are rejected, and clearing its stored OAuth token (the hung job
        never reaches its own cleanup). True only for the caller whose UPDATE matched."""
        stmt = (
            sa_update(cls)
            .where(cls.id == index_id)
            .where(*cls._sharepoint_fetch_expired_filters(timeout_seconds))
            .values(run_token=uuid4().hex, sharepoint=cls.cleared_sharepoint_oauth_token(), **_error_columns(message))
        )
        with Session(cls.get_engine()) as session:
            result = session.execute(stmt)
            session.commit()
            return result.rowcount == 1

    @classmethod
    def cleared_sharepoint_oauth_token(cls) -> ColumnElement[Any]:
        """SQL value for `sharepoint` with access_token/expires_at blanked and every other key kept.

        A row whose sharepoint is not a JSON object (SQL NULL or JSON null) keeps its value.
        """
        column = type_coerce(cls.sharepoint, JSONB)
        cleared = func.jsonb_build_object("access_token", "", "expires_at", 0)
        return case((func.jsonb_typeof(column) == "object", column.op("||")(cleared)), else_=column)

    @classmethod
    def stamp_reindex_triggered_at(cls, index_id: str) -> datetime:
        """Persist last_reindex_triggered_at without bumping update_date.

        Uses a raw SQL UPDATE so the staleness watermark (update_date) is not
        disturbed — the STALE detection in SearchKBTool relies on
        last_reindex_triggered_at > update_date.

        Returns the written timestamp so callers can set it on their in-memory
        IndexInfo; a later full update() would otherwise overwrite the stamp.
        """
        ts = datetime.now()
        stmt = sa_update(cls).where(cls.id == index_id).values(last_reindex_triggered_at=ts)
        with Session(cls.get_engine()) as session:
            session.execute(stmt)
            session.commit()
        return ts

    @classmethod
    def rotate_run_token(
        cls,
        index_id: str,
        *,
        set_fetch_start: bool = False,
        error_text: str | None = None,
        unchanged_row: "IndexInfo | None" = None,
    ) -> str | None:
        """Issue a fresh run token for index_id with one UPDATE, invalidating any older job's
        token, and return the new token.

        The mode is chosen by whether error_text is not None:
          - plain (default): writes run_token only; update_date is left untouched.
          - set_fetch_start=True: also writes fetch_started_at=now, is_fetching=True,
            is_queued=False, error=False, text="".
          - error_text=...: also writes the shared _error_columns() set (error=True, text,
            is_fetching=False, is_queued=False) and clears the stored SharePoint OAuth token,
            since the superseded run never reaches its own cleanup. Only a row still Fetching
            is changed: a run that finished meanwhile keeps its state, and None is returned.

        unchanged_row makes the rotation conditional on the row still carrying the token it had when
        unchanged_row was read: if another run took over since, or the row is gone, nothing is
        written and None is returned.
        """
        new_token = uuid4().hex
        values: dict[str, object] = {"run_token": new_token}
        if error_text is not None:
            values.update(_error_columns(error_text))
            values["sharepoint"] = cls.cleared_sharepoint_oauth_token()
        elif set_fetch_start:
            values.update(
                fetch_started_at=datetime.now(),
                is_fetching=True,
                is_queued=False,
                error=False,
                text="",
            )
        stmt = sa_update(cls).where(cls.id == index_id)
        if error_text is not None:
            stmt = stmt.where(cls.is_fetching.is_(True))
        if unchanged_row is not None:
            stmt = stmt.where(cls.run_token.is_not_distinct_from(unchanged_row.run_token))
        stmt = stmt.values(**values)
        with Session(cls.get_engine()) as session:
            result = session.execute(stmt)
            session.commit()
        if (error_text is not None or unchanged_row is not None) and result.rowcount == 0:
            return None
        return new_token

    def update_progress(self, update: ProgressUpdate) -> None:
        """Update progress fields only, preserving metadata (description, project_space_visible).

        Uses targeted SQL UPDATE to avoid overwriting user-edited metadata during async reindexing.
        Follows the pattern in try_claim_for_resume() and stamp_reindex_triggered_at() (EPMCDME-10036).

        This method prevents the metadata-revert bug where full object merge would write stale
        in-memory metadata values back to the database during long-running async processes.
        Only provided fields are updated; None values are skipped.

        Guarded by the bound run token (see bind_job_token()): the UPDATE only matches a row
        whose run_token is NOT DISTINCT FROM the bound token (NULL-safe, so tokenless rows are
        unaffected). A miss raises IndexDeletedException (row gone) or StaleRunException (a
        newer job rotated the token) via _raise_for_missed_write().
        """
        update_kwargs = self._build_progress_update_kwargs(update)

        if not update_kwargs:
            return

        token = getattr(self, "_job_token", None)
        stmt = (
            sa_update(self.__class__)
            .where(self.__class__.id == self.id)
            .where(self.__class__.run_token.is_not_distinct_from(token))
            .values(**update_kwargs)
        )

        with Session(self.get_engine()) as session:
            result = session.execute(stmt)
            session.commit()
            if result.rowcount == 0:
                self._raise_for_missed_write()

    _PROGRESS_UPDATE_FIELDS: ClassVar[tuple] = (
        'current_state',
        'complete_state',
        'completed',
        'error',
        'is_fetching',
        'is_queued',
        'current__chunks_state',
        'processing_info',
        'processed_files',
        'uploaded_files',
        'text',
        'last_reindex_triggered_at',
        'tokens_usage',
        'lifecycle_state',
        'fetch_started_at',
    )

    def _build_progress_update_kwargs(self, update: ProgressUpdate) -> dict:
        """Build kwargs dict for update_progress, skipping None values."""
        update_kwargs = {
            field: value for field in self._PROGRESS_UPDATE_FIELDS if (value := getattr(update, field)) is not None
        }
        if update.clear_marked_stale_at:
            update_kwargs['marked_stale_at'] = None

        update_kwargs['update_date'] = datetime.now()
        return update_kwargs

    @classmethod
    def filter_by_project_and_repo(cls, project_name: str, repo_name: str) -> Sequence["IndexInfo"]:
        """
        Find a record by project and repo name
        """
        with Session(cls.get_engine()) as session:
            statement = (
                select(cls)
                .where(and_(cls.project_name == project_name, cls.repo_name == repo_name))
                .order_by(cls.date.desc())
            )
            return session.exec(statement).all()

    @classmethod
    def find_by_name_and_type(
        cls, name: str, index_type: str, project_name: str | None = None
    ) -> Optional["IndexInfo"]:
        try:
            prefixes = IndexTypeByContextTypeMapping[index_type.upper()].value
        except KeyError:
            return None

        conditions = [
            cls.repo_name == name,
            or_(*(cls.index_type.like(f"{p}%") for p in prefixes)),
        ]
        if project_name is not None:
            conditions.append(cls.project_name == project_name)

        statement = select(cls).where(and_(*conditions))
        with Session(cls.get_engine()) as session:
            return session.execute(statement).scalars().first()

    def is_code_index(self) -> bool:
        kb_index = self.index_type.startswith("knowledge_base")
        llm_routing_index = self.index_type.startswith("llm_routing")
        platform_index = self.is_platform_index()
        return not (kb_index or llm_routing_index or platform_index)

    def _integration_is_optional(self) -> bool:
        return self.is_code_index() or self.index_type == FullDatasourceTypes.GIT_FAQ

    def is_google_doc_index(self) -> bool:
        return self.index_type.startswith(FullDatasourceTypes.GOOGLE)

    def is_platform_index(self) -> bool:
        return self.index_type.startswith("platform")

    def get_index_identifier(self) -> str:
        if (
            self.index_type.startswith("knowledge_base")
            or self.index_type.startswith("llm_routing")
            or self.is_platform_index()
        ):
            # Check legacy naming flag for backward compatibility
            if self.uses_legacy_es_naming:
                # OLD naming: repo_name only (pre-naming-update datasources)
                return KnowledgeBase(name=self.repo_name, type=self.index_type).get_identifier()
            else:
                # NEW naming: project_name-repo_name (post-naming-update datasources)
                kb_name = f"{self.project_name}-{self.repo_name}"
                return KnowledgeBase(name=kb_name, type=self.index_type).get_identifier()
        else:
            # Non-KB types (code, etc.) always use project-scoped naming
            return sanitize_es_index_name('-'.join((self.project_name, self.repo_name, self.index_type)))

    def get_completed_chunks(self, chunks: List[str]) -> List[str]:
        """
        Retrieves a list of completed chunks from the index.

        This function checks if any of the provided chunk names exist in the index.
        It returns a list of chunk names that were found in the index.

        Args:
            chunks (List[str]): A list of chunk names to search for in the index.

        Returns:
            List[str]: A list of chunk names that were found in the Elasticsearch index.
                    If the index doesn't exist, an empty list is returned.
        """
        index_name = self.get_index_identifier()
        elastic_client = ElasticSearchClient.get_client()
        if elastic_client.indices.exists(index=index_name):
            es_query = {
                "bool": {
                    "minimum_should_match": 1,
                    "should": [{"match_phrase": {"metadata.source": i}} for i in chunks],
                }
            }

            search_results = elastic_client.search(
                index=index_name, query=es_query, source=["metadata.source"], size=10000
            )
            completed_chunks = [hit["_source"]["metadata"]["source"] for hit in search_results["hits"]["hits"]]
        else:
            completed_chunks = []

        return completed_chunks

    def delete(self):
        index_name = self.get_index_identifier()

        if self.is_code_index():
            git_repo = GitRepo.find_by_id(index_name)
            if git_repo:
                git_repo.delete()

        if self.index_type.startswith("knowledge_base_git_faq"):
            from codemie.datasource.loader.git_faq_loader import cleanup_local_repo

            cleanup_local_repo(self.project_name, self.repo_name)

        elastic_client = ElasticSearchClient.get_client()
        if elastic_client.indices.exists(index=index_name):
            elastic_client.indices.delete(index=index_name)

        # Delete associated scheduler and webhook integrations
        from codemie_tools.base.models import CredentialTypes

        for credential_type in (CredentialTypes.SCHEDULER, CredentialTypes.WEBHOOK):
            try:
                deleted = SchedulerSettingsService.delete_integrations_by_resource(
                    resource_id=str(self.id), project_name=self.project_name, credential_type=credential_type
                )
                if deleted:
                    logger.info(f"Deleted {deleted} {credential_type.value} integration(s) for datasource {self.id}")
            except Exception as e:
                logger.warning(f"Failed to delete {credential_type.value} integrations for datasource {self.id}: {e}")

        super().delete()

        # After the row is gone, so the same-key check sees the final state
        try:
            from codemie.service.assistant.datasource_cleanup import detach_datasource_from_assistants

            detached = detach_datasource_from_assistants(self)
            if detached:
                logger.info(f"Detached datasource {self.id} from {detached} assistant(s)")
        except Exception as e:
            logger.warning(f"Failed to detach datasource {self.id} from assistants: {e}")

    def is_owned_by(self, user: User) -> bool:
        return self.created_by.id == user.id

    def is_managed_by(self, user: User) -> bool:
        return self.project_name in user.admin_project_names

    def is_shared_with(self, user: User) -> bool:
        return self.project_name in user.project_names and self.project_space_visible


class FilteredIndexInfo(BaseModel):
    @classmethod
    def get_filter(cls):
        """Returns SQLAlchemy filter condition for the index type"""
        raise NotImplementedError("Subclasses must implement get_filter")

    @classmethod
    def get_all(
        cls, response_class: BaseModel | None = None, page_number: int = 1, items_per_page: int = 10_000
    ) -> Sequence["IndexInfo"]:
        with Session(IndexInfo.get_engine()) as session:
            statement = select(IndexInfo).where(cls.get_filter())
            statement = statement.order_by(IndexInfo.date.desc())
            statement = statement.offset((page_number - 1) * items_per_page)
            statement = statement.limit(items_per_page)
            return session.exec(statement).all()

    @classmethod
    def filter_by_project_and_repo(cls, project_name, repo_name) -> Sequence["IndexInfo"]:
        with Session(IndexInfo.get_engine()) as session:
            statement = select(IndexInfo).where(
                and_(IndexInfo.project_name == project_name, IndexInfo.repo_name == repo_name, cls.get_filter())
            )
            statement = statement.order_by(IndexInfo.date.desc())
            return session.exec(statement).all()

    @classmethod
    def filter_by_repo_name(cls, repo_name) -> Sequence["IndexInfo"]:
        with Session(IndexInfo.get_engine()) as session:
            statement = select(IndexInfo).where(and_(IndexInfo.repo_name == repo_name, cls.get_filter()))
            statement = statement.order_by(IndexInfo.date.desc())
            return session.exec(statement).all()

    @classmethod
    def get_by_user_id(cls, user_id) -> Sequence["IndexInfo"]:
        with Session(IndexInfo.get_engine()) as session:
            statement = select(IndexInfo).where(and_(IndexInfo.created_by['id'].astext == user_id, cls.get_filter()))
            statement = statement.order_by(IndexInfo.date.desc())
            return session.exec(statement).all()

    @classmethod
    def filter_by_names_or_user(cls, project_names: list[str], user: User) -> Sequence["IndexInfo"]:
        """
        Match provided project names or created_by.id equals provided user.id
        """
        with Session(IndexInfo.get_engine()) as session:
            statement = select(IndexInfo).where(
                and_(
                    or_(
                        IndexInfo.project_name.in_(project_names),
                        IndexInfo.created_by['id'].astext == user.id,
                        IndexInfo.project_space_visible,
                    ),
                    cls.get_filter(),
                )
            )
            statement = statement.order_by(IndexInfo.date.desc())
            return session.exec(statement).all()


class CodeIndexInfo(FilteredIndexInfo):
    @classmethod
    def get_filter(cls):
        """Returns filter condition for code-related indices"""
        return or_(
            IndexInfo.index_type.startswith('code'),
            IndexInfo.index_type.startswith('summary'),
            IndexInfo.index_type.startswith('chunk'),
        )


class KnowledgeBaseIndexInfo(FilteredIndexInfo):
    @classmethod
    def get_filter(cls):
        """Returns filter condition for knowledge base indices"""
        return or_(
            IndexInfo.index_type.startswith('knowledge_base_'),
            IndexInfo.index_type.startswith('llm_routing'),
            IndexInfo.index_type.startswith('platform_'),
        )


class ProviderIndexInfo(FilteredIndexInfo):
    @classmethod
    def get_filter(cls):
        """Returns filter condition for provider indices"""
        return IndexInfo.index_type.startswith('provider')


class IndexKnowledgeBaseRequest(BaseModel):
    name: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][\w-]*$", min_length=4, max_length=50, strict=True)]
    project_name: str
    description: str = Field(min_length=1, max_length=500)
    project_space_visible: Optional[bool] = False
    guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None


class IndexKnowledgeBaseConfluenceRequest(CronExpressionValidatorMixin, IndexKnowledgeBaseRequest):
    cql: Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
    setting_id: Optional[str] = None
    include_restricted_content: Optional[bool] = True
    include_archived_content: Optional[bool] = False
    include_attachments: Optional[bool] = False
    include_comments: Optional[bool] = False
    keep_markdown_format: Optional[bool] = False
    keep_newlines: Optional[bool] = False
    embedding_model: Optional[str] = None
    cron_expression: Optional[str] = None


class DatasourceHealthCheckRequest(BaseModel):
    project_name: str
    index_type: str
    cql: Optional[str] = None
    jql: Optional[str] = None
    wiki_query: Optional[str] = None
    wiki_name: Optional[str] = None
    wiql_query: Optional[str] = None
    setting_id: Optional[str] = None
    svn_repo_url: Optional[str] = None
    svn_branch: Optional[str] = "trunk"
    git_url: Optional[str] = None
    space: Optional[str] = None
    wiki: Optional[str] = "xwiki"
    custom_fields: list[str] | None = None


class ErrorMessage(BaseModel):
    message: str
    details: Optional[str] = None
    help: Optional[str] = None
    field_error: Optional[str] = None


class DatasourceHealthCheckResponse(BaseModel):
    implemented: bool = True
    documents_count: Optional[int] = None
    error: Optional[ErrorMessage] = None


class IndexKnowledgeBaseJIRARequest(CronExpressionValidatorMixin, IndexKnowledgeBaseRequest):
    jql: Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
    setting_id: Optional[str] = None
    embedding_model: Optional[str] = None
    cron_expression: Optional[str] = None
    custom_fields: list[str] | None = None


class IndexKnowledgeBaseXrayRequest(CronExpressionValidatorMixin, IndexKnowledgeBaseRequest):
    jql: Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
    setting_id: Optional[str] = None
    embedding_model: Optional[str] = None
    cron_expression: Optional[str] = None


class IndexKnowledgeBaseAzureDevOpsWikiRequest(CronExpressionValidatorMixin, IndexKnowledgeBaseRequest):
    wiki_query: str = ''
    wiki_name: Optional[str] = None
    setting_id: Optional[str] = None
    embedding_model: Optional[str] = None
    cron_expression: Optional[str] = None


class IndexKnowledgeBaseXWikiRequest(CronExpressionValidatorMixin, IndexKnowledgeBaseRequest):
    space: Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
    wiki: Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)] = "xwiki"
    setting_id: Optional[str] = None
    embedding_model: Optional[str] = None
    cron_expression: Optional[str] = None


class IndexKnowledgeBaseAzureDevOpsWorkItemRequest(CronExpressionValidatorMixin, IndexKnowledgeBaseRequest):
    wiql_query: str = ""
    setting_id: Optional[str] = None
    embedding_model: Optional[str] = None
    cron_expression: Optional[str] = None


class IndexKnowledgeBaseSharePointRequest(CronExpressionValidatorMixin, IndexKnowledgeBaseRequest):
    site_url: str
    include_pages: Optional[bool] = True
    include_documents: Optional[bool] = True
    include_lists: Optional[bool] = True
    max_file_size_mb: Optional[int] = Field(default=50, gt=0, le=500)
    setting_id: Optional[str] = None
    embedding_model: Optional[str] = None
    cron_expression: Optional[str] = None
    files_filter: Optional[str] = ""  # Multi-line filter: /path lines scope traversal, other lines match file names
    auth_type: Literal["integration", "oauth_codemie", "oauth_custom"] = "integration"
    access_token: Optional[str] = None  # OAuth delegated token (not stored)
    oauth_client_id: Optional[str] = None  # Custom Azure app client ID (oauth_custom only)
    oauth_tenant_id: Optional[str] = None  # Azure AD tenant ID for single-tenant custom apps
    read_only: bool | None = None  # None: full access on create, unchanged on update

    @field_validator("site_url")
    @classmethod
    def validate_site_url(cls, v: str) -> str:
        if not v.startswith(_HTTPS_SCHEME):
            raise ValueError(_SITE_URL_SCHEME_ERROR)
        return v


class IndexKnowledgeBaseGoogleRequest(CronExpressionValidatorMixin, IndexKnowledgeBaseRequest):
    googleDoc: str
    setting_id: Optional[str] = None
    embedding_model: Optional[str] = None
    cron_expression: Optional[str] = None


class IndexKnowledgeBaseGitFaqRequest(CronExpressionValidatorMixin, IndexKnowledgeBaseRequest):
    link: str
    branch: str
    files_filter: Optional[str] = None
    setting_id: Optional[str] = None
    embedding_model: Optional[str] = None
    cron_expression: Optional[str] = None


class UpdateKnowledgeBaseGitFaqRequest(CronExpressionValidatorMixin, BaseModel):
    name: str = Field(min_length=1, max_length=500)
    project_name: str
    description: Optional[str] = None
    project_space_visible: Optional[bool] = None
    new_project_name: Optional[str] = None  # Field to support project change
    guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None
    cron_expression: Optional[str] = None
    # Source fields: editable only together with full_reindex=true
    link: Optional[str] = None
    branch: Optional[str] = None
    files_filter: Optional[str] = None
    setting_id: Optional[str] = None
    embedding_model: str | None = None


class UpdateIndexRequest(CronExpressionValidatorMixin, BaseModel):
    name: Optional[str] = None
    description: Optional[str] = Field(max_length=500, default="")
    prompt: Optional[str] = None
    embeddingsModel: Optional[str] = None
    projectSpaceVisible: Optional[bool] = True
    docsGeneration: Optional[bool] = False
    branch: Optional[str] = None
    link: Optional[str] = None
    filesFilter: Optional[str] = Field(default="")
    setting_id: Optional[str] = None
    project_name: Optional[str] = None
    new_project_name: Optional[str] = None  # New field to support project change
    guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None
    cron_expression: Optional[str] = None


class ReIndexKnowledgeBaseRequest(BaseModel):
    name: str = Field(min_length=1, max_length=500)
    project_name: str
    description: Optional[str] = None
    project_space_visible: Optional[bool] = None


class UpdateKnowledgeBaseGoogleRequest(CronExpressionValidatorMixin, BaseModel):
    name: str = Field(min_length=1, max_length=500)
    project_name: str
    description: Optional[str] = None
    project_space_visible: Optional[bool] = None
    new_project_name: Optional[str] = None  # Field to support project change
    guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None
    cron_expression: Optional[str] = None
    embedding_model: str | None = None


class UpdateKnowledgeBaseFilesRequest(BaseModel):
    name: str = Field(min_length=1, max_length=500)
    project_name: str
    description: Optional[str] = None
    project_space_visible: Optional[bool] = None
    new_project_name: Optional[str] = None  # Field to support project change
    guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None


# Always rejected, whatever file_loader.excluded_extensions holds: video cannot be indexed, so no config may allow it.
_BASELINE_EXCLUDED_FILE_EXTENSIONS = frozenset({"mp4"})


def _excluded_file_extensions() -> set[str]:
    """Baseline exclusions plus the normalised (lowercase, no leading dot) file_loader.excluded_extensions."""
    configured = FILE_CONFIG.excluded_extensions
    if not isinstance(configured, list | tuple | set):
        return set(_BASELINE_EXCLUDED_FILE_EXTENSIONS)
    return _BASELINE_EXCLUDED_FILE_EXTENSIONS | {
        e.strip().lower().lstrip(".") for e in configured if isinstance(e, str) and e.strip().lstrip(".")
    }


def excluded_filenames(names: Iterable[str | None]) -> list[tuple[str | None, str]]:
    """``(name, extension)`` of every name whose extension is excluded in file_loader config.

    Shared by the upload validator and the update check on retained files, so both apply one policy.
    """
    disallowed = _excluded_file_extensions()
    # Strip surrounding whitespace so 'clip.mp4 ' cannot dodge the extension check
    return [
        (name, get_file_extension((name or "").strip()))
        for name in names
        if get_file_extension((name or "").strip()).lower() in disallowed
    ]


def excluded_extensions_message(offending: list[tuple[str | None, str]]) -> str:
    """User-facing text for the names returned by :func:`excluded_filenames`."""
    names = ", ".join(str(name) for name, _ in offending)
    extensions = ", ".join(f".{ext}" for ext in sorted({ext for _, ext in offending}))
    return f"Files with extension {extensions} are not supported and cannot be indexed: {names}."


def validate_files_not_disallowed(files):
    """Reject the whole request when any new file has an extension excluded in file_loader config."""
    if files is None:
        return files
    offending = excluded_filenames(f.filename for f in files)
    if offending:
        raise RequestValidationError(
            [{"loc": ["files"], "msg": excluded_extensions_message(offending), "type": "value_error"}]
        )
    return files


class UpdateKnowledgeBaseFileRequest(BaseModel):
    """Form-based request for PUT /index/knowledge_base/file.

    Supports metadata-only updates and file changes (additions/removals).
    Non-UploadFile fields are passed as query parameters when used with Depends().
    """

    name: str = Field(min_length=1, max_length=500)
    project_name: str
    uploaded_files: Optional[str] = None  # JSON-encoded List[str] of filenames to keep
    description: Optional[str] = None
    project_space_visible: Optional[bool] = None
    new_project_name: Optional[str] = None
    guardrail_assignments: Optional[str] = None  # JSON-encoded list of GuardrailAssignmentItem
    files: Optional[List[UploadFile]] = None  # new files to add
    csv_separator: Optional[str] = None
    csv_start_row: Optional[int] = None
    csv_rows_per_document: Optional[int] = 1
    embedding_model: Optional[str] = None
    include_email_attachments: bool = True

    @field_validator("files")
    @classmethod
    def validate_files_count(cls, files: Optional[List[UploadFile]]) -> Optional[List[UploadFile]]:
        # Format first, in the first validator on `files`: an unsupported file must not be reported as a count or
        # size problem the caller could "fix" by sending less
        validate_files_not_disallowed(files)
        if files and len(files) > config.FILE_DATASOURCE_MAX_UPLOAD_COUNT:
            raise RequestValidationError(
                [
                    {
                        "loc": ["files"],
                        "msg": f"Too many files. Maximum count is {config.FILE_DATASOURCE_MAX_UPLOAD_COUNT}",
                        "type": "value_error",
                    }
                ]
            )
        return files

    @field_validator("files")
    @classmethod
    def validate_files_sizes(cls, files: Optional[List[UploadFile]]) -> Optional[List[UploadFile]]:
        total_size = sum(file.size or 0 for file in files or [])
        if total_size > config.FILE_DATASOURCE_MAX_UPLOAD_TOTAL_SIZE:
            raise RequestValidationError(
                [
                    {
                        "loc": ["files"],
                        "msg": (
                            "Total upload size too large. Maximum combined size is "
                            f"{config.FILE_DATASOURCE_MAX_UPLOAD_TOTAL_SIZE} bytes"
                        ),
                        "type": "value_error",
                    }
                ]
            )
        for file in files or []:
            if (file.size or 0) > config.FILES_STORAGE_MAX_UPLOAD_SIZE:
                raise RequestValidationError(
                    [
                        {
                            "loc": ["files"],
                            "msg": f"File too large. Maximum size is {config.FILES_STORAGE_MAX_UPLOAD_SIZE} bytes",
                            "type": "value_error",
                        }
                    ]
                )
        return files


class UpdateKnowledgeBaseConfluenceRequest(CronExpressionValidatorMixin, BaseModel):
    name: str = Field(min_length=1, max_length=500)
    project_name: str
    description: Optional[str] = None
    project_space_visible: Optional[bool] = None
    cql: Optional[str] = None
    setting_id: Optional[str] = None
    embedding_model: Optional[str] = None
    new_project_name: Optional[str] = None  # Field to support project change
    guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None
    cron_expression: Optional[str] = None


class UpdateKnowledgeBaseJiraRequest(CronExpressionValidatorMixin, BaseModel):
    name: str = Field(min_length=1, max_length=500)
    jql: str
    project_name: str
    setting_id: Optional[str] = None
    embedding_model: str | None = None
    new_project_name: Optional[str] = None  # Field to support project change

    description: str = Field(default="", max_length=500)
    project_space_visible: Optional[bool] = None
    guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None
    cron_expression: Optional[str] = None
    custom_fields: list[str] | None = None


class UpdateKnowledgeBaseXrayRequest(CronExpressionValidatorMixin, BaseModel):
    name: str = Field(min_length=1, max_length=500)
    jql: str
    project_name: str
    setting_id: Optional[str] = None
    embedding_model: str | None = None
    new_project_name: Optional[str] = None  # Field to support project change

    description: str = Field(default="", max_length=500)
    project_space_visible: Optional[bool] = None
    guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None
    cron_expression: Optional[str] = None


class UpdateKnowledgeBaseAzureDevOpsWikiRequest(CronExpressionValidatorMixin, BaseModel):
    name: str = Field(min_length=1, max_length=500)
    wiki_query: str = ''
    wiki_name: Optional[str] = None
    project_name: str
    setting_id: Optional[str] = None
    embedding_model: str | None = None
    new_project_name: Optional[str] = None  # Field to support project change

    description: str = Field(default="", max_length=500)
    project_space_visible: Optional[bool] = None
    guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None
    cron_expression: Optional[str] = None


class UpdateKnowledgeBaseXWikiRequest(CronExpressionValidatorMixin, BaseModel):
    name: str = Field(min_length=1, max_length=500)
    space: Optional[Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]] = None
    wiki: Optional[Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]] = None
    project_name: str
    setting_id: Optional[str] = None
    embedding_model: str | None = None
    new_project_name: Optional[str] = None  # Field to support project change

    description: str = Field(default="", max_length=500)
    project_space_visible: Optional[bool] = None
    guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None
    cron_expression: Optional[str] = None


class UpdateKnowledgeBaseAzureDevOpsWorkItemRequest(CronExpressionValidatorMixin, BaseModel):
    name: str = Field(min_length=1, max_length=500)
    wiql_query: str = ""
    project_name: str
    setting_id: Optional[str] = None
    embedding_model: str | None = None
    new_project_name: Optional[str] = None  # Field to support project change

    description: str = Field(default="", max_length=500)
    project_space_visible: Optional[bool] = None
    guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None
    cron_expression: Optional[str] = None


class UpdateKnowledgeBaseSharePointRequest(CronExpressionValidatorMixin, BaseModel):
    name: str = Field(min_length=1, max_length=500)
    project_name: str
    site_url: Optional[str] = None
    include_pages: Optional[bool] = None
    include_documents: Optional[bool] = None
    include_lists: Optional[bool] = None
    max_file_size_mb: Optional[int] = Field(default=None, gt=0, le=500)
    setting_id: Optional[str] = None
    new_project_name: Optional[str] = None  # Field to support project change
    description: Optional[str] = None
    project_space_visible: Optional[bool] = None
    embedding_model: Optional[str] = None
    guardrail_assignments: Optional[List[GuardrailAssignmentItem]] = None
    cron_expression: Optional[str] = None
    files_filter: Optional[str] = Field(
        default=None,
        description=(
            "Multi-line filter. Lines starting with '/' or a SharePoint URL scope traversal to that folder; "
            "other lines are gitignore-style file name patterns. "
            "Omit or set to null to keep the stored value; set to empty string to clear."
        ),
    )
    auth_type: Optional[Literal["integration", "oauth_codemie", "oauth_custom"]] = None
    access_token: Optional[str] = None  # OAuth delegated token for this reindex run
    oauth_client_id: Optional[str] = None  # Custom Azure app client ID (oauth_custom only)
    oauth_tenant_id: str | None = None  # Azure AD tenant ID for single-tenant custom apps
    read_only: bool | None = None  # None keeps the stored value

    @field_validator("site_url")
    @classmethod
    def validate_site_url(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith(_HTTPS_SCHEME):
            raise ValueError(_SITE_URL_SCHEME_ERROR)
        return v


class IndexKnowledgeBaseFileTypes(Enum):
    PDF = 'pdf'
    TXT = 'txt'
    CSV = 'csv'
    XML = 'xml'
    PPTX = 'pptx'
    DOCX = 'docx'
    XLSX = 'xlsx'
    XLSB = 'xlsb'
    HTML = 'html'
    EPUB = 'epub'
    IPYNB = 'ipynb'
    MSG = 'msg'
    EML = 'eml'
    YAML = 'yaml'
    YML = 'yml'
    JSON = 'json'
    ZIP = 'zip'
    AUDIO = 'mp3'
    IMAGE = 'jpg'
    JPEG = 'jpeg'
    PNG = 'png'
    GIF = 'gif'
    VSDX = 'vsdx'

    @classmethod
    def values(cls):
        return [item.value for item in cls]

    @classmethod
    def image_extensions(cls) -> frozenset[str]:
        return frozenset({cls.IMAGE.value, cls.JPEG.value, cls.PNG.value, cls.GIF.value})


class IndexKnowledgeBaseFileRequest(IndexKnowledgeBaseRequest):
    files: list[UploadFile]
    csv_separator: str | None = None
    csv_start_row: int | None = None
    csv_rows_per_document: int | None = 1
    embedding_model: str | None = None
    guardrail_assignments: Optional[str] = None  # noqa: UP007 -- json encoded list of GuardrailAssignmentItem
    include_email_attachments: bool = True

    MIN_FILE_COUNT: ClassVar[int] = 1

    @field_validator("files")
    def validate_files_count(cls, files):
        # Format first, in the first validator on `files`: an unsupported file must not be reported as a count or
        # size problem the caller could "fix" by sending less
        validate_files_not_disallowed(files)
        if len(files) < cls.MIN_FILE_COUNT:
            raise RequestValidationError(
                [
                    {
                        "loc": ["files"],
                        "msg": f"Too few files. Minimum count is {cls.MIN_FILE_COUNT}",
                        "type": "value_error",
                    }
                ]
            )

        if len(files) > config.FILE_DATASOURCE_MAX_UPLOAD_COUNT:
            raise RequestValidationError(
                [
                    {
                        "loc": ["files"],
                        "msg": f"Too many files. Maximum count is {config.FILE_DATASOURCE_MAX_UPLOAD_COUNT}",
                        "type": "value_error",
                    }
                ]
            )
        return files

    @staticmethod
    def check_json_fields(loaded_content: list[dict[str, str]]):
        for d in loaded_content:
            if "content" not in d:
                raise KeyError("missing 'content' key")
            if "metadata" not in d:
                raise KeyError("missing 'metadata' key")

    @field_validator("files")
    def validate_files_sizes(cls, files):
        total_size = sum(file.size or 0 for file in files)
        if total_size > config.FILE_DATASOURCE_MAX_UPLOAD_TOTAL_SIZE:
            raise RequestValidationError(
                [
                    {
                        "loc": ["files"],
                        "msg": (
                            "Total upload size too large. Maximum combined size is "
                            f"{format_file_size(config.FILE_DATASOURCE_MAX_UPLOAD_TOTAL_SIZE)}"
                        ),
                        "type": "value_error",
                    }
                ]
            )
        for file in files:
            if (file.size or 0) > config.FILES_STORAGE_MAX_UPLOAD_SIZE:
                raise RequestValidationError(
                    [
                        {
                            "loc": ["files"],
                            "msg": (
                                f"File too large. Maximum size is "
                                f"{format_file_size(config.FILES_STORAGE_MAX_UPLOAD_SIZE)}"
                            ),
                            "type": "value_error",
                        }
                    ]
                )
            is_image = get_file_extension(file.filename or "") in IndexKnowledgeBaseFileTypes.image_extensions()
            if is_image and (file.size or 0) > config.IMAGE_INDEXING_MAX_SIZE_BYTES:
                raise RequestValidationError(
                    [
                        {
                            "loc": ["files"],
                            "msg": (
                                f"Image file '{file.filename}' is too large. "
                                f"Maximum size for images is {format_file_size(config.IMAGE_INDEXING_MAX_SIZE_BYTES)}"
                            ),
                            "type": "value_error",
                        }
                    ]
                )

        return files


class GetIndexInfoIDResponse(BaseModel):
    id: str
