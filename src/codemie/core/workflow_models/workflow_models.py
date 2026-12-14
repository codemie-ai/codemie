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

import ast
import httpx
import requests
from enum import Enum
from typing import Annotated, Any, List, Literal

from langgraph.types import default_retry_on
from litellm.exceptions import BadRequestError as LiteLLMBadRequestError
from pydantic import BaseModel, Field
from pydantic import field_validator, model_validator

from codemie_tools.base.errors import InvalidCredentialsError, TruncatedOutputError

from codemie.configs.llm_effort import EffortLevel
from codemie.core.workflow_models.workflow_conversation_starters import (
    ConversationStarters,
    validate_conversation_starters,
)
from codemie.core.exceptions import TaskException
from codemie.workflows.exceptions import EmptyIteratorError, IteratorInputNotFoundError
from codemie.rest_api.models.assistant import MCPServerDetails
from codemie.rest_api.models.guardrail import GuardrailAssignmentItem
from codemie.service.default_tool_names import DEFAULT_CONTEXT_TOOL_NAMES
from codemie.service.headroom.models import HeadroomOverride


class WorkflowMode(str, Enum):
    AUTONOMOUS = "Autonomous"  # Deprecated
    SEQUENTIAL = "Sequential"


class WorkflowErrorFormat(str, Enum):
    """Error format for workflow validation responses."""

    STRING = "string"
    JSON = "json"


class WorkflowAssistantTool(BaseModel):
    name: str
    integration_alias: str | None = None


class WorkflowAssistant(BaseModel):
    id: str | None = None
    assistant_id: str | None = None
    name: str | None = None
    model: str | None = None
    temperature: float | None = None
    effort: EffortLevel | None = None
    system_prompt: str | None = None
    limit_tool_output_tokens: int | None = Field(10000)
    tools: list[WorkflowAssistantTool] = Field(default_factory=list)
    datasource_ids: list[str] | None = Field(default_factory=list)
    exclude_extra_context_tools: bool = False
    mcp_servers: list[MCPServerDetails] = Field(default_factory=list)
    skill_ids: list[str] | None = Field(default_factory=list)
    disabled_context_tools: list[str] = Field(default_factory=list)
    headroom: HeadroomOverride | None = None

    @field_validator('disabled_context_tools')
    @classmethod
    def validate_disabled_context_tools(cls, value: list[str]) -> list[str]:
        invalid = {name for name in value or [] if name not in DEFAULT_CONTEXT_TOOL_NAMES}
        if invalid:
            raise ValueError(f"Unknown deselected default tools detected: {', '.join(sorted(invalid))}")
        return value or []

    @model_validator(mode='after')
    def validate_mcp_servers(cls, values: WorkflowAssistant) -> WorkflowAssistant:
        """Validate MCP server configurations"""
        for mcp_server in values.mcp_servers:
            if mcp_server.enabled:
                # Check if at least one configuration method is provided
                has_config = mcp_server.config is not None
                has_command = mcp_server.command is not None
                has_catalog_ref = mcp_server.mcp_config_id is not None

                if not (has_config or has_command or has_catalog_ref):
                    raise ValueError(
                        f"MCP server '{mcp_server.name}' is enabled but missing configuration. "
                        f"Please provide 'config', 'command', or 'mcp_config_id'."
                    )
        return values

    @model_validator(mode='after')
    def validate_temperature(cls, values: WorkflowAssistant) -> WorkflowAssistant:
        """Validate LLM temperature settings (if present)"""

        if values.temperature is None:
            return values

        if not isinstance(values.temperature, float):
            raise ValueError('Expected the temperature to be a float number in 0..2 range')

        if values.temperature < 0 or values.temperature > 2:
            raise ValueError(f"Temperature value should be 0..2, but set: '{values.temperature}'")

        return values


class WorkflowTool(BaseModel):
    id: str
    tool: str
    tool_args: dict | None = None
    integration_alias: str | None = None
    tool_result_json_pointer: str | None = None
    trace: bool = False
    mcp_server: MCPServerDetails | None = None
    resolve_dynamic_values_in_response: bool = False
    input_key: str | None = None
    tokens_size_limit: int | None = None
    # Hand the run's user input to the tool (code_executor exposes it as the USER_INPUT env var of that call).
    pass_user_input: bool = False
    # Tools a workspace script of this step may call, chosen like the tools of a workflow assistant: an alias pins the
    # integration, no alias means the automatic lookup. Only for the execute_workspace_script tool.
    tool_access: list[WorkflowAssistantTool] | None = None


class CustomWorkflowNode(BaseModel):
    id: str
    custom_node_id: str
    name: str | None = Field(default_factory=str)
    model: str | None = None
    system_prompt: str | None = None
    config: dict = Field(default_factory=dict)

    @model_validator(mode='before')
    def set_custom_node_id(cls, values: dict) -> dict:
        if not values.get('custom_node_id'):
            values['custom_node_id'] = values.get('id')
        return values

    @model_validator(mode='after')
    def validate_exclusive_filters(cls, values: CustomWorkflowNode) -> CustomWorkflowNode:
        if values.config.get("documents_filtering_pattern") and values.config.get("documents_filter"):
            raise ValueError("Only one of 'documents_filtering_pattern' or 'documents_filter' must be provided.")
        return values


def _validate_python_expression_syntax(expression: str) -> str:
    """Validate a workflow condition expression and auto-correct YAML-style booleans.

    Condition expressions are evaluated at runtime as Python. YAML/JSON-style
    boolean literals (true/false) would silently evaluate as undefined names at
    runtime, causing conditions to always fall through to 'otherwise'/'default'.
    This function auto-corrects them to Python-style True/False using AST
    transformation, so LLM-generated expressions with lowercase booleans work
    correctly rather than failing after multiple validation retries.
    """
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as e:
        raise ValueError(f"Invalid Python syntax in expression {expression!r}: {e.msg}") from e

    class _YamlBoolFixer(ast.NodeTransformer):
        def visit_Name(self, node: ast.Name) -> ast.AST:  # noqa: N802
            if node.id == "true":
                return ast.Constant(value=True)
            if node.id == "false":
                return ast.Constant(value=False)
            return node

    fixed_tree = _YamlBoolFixer().visit(tree)
    return ast.unparse(fixed_tree)


class WorkflowStateSwitchCondition(BaseModel):
    condition: str
    state_id: str

    @field_validator("condition")
    @classmethod
    def validate_condition_syntax(cls, value: str) -> str:
        return _validate_python_expression_syntax(value)


class WorkflowStateSwitch(BaseModel):
    cases: list[WorkflowStateSwitchCondition]
    default: str


class WorkflowStateCondition(BaseModel):
    expression: str
    then: str
    otherwise: str

    @field_validator("expression")
    @classmethod
    def validate_expression_syntax(cls, value: str) -> str:
        return _validate_python_expression_syntax(value)


class WorkflowNextState(BaseModel):
    state_id: str | None = None
    state_ids: list | None = None
    iter_key: str | None = None
    on_empty: Literal["fail", "continue"] = "continue"
    """
    Behavior when the iterator (iter_key) resolves an empty list.
    Default: "continue"

    - "continue": route to the first state after the iteration chain (the state following the last
      stage that shares this iter_key), so downstream states and the result finalizer still run.
    - "fail": fail the workflow execution with an explicit error.

    Has no effect without iter_key.
    """

    keep_history: bool = True  # Deprecated: Use include_in_llm_history instead
    override_task: bool = False
    condition: WorkflowStateCondition | None = None
    switch: WorkflowStateSwitch | None = None
    output_key: str | None = None

    # Context Store Configuration Flags
    store_in_context: bool = True
    """
    If true, the state outcome will be stored in the context store.
    Default: True

    When false, the state outcome will not be added to context_store,
    but may still be added to message history if include_in_llm_history is true.
    """

    include_in_llm_history: bool = True
    """
    If true, the state outcome from context store will be included in the
    message history sent to the LLM.
    Default: True

    When false, the outcome is stored in context but not sent to LLM.

    This replaces the deprecated keep_history field.
    """

    clear_prior_messages: bool = False
    """
    If true, all prior messages in the message history will be excluded
    from the message history sent to the LLM starting from this state.
    Default: False

    This effectively creates a "fresh start" for LLM context while preserving
    the full context_store for dynamic expression resolution.
    """

    clear_context_store: bool | Literal["keep_current"] = False
    """
    Controls context store clearing behavior after this state executes.

    Supported values:
    - False (default): Don't clear context store, merge new values with existing context
    - True: Clear entire context store (all keys removed). When the transition also sets output_key,
      the output key is written after the reset, so the store holds only {output_key: value}
    - "keep_current": Keep only new values from this state, discard all previous context

    This allows resetting the context while optionally preserving message history.
    The "keep_current" mode is useful when you want a fresh context without carrying
    forward old state, but still want to populate new values.
    """

    reset_keys_in_context_store: list[str] | None = None
    """
    List of specific keys to remove from the context store during state transition.
    Default: None (no keys are reset)

    When specified, only the listed keys will be removed from the context store,
    while all other keys remain preserved. This provides granular control over
    context cleanup without clearing the entire store.

    Keys that don't exist in the context store are silently ignored.
    If a reset key is also present in the current state's output, it will be
    re-added with the new value.

    Example:
        reset_keys_in_context_store: ["temp_data", "intermediate_result"]
        # Only removes "temp_data" and "intermediate_result", keeps all other keys
    """

    include_in_iterator_context: list[str] = Field(default=["*"])
    """
    Whitelist of context store keys to copy into each iterator branch (iter_key).
    Default: ["*"] — copies the entire context store (backward-compatible).

    Use specific keys to prevent large data from being duplicated across N branches,
    which would cause the LangGraph checkpoint to exceed PostgreSQL JSONB size limits.
    Only the listed keys will be present in each branch's context_store copy.
    The parent context store is not affected.

    Example:
        include_in_iterator_context: ["current_goal", "channel", "jira_project_key"]
        # Branches only get small metadata; review_batches stays in parent store only.
    """

    append_to_context: bool = False
    """
    If true, all values written to context_store by this state are accumulated
    as a list instead of overwriting the existing value.
    Default: False (standard overwrite semantics)

    Useful for parallel iterations via iter_key where multiple branches write
    to the same keys and all results must be preserved.

    Example:
        append_to_context: true
        # Each iteration appends its output so context_store["output"] becomes a list
    """

    def leads_to(self) -> set[str]:
        targets: set[str] = set()
        if self.state_id:
            targets.add(self.state_id)
        if self.state_ids:
            targets.update(self.state_ids)
        if self.condition:
            targets.add(self.condition.then)
            targets.add(self.condition.otherwise)
        if self.switch:
            targets.add(self.switch.default)
            targets.update(c.state_id for c in self.switch.cases)
        return targets

    @model_validator(mode='before')
    def handle_keep_history_backward_compatibility(cls, values: dict) -> dict:
        """Handle backward compatibility for deprecated keep_history field."""
        new_key = "include_in_llm_history"
        old_key = "keep_history"  # Deprecated
        new_value = values.get(new_key)
        old_value = values.get(old_key)

        # If both are provided, warn user
        if new_value is not None and old_value is not None:
            # Log warning but use new value (include_in_llm_history takes precedence)
            pass  # Let the new value take precedence

        # If only old value is provided, migrate to new field
        if old_value is not None and new_value is None:
            values[new_key] = old_value

        return values

    @model_validator(mode='after')
    def validate_mutually_exclusive_fields(cls, values: WorkflowNextState) -> WorkflowNextState:
        if values.condition and values.switch:
            raise ValueError("Only one of 'condition' or 'switch' must be provided.")
        if values.state_ids and values.state_id:
            raise ValueError("Only one of 'state_id' or 'state_ids' must be provided.")
        if values.state_ids and values.iter_key:
            raise ValueError("Cannot iterate over sequence of states provided in 'state_ids'")
        if values.state_ids and (values.condition or values.switch):
            raise ValueError(
                "Cannot use `condition` or `switch` section with sequence of states provided in 'state_ids'"
            )
        return values


class WorkflowRetryPolicy(BaseModel):
    initial_interval: float | None = None
    backoff_factor: float | None = None
    max_interval: float | None = None
    max_attempts: int | None = None

    @staticmethod
    def custom_retry_on(exc: Exception) -> bool:
        custom_retry_on = True
        if isinstance(exc, TaskException) and exc.original_exc is not None:
            exc = exc.original_exc
        # Duck-typed marker: tool errors that must not be re-run (e.g. a write with an unknown outcome).
        if getattr(exc, "RETRYABLE", True) is False:
            return False
        if isinstance(
            exc,
            (
                InvalidCredentialsError,
                TruncatedOutputError,
                IteratorInputNotFoundError,
                EmptyIteratorError,
                LiteLLMBadRequestError,
            ),
        ):
            return False
        if isinstance(exc, httpx.HTTPStatusError):
            custom_retry_on = exc.response.status_code not in (401, 403, 404)
        if isinstance(exc, requests.HTTPError):
            custom_retry_on = exc.response.status_code not in (401, 403, 404) if exc.response is not None else True

        # overwitten check for langchain default_retry_on, where bool(exc.response) returns False for all error codes,
        # so we need to explicitly check if exc.response is not None
        if isinstance(exc, requests.HTTPError):
            return 500 <= exc.response.status_code < 600 if exc.response is not None else True

        return custom_retry_on and default_retry_on(exc)


class WorkflowPoolConfig(BaseModel):
    """Per-workflow pre-instantiation pool configuration."""

    enabled: bool = False
    min_size: int = Field(default=2, ge=1, le=20)
    max_size: int = Field(default=5, ge=1, le=50)
    refill_interval_seconds: int = Field(default=30, ge=5)


class WorkflowState(BaseModel):
    id: str
    assistant_id: str | None = None
    custom_node_id: str | None = None
    task: str = ""
    finish_iteration: bool = False
    next: WorkflowNextState
    output_schema: str | None = None  # JSON schema
    # Loading a stored workflow never fails on these keys; the shape is enforced by the YAML-schema stage and the
    # contract linker only. `input_schema` is typed as text and drops anything else (see its validator below).
    input_schema: str | None = None  # JSON text of the node input contract
    save_validation: Any | None = None  # contract save validation mode: "warn" or "strict"
    runtime_validation: Any | None = None  # contract runtime check mode: "warn" or "strict"
    retry_policy: WorkflowRetryPolicy = WorkflowRetryPolicy()
    interrupt_before: bool = False
    tool_id: str | None = None
    tool_args: dict | None = None
    resolve_dynamic_values_in_prompt: bool = False
    result_as_human_message: bool = False
    workflow_id: str | None = None

    _TYPE_UNDEFINED_ERROR = "One of 'assistant_id', 'custom_node_id', 'tool_id', or 'workflow_id' must be provided."
    _TYPE_OVERDEFINED_ERROR = (
        "Only one of 'assistant_id', 'custom_node_id', 'tool_id', or 'workflow_id' can be provided."
    )

    @model_validator(mode='before')
    def handle_interrupt_backward_compatibility(cls, values: dict) -> dict:
        new_key = "interrupt_before"
        old_key = "wait_for_user_confirmation"  # Deprecated
        new_value = values.get(new_key)
        old_value = values.get(old_key)
        if new_value is not None and old_value is not None:  # In case JSON schema didn't catch the issue
            raise ValueError(
                f"Only one of '{new_key}' or '{old_key}' must be provided. Since they are functionally equivalent, it "
                f"is suggested to remove '{old_key}' as it is deprecated and will be removed in future versions."
            )
        if old_value is not None:
            values[new_key] = old_value
            del values[old_key]

        return values

    @model_validator(mode='after')
    def check_state_type(cls, values: WorkflowState) -> WorkflowState:
        type_fields = [values.assistant_id, values.custom_node_id, values.tool_id, values.workflow_id]
        if not any(type_fields):
            raise ValueError(cls._TYPE_UNDEFINED_ERROR)
        if sum(f is not None for f in type_fields) > 1:
            raise ValueError(cls._TYPE_OVERDEFINED_ERROR)
        return values

    # API Models, TODO: move to rest_api module

    @field_validator("input_schema", mode="before")
    @classmethod
    def _input_schema_is_text_or_absent(cls, value: Any) -> str | None:
        """A stored workflow may carry any value under this key (the key was ignored before the contract linker).

        Anything but text is dropped, as it always was, so loading never fails on it. The YAML-schema stage still
        rejects a non-text value on save, so the author hears about it there.
        """
        return value if isinstance(value, str) else None


class CreateWorkflowRequest(BaseModel):
    id: str | None = None
    name: str
    mode: WorkflowMode | None = WorkflowMode.SEQUENTIAL
    description: str
    start_hint: str | None = None
    project: str
    icon_url: str | None = None
    yaml_config: str | None = None
    shared: bool = True
    assistants: list[WorkflowAssistant] | None = []
    tools: list[WorkflowTool] | None = []
    states: list[WorkflowState] | None = []
    supervisor_prompt: str | None = ""
    meta_config: str | None = None
    guardrail_assignments: List[GuardrailAssignmentItem] | None = None
    categories: list[Annotated[str, Field(max_length=256)]] = Field(default_factory=list, max_length=3)
    conversation_starters: ConversationStarters = Field(default_factory=list)

    @field_validator("conversation_starters", mode="before")
    @classmethod
    def _validate_conversation_starters(cls, value):
        return [] if value is None else validate_conversation_starters(value)


class ValidateNewWorkflowRequest(CreateWorkflowRequest):
    """Body of the pre-save dry-run: a workflow that does not exist yet and may not be named or described yet."""

    name: str | None = None
    description: str | None = None
    mode: WorkflowMode = WorkflowMode.SEQUENTIAL  # not nullable: an explicit null is a 422, not a 500


class UpdateWorkflowRequest(BaseModel):
    id: str | None = None
    name: str
    description: str
    start_hint: str | None = None
    project: str
    mode: WorkflowMode = WorkflowMode.SEQUENTIAL
    icon_url: str | None = None
    shared: bool = True
    yaml_config: str | None = None
    supervisor_prompt: str | None = None
    meta_config: str | None = None
    guardrail_assignments: List[GuardrailAssignmentItem] | None = None
    categories: list[Annotated[str, Field(max_length=256)]] | None = Field(default=None, max_length=3)
    conversation_starters: ConversationStarters | None = None  # None preserves stored value, [] clears

    @field_validator("conversation_starters", mode="before")
    @classmethod
    def _validate_conversation_starters(cls, value):
        return validate_conversation_starters(value)


class WorkflowEvaluationRequest(BaseModel):
    dataset_id: str
    experiment_name: str
    max_concurrency: int = Field(default=1, ge=1, le=5)
