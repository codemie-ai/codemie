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

import yaml
from datetime import datetime
from typing import Any, List, Optional, cast

from sqlalchemy import ColumnElement, inspect as sa_inspect

from langgraph.pregel._retry import RetryPolicy
from pydantic import BaseModel, Field, PrivateAttr, ValidationError, computed_field, model_validator

from codemie.configs import config, logger
from codemie.core.ability import Ability, Owned, Action
from codemie.workflows.placeholders import (
    substitute_placeholders_for_yaml_load,
    restore_sentinels_in_obj,
    extract_placeholder_names,
)
from codemie.core.constants import DEMO_PROJECT
from codemie.core.exceptions import ExtendedHTTPException, NotFoundException
from codemie.core.models import UserEntity
from codemie.rest_api.models.base import (
    CommonBaseModel,
    BaseModelWithSQLSupport,
    PydanticType,
    PydanticListType,
)
from codemie.rest_api.models.guardrail import GuardrailAssignmentItem
from codemie.rest_api.security.user import User
from codemie.service.workflow_icon_service import WorkflowIconService
from codemie_tools.base.file_object import FileObject
from codemie.service.headroom.models import HeadroomOverride
from codemie.core.workflow_models.constants import (
    RETRY_POLICY_DEFAULT_BACKOFF_FACTOR,
    RETRY_POLICY_DEFAULT_INITIAL_INTERVAL,
    RETRY_POLICY_DEFAULT_MAX_ATTEMPTS,
    RETRY_POLICY_DEFAULT_MAX_INTERVAL,
)
from codemie.core.workflow_models.workflow_conversation_starters import (
    normalize_conversation_starters,
    parse_yaml_conversation_starters,
)
from codemie.core.workflow_models.workflow_models import (
    CustomWorkflowNode,
    WorkflowPoolConfig,
    WorkflowState,
    WorkflowTool,
    WorkflowMode,
    WorkflowAssistant,
    WorkflowRetryPolicy,
)
from codemie.core.workflow_models.workflow_pool_storage import POOL_ENABLED_PREDICATE
from sqlmodel import Field as SQLField, Column, Index, text, Session, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy import Text


class YamlConfigHistory(BaseModel):
    yaml_config: str
    date: datetime
    created_by: UserEntity | None = None
    change_notes: str | None = None


class BedrockFlowData(BaseModel):
    bedrock_flow_id: str
    bedrock_flow_alias_id: str
    bedrock_aws_settings_id: str


class WorkflowConfigBase(CommonBaseModel, Owned):
    assistants: List[WorkflowAssistant] | None = SQLField(
        default_factory=list, sa_column=Column(PydanticListType(WorkflowAssistant))
    )
    custom_nodes: List[CustomWorkflowNode] | None = SQLField(
        default_factory=list, sa_column=Column(PydanticListType(CustomWorkflowNode))
    )
    created_by: UserEntity | None = SQLField(default=None, sa_column=Column(PydanticType(UserEntity)))
    tools: List[WorkflowTool] | None = SQLField(default_factory=list, sa_column=Column(PydanticListType(WorkflowTool)))
    description: str
    start_hint: str | None = None
    icon_url: str | None = None
    mode: WorkflowMode = WorkflowMode.SEQUENTIAL
    name: str
    type: str | None = None
    project: str = SQLField(default=DEMO_PROJECT, index=True)
    shared: bool = SQLField(default=True, index=True)
    states: List[WorkflowState] | None = SQLField(
        default_factory=list, sa_column=Column(PydanticListType(WorkflowState))
    )
    schema_url: str | None = None
    supervisor_prompt: str | None = None
    updated_by: UserEntity | None = SQLField(default=None, sa_column=Column(PydanticType(UserEntity)))
    user_abilities: List[Action] | None = SQLField(default_factory=list, sa_column=Column(JSONB))
    yaml_config: str | None = None
    yaml_config_history: List[YamlConfigHistory] = SQLField(
        default_factory=list, sa_column=Column(PydanticListType(YamlConfigHistory))
    )

    tokens_limit_before_summarization: int | None = None
    retry_policy: WorkflowRetryPolicy = SQLField(default=None, sa_column=Column(PydanticType(WorkflowRetryPolicy)))
    messages_limit_before_summarization: int | None = None
    enable_summarization_node: bool | None = True
    recursion_limit: int | None = None
    max_concurrency: int | None = None
    verbose: bool | None = True  # Write thoughts or not
    max_iteration_key_output_limit: int | None = 200
    are_tools_migrated: bool | None = None
    bedrock: BedrockFlowData | None = SQLField(default=None, sa_column=Column(PydanticType(BedrockFlowData)))
    meta_config: str | None = SQLField(default=None, sa_column=Column(Text))
    is_global: bool = SQLField(default=False)
    categories: list[str] = SQLField(default_factory=list, sa_column=Column(JSONB))
    conversation_starters: list[str] = SQLField(default_factory=list, sa_column=Column(JSONB))
    unique_users_count: int = SQLField(default=0)
    pool_config: WorkflowPoolConfig | None = SQLField(default=None, sa_column=Column(PydanticType(WorkflowPoolConfig)))
    headroom_config: HeadroomOverride | None = SQLField(default=None, sa_column=Column(PydanticType(HeadroomOverride)))
    max_nesting_level: int | None = SQLField(default=None)

    # Custom PostgreSQL indexes
    __table_args__ = (
        Index("ix_workflows_pool_enabled", "id", postgresql_where=text(POOL_ENABLED_PREDICATE)),
        Index('ix_workflows_created_by_user_id', text("(created_by->>'user_id')")),
        Index('ix_workflows_update_date', 'update_date'),
        Index('ix_workflows_name', "name", postgresql_using='gin', postgresql_ops={"name": "gin_trgm_ops"}),
        Index(
            'ix_workflows_description',
            "description",
            postgresql_using='gin',
            postgresql_ops={"description": "gin_trgm_ops"},
        ),
        Index(
            'ix_workflows_bedrock_aws_settings_id',
            text("(bedrock->>'bedrock_aws_settings_id')"),
            postgresql_using='btree',
        ),
        Index(
            'uq_workflows_bedrock_settings_flow_unique',
            text("(bedrock->>'bedrock_aws_settings_id')"),
            text("(bedrock->>'bedrock_flow_id')"),
            text("(bedrock->>'bedrock_flow_alias_id')"),
            unique=True,
            postgresql_where=text(
                "(bedrock->>'bedrock_aws_settings_id') IS NOT NULL AND "
                "(bedrock->>'bedrock_flow_id') IS NOT NULL AND "
                "(bedrock->>'bedrock_flow_alias_id') IS NOT NULL"
            ),
        ),
        Index("ix_workflows_is_global", "is_global"),
        Index("ix_workflows_categories", "categories", postgresql_using="gin"),
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_categories_null(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("categories") is None:
            data["categories"] = []
        return data

    @model_validator(mode="before")
    @classmethod
    def _normalize_conversation_starters(cls, data: Any) -> Any:
        if isinstance(data, dict):
            starters = data.get("conversation_starters")
            if starters is None:
                data["conversation_starters"] = []
            else:
                data["conversation_starters"] = normalize_conversation_starters(starters)
        return data

    def __init__(self, **data):
        # Handle retry_policy before SQLModel initialization
        if (
            'retry_policy' not in data
            or data['retry_policy'] is None
            or (isinstance(data['retry_policy'], str) and data['retry_policy'].lower() == 'none')
        ):
            data['retry_policy'] = {}
        super().__init__(**data)

    @computed_field(return_type=Optional[List[GuardrailAssignmentItem]])
    @property
    def guardrail_assignments(self) -> List[GuardrailAssignmentItem] | None:
        """
        Transient guardrail_assignments field - not stored in database

        ! Get object request scope only !
        """
        return getattr(self, '_guardrail_assignments', None)

    @guardrail_assignments.setter
    def guardrail_assignments(self, value: List[GuardrailAssignmentItem] | None):
        self._guardrail_assignments = value

    @classmethod
    def from_yaml(cls, yaml_obj: str | dict, *_args, **kwargs):
        """Instantiate a WorkflowConfig object from a YAML string"""
        try:
            yaml_dict = yaml.safe_load(yaml_obj) if isinstance(yaml_obj, str) else yaml_obj
            name = yaml_dict.get('name')
            description = yaml_dict.get('description')
            start_hint = yaml_dict.get('start_hint')
            conversation_starters = parse_yaml_conversation_starters(yaml_dict.get('conversation_starters'))
            mode = yaml_dict.get('mode')
            yaml_config = yaml_dict.get("execution_config", {})
            assistants = yaml_config.get('assistants', [])
            tools = yaml_config.get('tools', [])
            custom_nodes = yaml_config.get('custom_nodes', [])
            states = yaml_config.get('states', [])
            retry_policy = yaml_config.get('retry_policy')
            messages_limit_before_summarization = yaml_config.get('messages_limit_before_summarization')
            tokens_limit_before_summarization = yaml_config.get('tokens_limit_before_summarization')
            workflow_type = yaml_config.get('type')
            enable_summarization_node = yaml_config.get('enable_summarization_node', False)
            icon_url = yaml_dict.get('icon_url', None)
            verbose = yaml_dict.get('verbose', True)
            max_iteration_key_output_limit = yaml_config.get('max_iteration_key_output_limit', 200)

            return cls(
                name=name,
                description=description,
                start_hint=start_hint,
                conversation_starters=conversation_starters,
                icon_url=icon_url,
                mode=mode,
                yaml_config=yaml.safe_dump(yaml_config),
                assistants=assistants,
                custom_nodes=custom_nodes,
                tools=tools,
                states=states,
                retry_policy=retry_policy,
                messages_limit_before_summarization=messages_limit_before_summarization,
                tokens_limit_before_summarization=tokens_limit_before_summarization,
                type=workflow_type,
                enable_summarization_node=enable_summarization_node,
                verbose=verbose,
                max_iteration_key_output_limit=max_iteration_key_output_limit,
                **kwargs,
            )
        except ValidationError:
            logger.error(f"Workflow config is invalid. Yaml: {yaml_obj}", exc_info=True)
            return None
        except yaml.YAMLError:
            logger.error(f"Error parsing YAML codemie.core.workflow. Yaml: {yaml_obj}", exc_info=True)
            return None

    def derive_columns_from_yaml_if_stale(self, is_new: bool = False) -> bool:
        """Re-derive `assistants`, `tools` and the other parsed columns from `yaml_config` when they are stale.

        The parsed columns are stale when the YAML is new or has changed and the writer did not set
        `assistants` or `tools` itself (a writer that parsed, or sent parsed lists, has already changed them,
        so they are left alone). Returns True when the columns were re-derived. Raises whatever
        `parse_execution_config` raises when the stored YAML parses but no longer validates: a caller that
        writes many workflows in one transaction must catch it per workflow.
        """
        if not self.yaml_config:
            return False
        if is_new:
            if self.assistants or self.tools:
                return False
        else:
            attrs = sa_inspect(self).attrs
            if (
                not attrs["yaml_config"].history.has_changes()
                or attrs["assistants"].history.has_changes()
                or attrs["tools"].history.has_changes()
            ):
                return False
        self.parse_execution_config()
        return True

    def parse_execution_config(self):
        if not self.yaml_config:
            logger.error(
                f"Parse execution config failed for {self.name}. "
                f"execution_config section is absent in {self.yaml_config}"
            )
            return
        yaml_data = yaml.safe_load(self.yaml_config) or {}

        self.assistants = [
            WorkflowAssistant(**{**assistant_data, "skill_ids": assistant_data.get("skill_ids") or []})
            for assistant_data in yaml_data.get("assistants", [])
        ]
        self.custom_nodes = [CustomWorkflowNode(**tool_data) for tool_data in yaml_data.get("custom_nodes", [])]
        self.tools = [WorkflowTool(**tool_data) for tool_data in yaml_data.get("tools", [])]

        if "states" in yaml_data:
            self.states = []
            for state_data in yaml_data["states"]:
                new_state = WorkflowState(**state_data)
                retry_policy = state_data.get("retry_policy", {})
                new_state.retry_policy = WorkflowRetryPolicy(**retry_policy)
                self.states.append(new_state)

        self.retry_policy = WorkflowRetryPolicy(**yaml_data.get("retry_policy", {}))

        self.messages_limit_before_summarization = yaml_data.get("messages_limit_before_summarization")
        self.tokens_limit_before_summarization = yaml_data.get("tokens_limit_before_summarization")
        self.type = yaml_data.get("type", 'generic')
        self.enable_summarization_node = yaml_data.get("enable_summarization_node", True)
        self.recursion_limit = yaml_data.get("recursion_limit", None)
        self.max_concurrency = yaml_data.get("max_concurrency", None)
        self.verbose = yaml_data.get("verbose", True)
        self.max_iteration_key_output_limit = yaml_data.get("max_iteration_key_output_limit", 200)
        pool_cfg = yaml_data.get("pool_config")
        self.pool_config = WorkflowPoolConfig(**pool_cfg) if pool_cfg else None
        headroom_cfg = yaml_data.get("headroom")
        self.headroom_config = HeadroomOverride(**headroom_cfg) if headroom_cfg else None
        self.max_nesting_level = yaml_data.get("max_nesting_level")

    def get_max_concurrency(self):
        """Get the maximum concurrency for the codemie.core.workflow based on the configuration"""
        if self.max_concurrency is None:
            return config.WORKFLOW_DEFAULT_CONCURRENCY

        if self.max_concurrency > config.WORKFLOW_MAX_CONCURRENCY:
            return config.WORKFLOW_MAX_CONCURRENCY

        if self.max_concurrency < 1:
            return 1

        return self.max_concurrency

    def get_effective_retry_policy(self, state: WorkflowState) -> RetryPolicy:
        effective_policy = WorkflowConfigBase._get_default_retry_policy().model_dump()
        workflow_retry_policy = self.retry_policy.model_dump(exclude_none=True)
        state_retry_policy = state.retry_policy.model_dump(exclude_none=True)
        effective_policy.update(workflow_retry_policy)
        effective_policy.update(state_retry_policy)
        retry_policy = RetryPolicy(**effective_policy, retry_on=WorkflowRetryPolicy.custom_retry_on)
        return retry_policy

    @staticmethod
    def _get_default_retry_policy() -> WorkflowRetryPolicy:
        return WorkflowRetryPolicy(
            initial_interval=RETRY_POLICY_DEFAULT_INITIAL_INTERVAL,
            backoff_factor=RETRY_POLICY_DEFAULT_BACKOFF_FACTOR,
            max_interval=RETRY_POLICY_DEFAULT_MAX_INTERVAL,
            max_attempts=RETRY_POLICY_DEFAULT_MAX_ATTEMPTS,
        )

    def is_owned_by(self, user: User):
        return self.created_by.user_id == user.id

    def is_managed_by(self, user: User):
        return self.project in user.admin_project_names

    def is_shared_with(self, user: User) -> bool:
        if self.is_global:
            return True
        return self.project in user.project_names and self.shared


INVALID_WORKFLOW_ICON_MESSAGE = "Invalid workflow icon"


class WorkflowConfig(BaseModelWithSQLSupport, WorkflowConfigBase, table=True):
    __tablename__ = "workflows"

    # The YAML text exactly as a client sent it, kept only so validation errors can point at the lines the client
    # sees: yaml_config itself is rewritten from the parsed objects before validation. Never persisted.
    _source_yaml_config: str | None = PrivateAttr(default=None)

    def update(
        self,
        refresh=False,
        validate=True,
        yaml_config_history: List[YamlConfigHistory] | None = None,
    ):
        current = self.__class__.find_by_id(self.id)
        if current is None:
            raise NotFoundException(f"WorkflowConfig {self.id} not found")

        self.yaml_config_history = (
            yaml_config_history if yaml_config_history is not None else current.yaml_config_history
        )
        return super().update(refresh=refresh, validate=validate)

    @classmethod
    def delete(cls, workflow_id: str):
        workflow = cls.find_by_id(workflow_id)
        if workflow:
            return BaseModelWithSQLSupport.delete(workflow)
        return {"status": "not found"}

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
    def get_ids_by_names(cls, names: List[str]) -> List[tuple[str, str]]:
        """Every live `(id, name)` pair whose name is one of `names` - the directory read behind the
        name-keyed analytics tables.

        Names are neither unique nor immutable, so one name may come back with several ids and a
        caller decides what that means; this only reports what is live. Projected to the two columns
        rather than loading whole rows, because the caller hands in every bucket a table formed.
        """
        with Session(cls.get_engine()) as session:
            statement = select(cls.id, cls.name).where(cls.name.in_(names))  # type: ignore[arg-type]
            return [tuple(row) for row in session.exec(statement).all()]

    @classmethod
    def get_by_icon_url(cls, icon_url: str) -> list[WorkflowConfig]:
        """All workflows whose icon_url is this exact URL; duplicated workflows share one icon."""
        with Session(cls.get_engine()) as session:
            statement = select(cls).where(cls.icon_url == icon_url)
            return session.exec(statement).all()

    @classmethod
    def validate_icon_url(cls, icon_url: str | None, user: User) -> str | None:
        """Validate an icon_url and return the value to store.

        External URLs are returned unchanged. A stored-file URL must belong to the storage bucket and name an
        existing workflow icon; it is returned in canonical form so the lookup in get_by_icon_url always matches it.
        An icon already referenced by workflows must be readable by the saving user through at least one of them.
        """
        if not icon_url:
            return icon_url
        try:
            file_object = FileObject.from_encoded_url(icon_url)
        except Exception:
            return icon_url
        if file_object.owner != config.CODEMIE_STORAGE_BUCKET_NAME:
            raise ExtendedHTTPException(
                code=400,
                message=INVALID_WORKFLOW_ICON_MESSAGE,
                details="Icon must be an external URL or a workflow icon uploaded through this service",
            )
        if not WorkflowIconService.exists(icon_url):
            raise ExtendedHTTPException(
                code=400,
                message=INVALID_WORKFLOW_ICON_MESSAGE,
                details="The referenced icon file was not found",
            )
        canonical_url = file_object.to_encoded_url()
        referencing = cls.get_by_icon_url(canonical_url)
        if referencing and not any(Ability(user).can(Action.READ, wf) for wf in referencing):
            raise ExtendedHTTPException(
                code=400,
                message=INVALID_WORKFLOW_ICON_MESSAGE,
                details="The referenced icon is not available to this user",
            )
        return canonical_url

    @classmethod
    def is_not_global_filter(cls) -> ColumnElement[bool]:
        return cast(ColumnElement[bool], cls.is_global == False)  # noqa: E712

    @classmethod
    def is_global_filter(cls) -> ColumnElement[bool]:
        return cast(ColumnElement[bool], cls.is_global == True)  # noqa: E712


class WorkflowConfigTemplate(WorkflowConfigBase):
    slug: str
    video_link: str | None = None
    required_variables: list[str] = Field(default_factory=list)
    template_source: str = Field(default="", exclude=True)

    @classmethod
    def from_yaml(cls, yaml_str: str) -> WorkflowConfigTemplate | None:
        """Initialize from YAML with Link to video"""
        try:
            preprocessed, sentinel_map = substitute_placeholders_for_yaml_load(yaml_str)
            yaml_dict = yaml.safe_load(preprocessed)
            if not isinstance(yaml_dict, dict):
                logger.warning("Failed to load workflow template from YAML: top-level value is not a mapping.")
                return None
            if sentinel_map:
                yaml_dict = restore_sentinels_in_obj(yaml_dict, sentinel_map)
            execution_config = yaml_dict.get("execution_config", {})
            if not isinstance(execution_config, dict):
                logger.warning("Failed to load workflow template from YAML: execution_config is not a mapping.")
                return None
            template = super().from_yaml(
                yaml_dict,
                slug=yaml_dict.get('slug'),
                video_link=yaml_dict.get('video_link'),
            )
            if template is not None:
                template.template_source = yaml_str
                template.required_variables = extract_placeholder_names(yaml_str)
                return template

            required_variables = extract_placeholder_names(yaml_str)
            if not required_variables:
                return None
            return cls.model_construct(
                name=yaml_dict.get("name", ""),
                description=yaml_dict.get("description", ""),
                start_hint=yaml_dict.get("start_hint"),
                conversation_starters=parse_yaml_conversation_starters(yaml_dict.get("conversation_starters")),
                icon_url=yaml_dict.get("icon_url"),
                mode=yaml_dict.get("mode", WorkflowMode.SEQUENTIAL),
                yaml_config=yaml.safe_dump(execution_config),
                assistants=execution_config.get("assistants", []),
                custom_nodes=execution_config.get("custom_nodes", []),
                tools=execution_config.get("tools", []),
                states=execution_config.get("states", []),
                retry_policy=execution_config.get("retry_policy"),
                messages_limit_before_summarization=execution_config.get("messages_limit_before_summarization"),
                tokens_limit_before_summarization=execution_config.get("tokens_limit_before_summarization"),
                type=execution_config.get("type"),
                enable_summarization_node=execution_config.get("enable_summarization_node", False),
                verbose=yaml_dict.get("verbose", True),
                max_iteration_key_output_limit=execution_config.get("max_iteration_key_output_limit", 200),
                slug=yaml_dict.get("slug"),
                video_link=yaml_dict.get("video_link"),
                template_source=yaml_str,
                required_variables=required_variables,
            )
        except (yaml.YAMLError, ValidationError) as e:
            logger.warning(
                "Failed to load workflow template from YAML (invalid structure or field types): %s",
                e,
                exc_info=True,
            )
            return None


# headroom_config is intentionally not listed here: the editor reads it from the detail endpoint.
class WorkflowConfigListResponse(BaseModel):
    """Minimal response model for workflow list (excludes heavy fields for performance)"""

    id: str | None = None
    name: str
    description: str
    start_hint: str | None = None
    icon_url: str | None = None
    created_by: UserEntity | None = None
    updated_by: UserEntity | None = None
    project: str
    shared: bool
    mode: WorkflowMode
    type: str | None = None
    schema_url: str | None = None
    date: datetime | None = None
    update_date: datetime | None = None
    user_abilities: List[Action] | None = None
    is_global: bool = False
    categories: List[str] = Field(default_factory=list)
    conversation_starters: list[str] = Field(default_factory=list)
    unique_users_count: int = 0


class WorkflowListResponse(BaseModel):
    class Pagination(BaseModel):
        page: int
        pages: int
        total: int
        per_page: int

    data: list[WorkflowConfigBase] | list[WorkflowConfigListResponse]
    pagination: Pagination


# Registers the MCP projection-row listeners on every session (EPMCDME-16640).
from codemie.core.workflow_models import workflow_mcp_hook  # noqa: E402,F401
