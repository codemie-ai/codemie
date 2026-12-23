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

import importlib
import inspect
import pkgutil
import traceback
import uuid

from codemie.core.constants import MermaidContentType
from codemie.service.file_service.mermaid_service import MermaidService
from codemie.service.mcp.access_control import UnavailableLink
from dataclasses import dataclass
from typing import List, Callable, Any, TypedDict, Unpack

from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.graph import CurveStyle, NodeStyles
from langgraph.constants import END
from langgraph.graph import StateGraph
from langgraph.graph.state import CompiledStateGraph
from codemie.service.assistant import VirtualAssistantService
from langgraph.types import Send
from pydantic import ValidationError

from codemie.agents.assistant_agent import AIToolsAgent
from codemie.chains.base import (
    ThoughtAuthorType,
    StreamedGenerationResult,
    Thought,
)
from codemie.core.dependecies import scoped_llm_context
from codemie.configs import logger, config
from codemie.configs.customer_config import customer_config
from codemie.enterprise import workflow_recovery
from codemie.enterprise.langfuse.dependencies import with_langfuse_cost_callback
from codemie.enterprise.observability import get_observability_provider
from codemie.enterprise.workflow_recovery_service import hooks as workflow_recovery_hooks
from codemie.service.llm.model_access_context import model_access_scope
from codemie.service.request_summary_manager import request_summary_manager
from codemie.core.exceptions import RUN_STOP_EXCEPTIONS, InterruptedException, OwnershipLostError
from codemie.rest_api.security.user_context import reset_recovered_run, set_recovered_run, is_recovered_run
from codemie.workflows.exceptions import CONTRACT_FAILURE_TYPES, FeatureDisabledError, IteratorInputNotFoundError
from codemie.workflows.iteration_routing import (
    hide_empty_iteration_hops,
    is_per_item_state,
    resolve_empty_hops,
    route_empty_iteration,
    safe_resolve_post_chain_target,
)
from codemie.workflows.runtime_contracts import RuntimeContractChecker
from codemie.core.otel_tracing import get_otel_context_for_thread, propagated_span, record_exception_on_span
from codemie.core.thought_queue import ThoughtQueue
from codemie.core.thread import MessageQueue
from codemie.core.workflow_models import (
    WorkflowConfig,
    WorkflowState,
    WorkflowExecution,
    WorkflowExecutionStatusEnum,
    WorkflowMode,
    WorkflowAssistant,
    WorkflowErrorFormat,
)
from codemie.rest_api.security.user import User
from codemie.rest_api.models.assistant import Assistant, VirtualAssistant
from codemie.service.spend.origin_context import publish_origin, reset_origin
from codemie.service.spend.traffic_class import TrafficOrigin
from codemie.service.workflow_execution import WorkflowExecutionService, ThoughtConsumer
from codemie.service.workflow_service import WorkflowService
from codemie.workflows.callbacks.graph_callback import LanggraphNodeCallback
from codemie.workflows.validation.line_lookup import ValidationSourceContext
from codemie.workflows.constants import (
    CONTEXT_STORE_VARIABLE,
    FILE_NAMES_CONTEXT_KEY,
    FIRST_STATE_IN_ITERATION,
    ITER_SOURCE,
    ITERATION_NODE_NUMBER_KEY,
    OUTER_ITERATION_NODE_NUMBER_KEY,
    OUTER_TOTAL_ITERATIONS_KEY,
    PREV_STATE_NAMES_TO_MERGE,
    PROPAGATED_HEADERS_CONTEXT_KEY,
    MESSAGES_VARIABLE,
    PREVIOUS_EXECUTION_STATE_NAMES,
    RECURSION_LIMIT,
    RESULT_FINALIZER_NODE,
    STATE_MISSING_ERR,
    SUMMARIZE_MEMORY_NODE,
    TASK_KEY,
    TOTAL_ITERATIONS_KEY,
    USER_INPUT,
    PREVIOUS_EXECUTION_STATE_ID,
    WorkflowErrorType,
)
from codemie.workflows.checkpoint_saver import CheckpointSaver
from codemie.workflows.execution_registry import execution_registry
from codemie.workflows.ownership import Ownership, find_refusal
from codemie.workflows.context_rules import StateNodeType, iteration_branch_context, state_node_type
from codemie.workflows.models import AgentMessages
from codemie.workflows.nodes import BaseNode, AgentNode, ToolNode, ResultFinalizerNode, SummarizeConversationCommandNode
from codemie.workflows.nodes.node_slot import NodeSlot
from codemie.workflows.utils import (
    find_custom_node_by_id,
    parse_from_string_representation,
    get_final_state,
    get_messages_from_state_schema,
    evaluate_conditional_route as evaluate,
    initialize_assistant,
    AssistantExecutionOptions,
    get_context_store_from_state_schema,
    serialize_state,
    check_state_size,
    workflow_headroom_override,
)
from codemie.workflows.validation import (
    WorkflowExecutionParsingError,
    WorkflowExecutionConfigSchemaValidationError,
    WorkflowExecutionConfigCrossReferenceValidationError,
    validate_workflow_execution_config_yaml,
    WorkflowConfigResourcesValidationError,
    validate_workflow_config_resources_availability,
    PydanticErrorTransformer,
    link_workflow_contracts,
    build_contract_rejection,
    contract_line_finder,
)
from codemie.workflows.contracts.models import ContractLinkReport
from codemie.workflows.validation.tool_schemas import SaveTimeToolSchemaResolver
from codemie.workflows.utils.json_utils import UnwrappingJsonPointerEvaluator
from codemie.configs.pyroscope_config import pyroscope_profile

# Returned by on_workflow_start when a resume must not run the graph (execution ABORTED or missing).
_SKIP_RUN = object()

_SENSITIVE_HEADER_NAMES: frozenset[str] = frozenset(
    {
        "authorization",
        "cookie",
        "set-cookie",
        "proxy-authorization",
        "x-api-key",
        "x-auth-token",
    }
)


class RecoveryOptions(TypedDict, total=False):
    """Keyword options of the recovery feature, passed through `create_executor` to the executor."""

    manage_recovery: bool  # create a Redis recovery record at the start of a root execution (normal start only)
    automatic_resume: bool  # the run continues an execution taken over after a pod loss, with no user input
    held_ownership: Ownership | None  # the claim of a resume, or the parent's ownership for a sub-workflow child


@dataclass
class _StreamOutcome:
    """What one pass of `_execute_workflow_stream` learned, read by its cleanup."""

    consumer_future: Any = None
    workflow_succeeded: bool = False
    record_exists: bool = False


class RecoveryRecordExistsError(Exception):
    """A recovery record already exists for a new execution: another pod owns it, so this run must not start."""


class WorkflowExecutor:
    INTERRUPT_CONFIRMATION_MSG = "**Workflow is stopped, waiting for confirmation to continue** <br>"
    workflow_execution_config: WorkflowExecution | None = None
    # True when the resume service already wrote IN_PROGRESS under the claimed generation.
    progress_written: bool = False
    # True when the run continues an execution taken over after a pod loss (no user input).
    automatic_resume: bool = False
    # What the caller holds (a resume claim, or the parent of a sub-workflow); used instead of re-reading the row.
    held_ownership: Ownership | None = None
    # True when the run failed a runtime contract check; a parent sub-workflow node reads it to skip its retries.
    contract_failure: bool = False

    @classmethod
    def create_executor(  # noqa: PLR0913  # executor factory takes the full run context
        cls,  # NOSONAR - the 13 run parameters plus the recovery options of EPMCDME-16767
        workflow_config: WorkflowConfig,
        user_input: str | None,
        user: User,
        resume_execution: bool = False,
        execution_id: str = None,
        file_names: list[str] | None = None,
        request_headers: dict[str, str] | None = None,
        thought_queue: MessageQueue | None = None,
        session_id: str | None = None,
        disable_cache: bool | None = False,
        tags: list[str] | None = None,
        delete_on_completion: bool = False,
        compiled_graph: CompiledStateGraph | None = None,
        **recovery: Unpack[RecoveryOptions],
    ):
        """
        Create a workflow executor with the specified configuration.

        Args:
            workflow_config: Workflow configuration
            user_input: User input for the workflow
            user: User executing the workflow
            resume_execution: Whether to resume from checkpoint
            execution_id: Execution ID for tracking
            file_names: Optional list of file names for file-based workflows
            request_headers: HTTP headers to propagate
            thought_queue: Optional pre-created queue (MessageQueue protocol, e.g., ThreadedGenerator
                          for streaming mode or ThoughtQueue for custom cases). If not provided,
                          a new ThoughtQueue will be created for background mode.
            session_id: Optional session ID for Langfuse tracing. If not provided, execution_id will be used
            disable_cache: Disable Prompt Caching
            manage_recovery: Create a Redis recovery record at the start of a root execution (normal start only)
            automatic_resume: The run continues an execution taken over after a pod loss, with no user input
            held_ownership: What the caller holds: the claim of a resume, or the parent's ownership for a sub-workflow
                child. The run keeps that generation, so a run whose execution another pod took over is refused on its
                first guarded write
        """
        workflow_config.parse_execution_config()
        file_names = file_names or []
        recovery.setdefault("manage_recovery", False)

        # Use provided queue or create new one for background execution
        if thought_queue is None:
            thought_queue = ThoughtQueue()
            thought_queue.set_context('user_id', user.id)

        if workflow_config.mode == WorkflowMode.AUTONOMOUS:
            from codemie.workflows.supervisor_workflow import SupervisorWorkflowExecutor

            return SupervisorWorkflowExecutor(
                workflow_config=workflow_config,
                user_input=user_input,
                user=user,
                thought_queue=thought_queue,
                resume_execution=resume_execution,
                execution_id=execution_id,
                file_names=file_names,
                request_headers=request_headers,
                session_id=session_id,
                disable_cache=disable_cache,
                tags=tags,
                delete_on_completion=delete_on_completion,
            )
        else:
            return cls(
                workflow_config=workflow_config,
                user_input=user_input,
                user=user,
                thought_queue=thought_queue,
                resume_execution=resume_execution,
                execution_id=execution_id,
                file_names=file_names,
                request_headers=request_headers,
                session_id=session_id,
                disable_cache=disable_cache,
                tags=tags,
                delete_on_completion=delete_on_completion,
                compiled_graph=compiled_graph,
                **recovery,
            )

    @staticmethod
    def _raise_validation_error(error_format: str, json_error: dict, string_error: str) -> None:
        """
        Helper method to raise validation errors in the appropriate format.

        Args:
            error_format: Error format - "string" or "json"
            json_error: Error dict for JSON format
            string_error: Error string for string format

        Raises:
            ValueError: With either string message or dict based on error_format
        """
        if error_format == WorkflowErrorFormat.JSON.value:
            raise ValueError(json_error)
        raise ValueError(string_error)

    @staticmethod
    def validate_workflow(
        workflow_config: WorkflowConfig,
        user: User,
        error_format: str = "string",
        unavailable_mcp: list[UnavailableLink] | None = None,
    ):
        """
        Validate workflow configuration and return the compiled graph.

        Same stages as `validate_workflow_with_report` with the contract linker off. Use that method when the
        caller needs the linker or its report.

        Args:
            workflow_config: The workflow configuration to validate
            user: The user performing the validation
            error_format: Error format - "string" (default, HTML <br> tags) or "json" (structured dict)
            unavailable_mcp: Unavailable MCP catalogue links found by the caller; reported with the other
                resource problems

        Raises:
            ValueError: With either string message (error_format="string") or dict (error_format="json")
        """
        return WorkflowExecutor.validate_workflow_with_report(
            workflow_config, user, error_format, unavailable_mcp=unavailable_mcp
        )[0]

    @staticmethod
    def validate_workflow_with_report(  # noqa: PLR0913 - options of the single validation entry point; a parameter object would add indirection without clarity
        workflow_config: WorkflowConfig,
        user: User,
        error_format: str = "string",
        link_contracts: bool = False,
        source_context: ValidationSourceContext | None = None,
        unavailable_mcp: list[UnavailableLink] | None = None,
    ) -> tuple[CompiledStateGraph, ContractLinkReport]:
        """
        Validate workflow configuration; the single stage sequence behind every validation entry point.

        Stages: YAML and schema, parse, states present, resource availability, graph compile and, when
        `link_contracts` is set, the contract linker. With the flag off no analysis runs and the report is empty
        (`status` is `NOT_RUN`). The report is created per call and never kept anywhere.

        Args:
            workflow_config: The workflow configuration to validate
            user: The user performing the validation
            error_format: Error format - "string" (default, HTML <br> tags) or "json" (structured dict)
            link_contracts: Run the contract linker after the graph compiled (default off)
            unavailable_mcp: Unavailable MCP catalogue links found by the caller; reported with the other
                resource problems

        Returns:
            The compiled graph and the contract report.

        Raises:
            ValueError: With either string message (error_format="string") or dict (error_format="json"). Contract
                errors are collected into one error of type `contract_validation`.
        """
        source_context = source_context or ValidationSourceContext()
        try:
            # Validate the normalised text, but report lines of the client's own (comments and blank lines survive)
            validate_workflow_execution_config_yaml(
                workflow_config.yaml_config, getattr(workflow_config, "_source_yaml_config", None), source_context
            )
        except WorkflowExecutionParsingError as e:
            error_dict = e.to_dict()
            WorkflowExecutor._raise_validation_error(
                error_format,
                error_dict,
                "\nInvalid YAML format was provided \n".replace('\n', '<br>'),
            )
        except (
            WorkflowExecutionConfigSchemaValidationError,
            WorkflowExecutionConfigCrossReferenceValidationError,
        ) as e:
            error_dict = e.to_dict()
            # error_dict already has proper 'message' field from new format
            WorkflowExecutor._raise_validation_error(
                error_format,
                error_dict,
                f"\nInvalid YAML config was provided: \n{e}\n".replace('\n', '<br>'),
            )

        try:
            workflow_config.parse_execution_config()
        except ValidationError as e:
            # Transform Pydantic errors to WorkflowValidationErrorDetail format
            errors = PydanticErrorTransformer(e, workflow_config).transform()

            json_error = {
                "error_type": WorkflowErrorType.WORKFLOW_SCHEMA.value,
                "message": "Configuration contains validation errors",
                "errors": errors,
            }
            string_error = f"\nInvalid workflow schema was provided: {e.errors()[0]['msg']}"
            WorkflowExecutor._raise_validation_error(error_format, json_error, string_error)

        if not workflow_config.states and workflow_config.mode != WorkflowMode.AUTONOMOUS:
            WorkflowExecutor._raise_validation_error(
                error_format,
                {"error_type": WorkflowErrorType.MISSING_STATES.value, "message": STATE_MISSING_ERR},
                STATE_MISSING_ERR,
            )

        # The resolver is created before the resource stage as a recorder of static MCP tool schemas; its lookup is
        # enabled only after the stage returned without raising, and before that it answers UNKNOWN (EPMCDME-16503).
        resolver = SaveTimeToolSchemaResolver() if link_contracts else None
        try:
            validate_workflow_config_resources_availability(
                workflow_config,
                user,
                schema_sink=resolver.record_mcp_args_schema if resolver else None,
                unavailable_mcp=unavailable_mcp,
            )
        except WorkflowConfigResourcesValidationError as e:
            error_dict = e.to_dict()
            # error_dict already has proper 'message' field from new format
            string_error = (
                f"\nWorkflow can't be created because the following Assistants "
                f"/ Tools / Data sources do not exist: \n{e}\n".replace('\n', '<br>')
            )
            WorkflowExecutor._raise_validation_error(error_format, error_dict, string_error)

        graph = WorkflowExecutor.create_executor(
            workflow_config=workflow_config,
            user_input="Validate graph. No actions required",
            user=user,
            execution_id=str(uuid.uuid4()),
        )._init_workflow()

        if not link_contracts:
            return graph, ContractLinkReport()

        resolver.enable_lookup()
        report = link_workflow_contracts(
            workflow_config, resolver=resolver, document=source_context.source(workflow_config.yaml_config).parsed
        )
        if report.blocking_records():
            contract_error = build_contract_rejection(report, contract_line_finder(workflow_config, source_context))
            json_error, string_error = contract_error
            WorkflowExecutor._raise_validation_error(error_format, json_error, string_error)
        return graph, report

    @staticmethod
    def validate_workflow_and_draw(workflow_config: WorkflowConfig, user: User, error_format: str = "string"):
        workflow = WorkflowExecutor.validate_workflow(workflow_config, user, error_format)

        try:
            graph = workflow.get_graph()
            hide_empty_iteration_hops(graph)
            # Remove edges pointing to themselves,
            # they are for technical purposes and should not be in the graph diagram
            graph.edges = [edge for edge in graph.edges if edge.source != edge.target]

            mermaid_syntax = graph.draw_mermaid(
                with_styles=False,
                curve_style=CurveStyle.BASIS,
                node_colors=NodeStyles(first="#c3a6ff", last="#c3a6ff", default="#c3a6ff"),
                wrap_label_n_words=9,
            )
        except Exception as e:
            logger.error(f'Failed to build workflow graph for Mermaid: {str(e)}')
            return None

        # Rendering errors (not configured, unavailable, invalid diagram) propagate to the caller
        content = MermaidService.draw_mermaid(
            mermaid_code=mermaid_syntax,
            type=MermaidContentType.SVG,
        )
        if content is None:
            logger.error('Failed to draw Mermaid diagram')
            return None

        return content

    def __init__(  # noqa: PLR0913  # workflow takes the full run context
        self,  # NOSONAR - the 13 run parameters plus the recovery options of EPMCDME-16767
        workflow_config: WorkflowConfig,
        user_input: str | None,
        user: User,
        thought_queue: MessageQueue = None,
        file_names: list[str] | None = None,
        resume_execution: bool = False,
        execution_id: str = None,
        request_headers: dict[str, str] | None = None,
        session_id: str | None = None,
        disable_cache: bool | None = False,
        tags: list[str] | None = None,
        delete_on_completion: bool = False,
        compiled_graph: CompiledStateGraph | None = None,
        **recovery: Unpack[RecoveryOptions],
    ):
        self.manage_recovery = recovery.get("manage_recovery", False)
        self.automatic_resume = recovery.get("automatic_resume", False)
        self.held_ownership = recovery.get("held_ownership")
        self.workflow_config = workflow_config
        self.user_input = user_input
        self.file_names = file_names or []
        self.user = user
        self.resume_execution = resume_execution
        self.progress_written = False
        self.execution_id = execution_id
        self.session_id = session_id
        self.tags = tags
        self.request_headers = request_headers
        self.thought_queue = thought_queue
        self.delete_on_completion = delete_on_completion
        self._ownership = Ownership.none()
        self.workflow_execution_service = WorkflowExecutionService(
            workflow_config=workflow_config,
            workflow_execution_id=execution_id,
            user=user,
            thought_queue=thought_queue,
            ownership=self._ownership,
        )
        self.workflow_execution_service.runtime_contract_checker = RuntimeContractChecker(workflow_config, execution_id)
        self.graph_callback = LanggraphNodeCallback(
            self.thought_queue,
            author=ThoughtAuthorType.Agent,
        )
        self.callbacks = [self.graph_callback]
        self.disable_cache = disable_cache
        # Capture the active OTel context from the HTTP handler thread so that stream() /
        # stream_to_client(), which run in a background thread with no inherited contextvars,
        # can attach it and make workflow.execute a child of the HTTP request span.
        self._otel_context = get_otel_context_for_thread()
        self._compiled_graph = compiled_graph
        self._sync_checkpoint_durability = False

    def _init_workflow(self, checkpoint_enabled: bool = False) -> CompiledStateGraph:
        compiled = self._compile_graph(self.workflow_config, checkpoint_enabled=checkpoint_enabled)
        self._inject_user_context(compiled)
        return compiled

    def _initialize_node_slots(self, workflow: StateGraph, workflow_config: WorkflowConfig) -> dict[str, NodeSlot]:
        slots: dict[str, NodeSlot] = {}
        convergence_nodes = self.find_convergence_nodes(workflow_config)

        for state in workflow_config.states:
            slot = NodeSlot(state.id)
            retry_policy = workflow_config.get_effective_retry_policy(state=state)
            is_convergence = state.id in convergence_nodes
            workflow.add_node(state.id, slot, retry=retry_policy, defer=is_convergence)
            slots[state.id] = slot

        summarize_slot = NodeSlot(SUMMARIZE_MEMORY_NODE)
        workflow.add_node(SUMMARIZE_MEMORY_NODE, summarize_slot)
        slots[SUMMARIZE_MEMORY_NODE] = summarize_slot

        if workflow_config.enable_summarization_node:
            finalizer_slot = NodeSlot(RESULT_FINALIZER_NODE)
            workflow.add_node(RESULT_FINALIZER_NODE, finalizer_slot)
            slots[RESULT_FINALIZER_NODE] = finalizer_slot

        return slots

    def _compile_graph(self, workflow_config: WorkflowConfig, checkpoint_enabled: bool = False) -> CompiledStateGraph:
        definition_update_date = getattr(workflow_config, "update_date", None)
        workflow = self.init_state_graph()
        entry_point = workflow_config.states[0].id
        workflow.set_entry_point(entry_point)

        slots = self._initialize_node_slots(workflow, workflow_config)
        self.init_workflow_edges(workflow, workflow_config)

        compile_args: dict = {"debug": config.verbose}
        interrupt_states = [s.id for s in workflow_config.states if s.interrupt_before]
        if interrupt_states:
            compile_args["interrupt_before"] = interrupt_states
        if interrupt_states or checkpoint_enabled:
            compile_args["checkpointer"] = CheckpointSaver(
                definition_update_date=definition_update_date, ownership=self._ownership
            )

        compiled = workflow.compile(**compile_args)
        compiled._node_slots = slots
        return compiled

    def _inject_user_context(self, compiled_graph: CompiledStateGraph) -> None:
        slots: dict[str, NodeSlot] = compiled_graph._node_slots
        map_states = self.find_map_nodes()

        for state in self.workflow_config.states:
            slot = slots.get(state.id)
            if slot is None:
                continue
            if state.assistant_id:
                node = self.init_agent_node(state, map_states)
            elif state.custom_node_id:
                node = self.init_custom_node(state)
            elif state.tool_id:
                node = self.init_tool_node(state, map_states)
            elif state.workflow_id:
                node = self.init_sub_workflow_node(state)
            else:
                raise ValueError(f"Invalid state configuration: {state}")
            slot.set_delegate(node)

        summarize_slot = slots.get(SUMMARIZE_MEMORY_NODE)
        if summarize_slot:
            summarize_slot.set_delegate(
                SummarizeConversationCommandNode(
                    self.callbacks,
                    self.workflow_execution_service,
                    self.thought_queue,
                    self.workflow_config,
                    node_name=SUMMARIZE_MEMORY_NODE,
                    execution_id=self.execution_id,
                    user=self.user,
                )
            )
            logger.info(
                f"summarize_memory_node_delegate_set "
                f"execution_id={self.execution_id} "
                f"node_name={SUMMARIZE_MEMORY_NODE} "
                f"enabled=True"
            )

        if self.workflow_config.enable_summarization_node:
            finalizer_slot = slots.get(RESULT_FINALIZER_NODE)
            if finalizer_slot:
                finalizer_slot.set_delegate(
                    ResultFinalizerNode(
                        self.callbacks,
                        self.workflow_execution_service,
                        self.thought_queue,
                        workflow_config=self.workflow_config,
                        execution_id=self.execution_id,
                        node_name=RESULT_FINALIZER_NODE,
                        user=self.user,
                    )
                )

    def init_state_graph(self) -> StateGraph:
        return StateGraph(AgentMessages)

    def build_workflow(self, workflow: StateGraph):
        self.initialize_nodes(workflow, self.workflow_config)
        self.init_workflow_edges(workflow, self.workflow_config)

    def get_workflow_entry_point(self) -> str:
        return self.workflow_config.states[0].id

    def _count_single_target_edges(self, state: WorkflowState, incoming_edges: dict[str, int]) -> None:
        """Count incoming edges for single target state.

        Args:
            state: Workflow state configuration
            incoming_edges: Dictionary tracking incoming edge counts per node
        """
        if state.next.state_id:
            target = state.next.state_id
            incoming_edges[target] = incoming_edges.get(target, 0) + 1

    def _count_parallel_target_edges(self, state: WorkflowState, incoming_edges: dict[str, int]) -> None:
        """Count incoming edges for parallel fan-out targets.

        Args:
            state: Workflow state configuration
            incoming_edges: Dictionary tracking incoming edge counts per node
        """
        if state.next.state_ids:
            for target in state.next.state_ids:
                incoming_edges[target] = incoming_edges.get(target, 0) + 1

    def _count_condition_target_edges(self, state: WorkflowState, incoming_edges: dict[str, int]) -> None:
        """Count incoming edges for conditional branch targets (if/else).

        Args:
            state: Workflow state configuration
            incoming_edges: Dictionary tracking incoming edge counts per node
        """
        if state.next.condition:
            then_target = state.next.condition.then
            otherwise_target = state.next.condition.otherwise
            incoming_edges[then_target] = incoming_edges.get(then_target, 0) + 1
            incoming_edges[otherwise_target] = incoming_edges.get(otherwise_target, 0) + 1

    def _count_switch_target_edges(self, state: WorkflowState, incoming_edges: dict[str, int]) -> None:
        """Count incoming edges for switch case targets.

        Args:
            state: Workflow state configuration
            incoming_edges: Dictionary tracking incoming edge counts per node
        """
        if state.next.switch:
            default_target = state.next.switch.default
            incoming_edges[default_target] = incoming_edges.get(default_target, 0) + 1
            for case in state.next.switch.cases:
                target = case.state_id
                incoming_edges[target] = incoming_edges.get(target, 0) + 1

    def find_convergence_nodes(self, workflow_config: WorkflowConfig) -> set[str]:
        """Identify nodes with multiple incoming edges (convergence points).

        These nodes need defer=True to ensure they wait for ALL parallel branches
        to complete before executing. Without defer=True, they execute once per
        incoming edge, causing duplicate executions.

        Returns:
            Set of node IDs that are convergence points
        """
        incoming_edges = {}  # node_id -> count of incoming edges

        for state in workflow_config.states:
            # Count incoming edges from all transition types
            self._count_single_target_edges(state, incoming_edges)
            self._count_parallel_target_edges(state, incoming_edges)
            self._count_condition_target_edges(state, incoming_edges)
            self._count_switch_target_edges(state, incoming_edges)

        # Nodes with more than 1 incoming edge are convergence points
        convergence_nodes = {node_id for node_id, count in incoming_edges.items() if count > 1}

        if convergence_nodes:
            logger.info(
                f"Detected convergence nodes (will use defer=True): {sorted(convergence_nodes)}. "
                f"These nodes have multiple incoming edges and need synchronization."
            )

        return convergence_nodes

    def initialize_nodes(self, workflow: StateGraph, workflow_config: WorkflowConfig):
        # Detect convergence nodes BEFORE adding nodes
        convergence_nodes = self.find_convergence_nodes(workflow_config)

        for state in workflow_config.states:
            self.initialize_node(state, workflow, workflow_config, self.find_map_nodes(), convergence_nodes)

        workflow.add_node(
            SUMMARIZE_MEMORY_NODE,
            SummarizeConversationCommandNode(
                self.callbacks,
                self.workflow_execution_service,
                self.thought_queue,
                self.workflow_config,
                node_name=SUMMARIZE_MEMORY_NODE,
                execution_id=self.execution_id,
                user=self.user,
            ),
        )
        if workflow_config.enable_summarization_node:
            # Add predefined node for result summarization
            workflow.add_node(
                RESULT_FINALIZER_NODE,
                ResultFinalizerNode(
                    self.callbacks,
                    self.workflow_execution_service,
                    self.thought_queue,
                    workflow_config=self.workflow_config,
                    execution_id=self.execution_id,
                    node_name=RESULT_FINALIZER_NODE,
                    user=self.user,
                ),
            )

    def initialize_node(
        self, state, workflow, workflow_config: WorkflowConfig, map_states: list[str], convergence_nodes: set[str]
    ):
        """Initialize a workflow node with proper defer configuration.

        Args:
            state: Node configuration
            workflow: LangGraph StateGraph instance
            workflow_config: Full workflow configuration
            map_states: List of nodes that use map-reduce pattern
            convergence_nodes: Set of node IDs that have multiple incoming edges
        """
        # Check if this node is a convergence point
        is_convergence_node = state.id in convergence_nodes

        logger.debug(
            f"Initialize workflow node. "
            f"WorkflowId={workflow_config.id}. "
            f"WorkflowName={workflow_config.name}. "
            f"Node={state.id}. "
            f"IsConvergence={is_convergence_node}"
        )

        retry_policy = workflow_config.get_effective_retry_policy(state=state)
        node_type = state_node_type(state)

        if node_type is StateNodeType.AGENT:
            node = self.init_agent_node(state, map_states)
            workflow.add_node(state.id, node, retry=retry_policy, defer=is_convergence_node)
        elif node_type is StateNodeType.CUSTOM:
            node = self.init_custom_node(state)
            workflow.add_node(state.id, node, retry=retry_policy, defer=is_convergence_node)
        elif node_type is StateNodeType.TOOL:
            node = self.init_tool_node(state, map_states)
            workflow.add_node(state.id, node, retry=retry_policy, defer=is_convergence_node)
        elif node_type is StateNodeType.SUB_WORKFLOW:
            if not customer_config.is_feature_enabled("subWorkflow"):
                raise FeatureDisabledError(
                    f"Sub-workflow node '{state.id}' is disabled. "
                    "Enable the 'features:subWorkflow' flag in customer-config."
                )
            node = self.init_sub_workflow_node(state)
            workflow.add_node(state.id, node, retry=retry_policy, defer=is_convergence_node)
        else:
            raise ValueError(f"Invalid state configuration. {state}")

        if is_convergence_node:
            logger.info(
                f"Node '{state.id}' configured with defer=True (convergence point with multiple incoming edges)"
            )

    def init_custom_node(self, state):
        node = find_custom_node_by_id(self.workflow_config.custom_nodes, state.custom_node_id)
        logger.debug(f"Initialize workflow with custom node. NodeId: {state.custom_node_id}. Node: {node}")
        # Attempt to get the method from the instance based on custom_node_id. Returns None if not found.
        # Dynamically import the workflow.nodes package
        package_name = 'codemie.workflows.nodes'
        package = importlib.import_module(package_name)
        # Iterate through all modules in the workflows.nodes package to match the file name
        for _, module_name, _ in pkgutil.iter_modules(package.__path__, package.__name__ + "."):
            logger.debug(f"Lookup module. {module_name}")
            if module_name.split('.')[-1] == node.custom_node_id:
                module = importlib.import_module(module_name)

                # Find the first class in the module
                for name, obj in inspect.getmembers(module, inspect.isclass):
                    # Find the matching module
                    if obj.__module__ != module_name:
                        continue

                    if not issubclass(obj, BaseNode):
                        continue

                    found_class = obj
                    logger.debug(f"Class {name} found in module {module_name}")
                    instance = found_class(
                        self.callbacks,
                        self.workflow_execution_service,
                        self.thought_queue,
                        node_name=state.id,
                        workflow_config=self.workflow_config,
                        custom_node=node,
                        workflow_state=state,
                        execution_id=self.execution_id,
                        user=self.user,
                    )
                    return instance

        raise ImportError(f"{node.custom_node_id} class not found in {package_name} package")

    def initialize_assistant(self, assistant: WorkflowAssistant, workflow_state: WorkflowState = None) -> AIToolsAgent:
        # Members are built while the graph is assembled, before the supervisor builds its own model:
        # keep the workflow's billing context instead of the last member's (EPMCDME-16625).
        with scoped_llm_context():
            return initialize_assistant(
                workflow_assistant=assistant,
                workflow_state=workflow_state,
                user_input=self.user_input,
                user=self.user,
                options=AssistantExecutionOptions(
                    file_names=self.file_names,
                    thought_queue=self.thought_queue,
                    resume_execution=self.resume_execution,
                    execution_id=self.execution_id,
                    project_name=self.workflow_config.project,
                    is_global=self.workflow_config.is_global,
                    request_headers=self.request_headers,
                    disable_cache=self.disable_cache,
                    headroom_workflow=workflow_headroom_override(self.workflow_config),
                ),
            )

    @classmethod
    def get_iterable_items_by_pointer(cls, source: Any, pointer: str):
        result = UnwrappingJsonPointerEvaluator.get_node_by_pointer(source, pointer)

        if isinstance(result, list):
            return result

        return [result]

    @classmethod
    def get_iterable_items_by_key(cls, source: Any, iter_key: str):
        if isinstance(source, list):
            items_to_process = source
        elif isinstance(source, dict):
            items_to_process = source[iter_key]
        else:
            items_to_process = [source]
        return items_to_process

    @classmethod
    def _build_parallel_context(
        cls, context_store: dict[str, Any], workflow_state: WorkflowState, is_in_iteration: bool
    ) -> dict[str, Any]:
        """Return the context_store a parallel branch starts from.

        For nested iterations (is_in_iteration=True) this is the parent branch's own store, unfiltered.
        For first-level parallelization it is a copy, filtered by include_in_iterator_context.
        ["*"] (default) copies the entire store; any other list whitelists specific keys.

        `continue_iteration` then gives every `Send` its own shallow copy of the result, nested or not: a branch's
        writes to its store are not seen by its siblings or by the parent branch.
        """
        return iteration_branch_context(
            context_store, workflow_state.next.include_in_iterator_context, nested=is_in_iteration
        )

    def _route_empty_items(self, workflow_state: WorkflowState) -> list[Send] | str:
        """Route an iterator whose list resolved empty: end the branch quietly, continue, or fail."""
        if workflow_state.finish_iteration:
            # Terminal per-item branch: an empty result ends the branch quietly, as before next.on_empty.
            return []
        return route_empty_iteration(
            self.workflow_config.states,
            workflow_state,
            self.workflow_config.enable_summarization_node,
            inner_iterator=is_per_item_state(self.workflow_config.states, workflow_state.id),
        )

    def continue_iteration(self, state_schema: dict[str, Any], workflow_state: WorkflowState) -> list[Send] | str:
        messages = get_messages_from_state_schema(state_schema=state_schema)
        context_store = get_context_store_from_state_schema(state_schema=state_schema)
        iter_key = workflow_state.next.iter_key
        send_to_node = workflow_state.next.state_id

        if iter_key in state_schema and not workflow_state.finish_iteration:
            result = state_schema[iter_key]
            items_to_process = [result]
        else:
            last_message_content = state_schema.get(ITER_SOURCE, "")
            result = parse_from_string_representation(last_message_content)
            try:
                if iter_key.startswith('/'):
                    items_to_process = self.get_iterable_items_by_pointer(result, iter_key)
                else:
                    items_to_process = self.get_iterable_items_by_key(result, iter_key)
            except (KeyError, ValueError) as e:
                raise IteratorInputNotFoundError(iter_key, send_to_node, str(e)) from e
        # Get iterations counters from schema if present.
        # Will be reused to maintain counters in further steps
        iter_number = state_schema.get(ITERATION_NODE_NUMBER_KEY)
        # Maintain both iterations from schema and from items to process for multiple nodes iterations
        # First iteration will have items_to_process not empty and no TOTAL_ITERATIONS_KEY in schema.
        # Second and further iterations will have TOTAL_ITERATIONS_KEY in schema
        total_iterations = len(items_to_process) if items_to_process else state_schema.get(TOTAL_ITERATIONS_KEY, 0)

        if not isinstance(items_to_process, list):
            raise ValueError(f"Expected list of items to process in {iter_key}. Got: {items_to_process}")

        # Detect nested iteration: if ITERATION_NODE_NUMBER_KEY exists, we're already in a parallel branch
        is_in_iteration = iter_number is not None and iter_number > 0

        if not items_to_process:
            return self._route_empty_items(workflow_state)

        logger.debug(
            f"Continue iteration. SendToNode: {send_to_node}. "
            f"IterKey: {iter_key}. "
            f"{iter_number} of {total_iterations}. "
        )

        # Preserve outer counters so inner branches can reference both depth levels
        outer_iter_number = iter_number if is_in_iteration else None
        outer_total = state_schema.get(TOTAL_ITERATIONS_KEY) if is_in_iteration else None

        parallel_context = self._build_parallel_context(context_store, workflow_state, is_in_iteration)

        send_actions = [
            Send(
                send_to_node,
                {
                    TASK_KEY: item,
                    MESSAGES_VARIABLE: messages.copy(),
                    CONTEXT_STORE_VARIABLE: dict(parallel_context),
                    ITERATION_NODE_NUMBER_KEY: index + 1,
                    TOTAL_ITERATIONS_KEY: total_iterations,
                    OUTER_ITERATION_NODE_NUMBER_KEY: outer_iter_number,
                    OUTER_TOTAL_ITERATIONS_KEY: outer_total,
                    FIRST_STATE_IN_ITERATION: iter_key not in state_schema,
                    PREVIOUS_EXECUTION_STATE_ID: state_schema.get(PREVIOUS_EXECUTION_STATE_ID),
                    PREVIOUS_EXECUTION_STATE_NAMES: state_schema.get(PREVIOUS_EXECUTION_STATE_NAMES),
                },
            )
            for index, item in enumerate(items_to_process)
        ]
        return send_actions

    def init_workflow_edges(self, workflow: StateGraph, workflow_config: WorkflowConfig):
        enable_summarization_node = self.workflow_config.enable_summarization_node
        for transition in workflow_config.states:
            self._process_transition(workflow, transition, enable_summarization_node)

        if enable_summarization_node:
            workflow.add_edge(RESULT_FINALIZER_NODE, END)

    def _process_transition(self, workflow: StateGraph, transition, enable_summarization_node: bool):
        """Process a single transition and add appropriate edges to the workflow."""
        if transition.next.state_id:
            self._handle_single_state(workflow, transition, enable_summarization_node)

        if transition.next.state_ids:
            self._handle_multiple_states(workflow, transition, enable_summarization_node)

        if transition.next.condition:
            self._handle_condition(workflow, transition, enable_summarization_node)

        if transition.next.switch:
            self._handle_switch(workflow, transition, enable_summarization_node)

    def _handle_single_state(self, workflow: StateGraph, transition, enable_summarization_node: bool):
        source = transition.id
        target = get_final_state(transition.next.state_id, enable_summarization_node)
        transition_nodes = {target: target, source: source}
        if transition.next.iter_key:
            empty_target = safe_resolve_post_chain_target(
                self.workflow_config.states, transition, enable_summarization_node
            )
            if empty_target:
                transition_nodes[empty_target] = empty_target
            if is_per_item_state(self.workflow_config.states, transition.id):
                transition_nodes.update(self._add_empty_iteration_hops(workflow, transition, enable_summarization_node))
            workflow.add_conditional_edges(
                source,
                lambda state, _self=self, _transition=transition: _self.continue_iteration(state, _transition),
                transition_nodes,
            )
        else:
            workflow.add_conditional_edges(
                source,
                lambda state, _transition=transition, _enable=enable_summarization_node: evaluate(
                    state, _transition, _enable
                ),
                transition_nodes,
            )

    def _add_empty_iteration_hops(
        self, workflow: StateGraph, transition: WorkflowState, enable_summarization_node: bool
    ) -> dict[str, str]:
        """Add the pass-through nodes an empty inner list follows to the state after the iteration chain.

        Returns the entry node as a conditional-edge target, or nothing when the chain has no static target
        (the empty list then raises at run time).
        """
        resolved = resolve_empty_hops(self.workflow_config.states, transition, enable_summarization_node)
        if resolved is None:
            return {}
        hops, target = resolved
        for hop, following in zip(hops, [*hops[1:], target], strict=True):
            workflow.add_node(hop, lambda _state: {})
            workflow.add_edge(hop, following)
        return {hops[0]: hops[0]}

    def _handle_multiple_states(self, workflow: StateGraph, transition, enable_summarization_node: bool):
        targets = [get_final_state(next_state, enable_summarization_node) for next_state in transition.next.state_ids]

        def _fan_out(state, _targets=targets):
            return [Send(target, {**state, PREV_STATE_NAMES_TO_MERGE: targets}) for target in _targets]

        workflow.add_conditional_edges(transition.id, _fan_out)

    def _evaluate_condition(
        self,
        state: AgentMessages,
        transition: WorkflowState,
        enable_summarization_node: bool | None = None,
    ) -> str:
        _enable = (
            enable_summarization_node
            if enable_summarization_node is not None
            else self.workflow_config.enable_summarization_node
        )
        return evaluate(state, transition, _enable)

    def _handle_condition(self, workflow: StateGraph, transition, enable_summarization_node: bool):
        source = transition.id
        condition = transition.next.condition
        then_state = get_final_state(condition.then, enable_summarization_node)
        otherwise_state = get_final_state(condition.otherwise, enable_summarization_node)
        transition_nodes = {then_state: then_state, otherwise_state: otherwise_state, source: source}

        workflow.add_conditional_edges(
            source,
            lambda state, _t=transition, _e=enable_summarization_node: self._evaluate_condition(state, _t, _e),
            transition_nodes,
        )

    def _handle_switch(self, workflow: StateGraph, transition, enable_summarization_node: bool):
        source = transition.id
        default_state = get_final_state(transition.next.switch.default, enable_summarization_node)
        transition_nodes = {default_state: default_state, source: source}

        for switch_case in transition.next.switch.cases:
            target = get_final_state(switch_case.state_id, enable_summarization_node)
            transition_nodes[target] = target

        workflow.add_conditional_edges(
            source,
            lambda state, _t=transition, _e=enable_summarization_node: self._evaluate_condition(state, _t, _e),
            transition_nodes,
        )

    def init_agent_node(
        self, state: WorkflowState, map_states: list[str], assistant: Assistant | VirtualAssistant | None = None
    ) -> Callable:
        return AgentNode(
            callbacks=self.callbacks,
            workflow_execution_service=self.workflow_execution_service,
            thought_queue=self.thought_queue,
            node_name=state.id,
            summarize_history=True,
            workflow_state=state,
            current_task_key=TASK_KEY if state.id in map_states else None,
            workflow_config=self.workflow_config,
            assistant=assistant,
            user_input=self.user_input,
            user=self.user,
            resume_execution=self.resume_execution,
            execution_id=self.execution_id,
            file_names=self.file_names,
            request_headers=self.request_headers,
            disable_cache=self.disable_cache,
        )

    def init_tool_node(self, state: WorkflowState, map_states: list[str]) -> Callable:
        """Initialize a node that calls a tool directly"""
        return ToolNode(
            callbacks=self.callbacks,
            workflow_execution_service=self.workflow_execution_service,
            thought_queue=self.thought_queue,
            node_name=state.id,
            summarize_history=True,
            workflow_state=state,
            current_task_key=TASK_KEY if state.id in map_states else None,
            workflow_config=self.workflow_config,
            assistant=None,
            user_input=self.user_input,
            user=self.user,
            resume_execution=self.resume_execution,
            execution_id=self.execution_id,
            request_headers=self.request_headers,
            file_names=self.file_names,
        )

    def init_sub_workflow_node(self, state: WorkflowState):
        from codemie.workflows.nodes.sub_workflow_node import SubWorkflowNode

        return SubWorkflowNode(
            callbacks=self.callbacks,
            workflow_execution_service=self.workflow_execution_service,
            thought_queue=self.thought_queue,
            workflow_state=state,
            node_name=state.id,
            execution_id=self.execution_id,
            workflow_config=self.workflow_config,
        )

    def find_map_nodes(self) -> list[str]:
        """
        Finds and returns the map state ID and task list key from the workflow configuration.
        """
        map_nodes = []
        for state in self.workflow_config.states:
            if state.next.iter_key:
                map_nodes.append(state.next.state_id or state.next.condition.then)
        return map_nodes

    @pyroscope_profile(
        lambda self, *a, **kw: {
            "operation": "workflow",
            "workflow_id": str(self.workflow_config.id or ""),
            "workflow_name": self.workflow_config.name or "",
            "project": self.workflow_config.project or "",
        }
    )
    def _stop_was_recorded(self) -> bool:
        """Tell whether a node wrote AUTHENTICATION_REQUIRED for the stop that reached the executor.

        The executor remembers what its own nodes wrote: the stored status can already belong to a resumed run.
        When none did, the stop is logged and the run takes the normal error path: it must not end as a success.
        """
        recorded = self.workflow_execution_service.stop_recorded
        if not recorded:
            logger.warning(
                f"Run stop reached the executor of {self.execution_id} but the stored status is not "
                "AUTHENTICATION_REQUIRED: treating it as an error"
            )
        return recorded

    def _execute_workflow_stream(self, enable_verbose_consumer: bool = False):  # noqa: PLR0912, PLR0915  # one pass over the stream events
        """
        Shared workflow execution logic for both background and streaming modes.

        Args:
            enable_verbose_consumer: Whether to start ThoughtConsumer for database persistence
        """
        # Count this root run for the whole method, so every way out (set-up error included)
        # removes it. A nested run (sub-workflow child) is not counted.
        with execution_registry.run(self.execution_id):
            # Set user context for LLM budget tracking in this workflow execution thread
            # This must be set here since background tasks don't inherit context from the request handler
            from codemie.rest_api.security.user_context import set_current_user

            # Bind the executing user into the request-scoped ContextVar for this background thread, so
            # per-user, membership-scoped credential resolution (per-user MCP mapping access checks) can
            # run. Set UNCONDITIONALLY (even to None) to overwrite any stale user left on a reused pool
            # thread; the matching reset in the finally below clears it after this execution. Fail closed:
            # None means get_current_user() is None and resolution surfaces nothing.
            set_current_user(self.user)

            # Same reasoning for the workflow being executed: the settings-handler chain resolves
            # integrations far from this plumbing, and reads the scope from here. Set unconditionally
            # so a reused pool thread cannot carry a previous execution's workflow into this one.
            from codemie.rest_api.security.workflow_context import set_current_workflow_id

            set_current_workflow_id(self.workflow_config.id if self.workflow_config else None)

            # Every model this run builds is created on this thread, so the origin belongs here too.
            # Unlike set_current_workflow_id above, which overwrites and is cleared to None, the origin
            # is restored from a token: a sub-workflow re-enters this method on the parent's thread, and
            # clearing on the way out would leave the rest of the parent's run with no origin at all.
            origin_token = publish_origin(TrafficOrigin.WORKFLOW)

            # The recovered flag belongs to the ROOT run only. A sub-workflow child enters this method on the
            # parent's thread and context: it neither sets nor resets the flag, so it keeps the root's value.
            recovered_token = set_recovered_run(self.automatic_resume)

            # propagated_span() attaches the OTel context captured in __init__ (HTTP handler thread)
            # so that workflow.execute and the ThoughtConsumer thread (which does DB writes) both
            # become children of the HTTP request span even though this method runs in a background
            # thread that does not inherit contextvars.
            # Must be done BEFORE starting ThoughtConsumer so that ThoughtConsumer.__init__
            # captures the correct (HTTP) context when it calls get_otel_context_for_thread().
            try:
                # A fresh model-access scope for the executing user: nodes and parallel branches (threads that copy
                # this context) resolve models for them, and their cohort is read once for the run.
                with (
                    model_access_scope(self.user.id if self.user else None),
                    propagated_span(self._otel_context, "workflow.execute", self._execute_span_attributes()),
                ):
                    chunks_collector = []
                    outcome = _StreamOutcome()
                    stopped = False
                    try:
                        self._run_stream_body(enable_verbose_consumer, chunks_collector, outcome)
                    except Exception as e:
                        refusal = find_refusal(e)
                        if refusal is None and not self._ownership.stopped:
                            raise
                        stopped = True
                        self._stop_after_refusal(refusal or e)
                    finally:
                        self._finalize_stream(outcome, stopped)
            finally:
                # Reset the ContextVars so a reused pool thread never carries this execution's user
                # or workflow into the next run (which may run for a different or no user, and
                # outside a workflow entirely).
                set_current_user(None)
                set_current_workflow_id(None)
                reset_origin(origin_token)
                reset_recovered_run(recovered_token)

    def _execute_span_attributes(self) -> dict[str, str]:
        return {
            "codemie.workflow_name": self.workflow_config.name or "",
            "codemie.workflow_id": str(self.workflow_config.id) if self.workflow_config.id else "",
            "codemie.execution_id": self.execution_id or "",
            "codemie.user_id": str(self.user.id) if self.user else "",
        }

    def _run_stream_body(
        self, enable_verbose_consumer: bool, chunks_collector: list, outcome: "_StreamOutcome"
    ) -> None:
        try:
            # Inside the try so a setup failure ends the run FAILED instead of leaving it IN_PROGRESS.
            self._set_user_run_context()
            outcome.consumer_future = self._start_thought_consumer_if_enabled(enable_verbose_consumer)
            graph_config = self._build_graph_config()
            self._run_workflow_execution(graph_config, chunks_collector)
            outcome.workflow_succeeded = True
        except RecoveryRecordExistsError:
            # Another pod owns this execution: run nothing and touch no status or data,
            # only the summary.
            outcome.record_exists = True
            request_summary_manager.clear_summary(self.execution_id)
            logger.error(f"Recovery record already exists for execution {self.execution_id}; not starting")
        except InterruptedException as e:
            self._handle_interrupt(str(e.message), e.interrupted_state, chunks_collector, e.checkpoint_state)
        except RUN_STOP_EXCEPTIONS as stop:
            # The node already wrote AUTHENTICATION_REQUIRED. The run is stopped, not failed:
            # finish() keeps the status and releases the recovery record as an interruption.
            if self._stop_was_recorded():
                outcome.workflow_succeeded = True
            else:
                record_exception_on_span(stop)
                self._handle_task_exception(stop, chunks_collector)
        except Exception as e:
            # A parallel branch may have stopped the run: then this error belongs to no owner either.
            if find_refusal(e) is not None or self._ownership.stopped:
                raise
            record_exception_on_span(e)
            self._handle_task_exception(e, chunks_collector)

    def _finalize_stream(self, outcome: "_StreamOutcome", stopped: bool) -> None:
        self.thought_queue.close()
        self._drain_thought_consumer(outcome.consumer_future)
        stopped = stopped or self._ownership.stopped
        if outcome.workflow_succeeded and not stopped:
            stopped = self._finish_unless_refused()
        if stopped:
            return
        if self.delete_on_completion and not outcome.record_exists:
            self._auto_delete_execution()
        # Clear trace context to prevent memory leaks
        get_observability_provider().clear_workflow_trace_context(self.execution_id)
        VirtualAssistantService.delete_by_execution_id(self.execution_id)

    def raise_if_ownership_lost(self) -> None:
        """Raise ``OwnershipLostError`` when this run stopped after a refused write.

        ``stream()`` consumes the refusal and returns, so a parent that runs this executor as a child calls this
        to stop as well instead of handling the child's outcome.
        """
        self._ownership.ensure_active()

    def _stop_after_refusal(self, refusal: Exception) -> None:
        """A write was refused: another owner runs this execution. Write nothing more, only drop local state."""
        self._ownership.mark_stopped()
        request_summary_manager.clear_summary(self.execution_id)
        logger.warning(f"Execution {self.execution_id} stopped, ownership lost: {refusal}")

    def _finish_unless_refused(self) -> bool:
        """Write the final status. True when the write was refused and the run stopped."""
        try:
            self.workflow_execution_service.finish()
        except OwnershipLostError as refusal:
            self._stop_after_refusal(refusal)
            return True
        return False

    def _set_user_run_context(self) -> None:
        """Bind the user's logging and LiteLLM context (budget attribution may hit the DB) to this thread."""
        if not self.user:
            return
        from codemie.configs.logger import set_logging_info

        username = self.user.username or self.user.id
        set_logging_info(
            uuid=self.execution_id, user_id=self.user.id, conversation_id=self.execution_id, username=username
        )

        # Set LiteLLM context with user's credentials for workflow execution
        # This ensures all LLM invocations in workflow nodes use the user's LiteLLM key
        from codemie.service.llm_service.utils import set_llm_context

        set_llm_context(self.workflow_config, None, self.user)

        logger.debug(
            f"Set user context for workflow execution: username={username}, "
            f"execution_id={self.execution_id}, project={self.workflow_config.project}"
        )

    def _start_thought_consumer_if_enabled(self, enable_verbose_consumer: bool):
        """Start ThoughtConsumer for database persistence if enabled."""
        if enable_verbose_consumer:
            return ThoughtConsumer.run(execution_id=self.execution_id, message_queue=self.thought_queue)
        return None

    def _drain_thought_consumer(self, consumer_future) -> None:
        if consumer_future is None:
            return
        try:
            consumer_future.result(timeout=30)
        except Exception as exc:
            logger.error(f"ThoughtConsumer failed to drain: {exc}")

    def _build_graph_config(self) -> RunnableConfig:
        """Build LangGraph configuration with callbacks and limits."""
        recursion_limit = self.workflow_config.recursion_limit or RECURSION_LIMIT
        max_concurrency = self.workflow_config.get_max_concurrency()

        graph_config = RunnableConfig(
            configurable={"thread_id": self.execution_id},
            recursion_limit=recursion_limit,
            max_concurrency=max_concurrency,
            callbacks=[],
        )

        provider = get_observability_provider()

        if handler := provider.get_callback_handler():
            handlers = list(handler) if isinstance(handler, list) else [handler]
            # The graph config is shared by all nodes; the callback prices each node's own model
            # captured at on_chat_model_start, so no single llm_model is passed here.
            graph_config["callbacks"].extend(with_langfuse_cost_callback(handlers, None))

        if provider.is_enabled():
            # Create trace context for workflow trace unification
            trace_context = provider.create_workflow_trace_context(
                execution_id=self.execution_id,
                workflow_id=self.workflow_config.id,
                workflow_name=self.workflow_config.name,
                user_id=str(self.user.id) if self.user else None,
                session_id=self.session_id,
                tags=self.tags,
            )

            # Add metadata from trace context (Langfuse-specific keys; Phoenix uses OTEL attributes)
            if trace_context and getattr(trace_context, "metadata", None):
                graph_config["run_name"] = trace_context.metadata.get("run_name")
                if "metadata" not in graph_config:
                    graph_config["metadata"] = {}
                graph_config["metadata"].update(trace_context.metadata)

        return graph_config

    def _inject_resume_input(self, workflow: CompiledStateGraph, config: RunnableConfig) -> None:
        """When user resumes with the message, inject the message to the workflow"""
        if not (self.resume_execution and self.user_input):
            return

        parsed_context = parse_from_string_representation(self.user_input)

        if not isinstance(parsed_context, dict):
            parsed_context = {}

        workflow.update_state(
            config,
            {
                MESSAGES_VARIABLE: [HumanMessage(content=self.user_input)],
                CONTEXT_STORE_VARIABLE: parsed_context,
            },
        )

    def _run_workflow_execution(self, graph_config: RunnableConfig, chunks_collector: list):
        """Execute the workflow and collect output chunks."""
        inputs = self.on_workflow_start()
        if inputs is _SKIP_RUN:
            return
        graph_config["configurable"]["thread_id"] = self.execution_id
        self._sync_checkpoint_durability = bool(
            workflow_recovery.is_workflow_recovery_enabled()
            or (self.resume_execution and self.workflow_execution_config and self.workflow_execution_config.checkpoints)
        )
        checkpoint_enabled = bool(self._interrupt_before_states or self._sync_checkpoint_durability)
        if (service := getattr(self, "workflow_execution_service", None)) is not None:
            service.stop_is_resumable = self._stop_can_be_resumed(
                recovery_enabled=bool(workflow_recovery.is_workflow_recovery_enabled()),
                checkpoint_enabled=checkpoint_enabled,
            )
        if self._compiled_graph is not None and bool(self._compiled_graph.checkpointer) == checkpoint_enabled:
            self._inject_user_context(self._compiled_graph)
            if isinstance(self._compiled_graph.checkpointer, CheckpointSaver):
                # A pooled graph is held by one executor at a time: its saver writes under this run's ownership.
                self._compiled_graph.checkpointer.bind_ownership(self._ownership)
            workflow = self._compiled_graph
        else:
            # Never change a shared graph's checkpointer: an incompatible pooled
            # graph remains available for another execution with matching policy.
            workflow = self._init_workflow(checkpoint_enabled=checkpoint_enabled)
        self._inject_resume_input(workflow, graph_config)
        # The recovered flag is the root's: a sub-workflow child of a recovered run is gated too.
        if self.automatic_resume or is_recovered_run():
            self._stop_before_unconfirmed_step(workflow, graph_config)
        self._process_workflow_chunks(workflow, inputs, graph_config, chunks_collector)
        self._check_for_interruption(workflow, graph_config)

    @staticmethod
    def _stop_can_be_resumed(*, recovery_enabled: bool, checkpoint_enabled: bool) -> bool:
        """Tell whether a sign-in stop of this run is held for a resume.

        Both are needed: recovery manages the run (flag off: the stop acts as on main, even with `interrupt_before`),
        and the run has a checkpointer (without one there is no step to resume from, and the resume gives a 409).
        """
        return recovery_enabled and checkpoint_enabled

    def _stop_before_unconfirmed_step(self, workflow, graph_config: RunnableConfig) -> None:
        """Do not let an automatic resume run a step that waits for the user's confirmation.

        The graph saves the checkpoint before a gated step, and only then the run writes INTERRUPTED. When the pod
        stops between the two, a stream with no input would continue into the gated step. The run ends as
        interrupted instead, as at the first stop.
        """
        gated = set(self._interrupt_before_states)
        if not gated:
            return
        state = workflow.get_state(config=graph_config)
        if state.next and gated.intersection(state.next):
            self._check_for_interruption(workflow, graph_config)

    def _process_workflow_chunks(self, workflow, inputs, graph_config: RunnableConfig, chunks_collector: list):
        """Stream workflow chunks and collect final summaries."""

        stream_options = {"durability": "sync"} if self._sync_checkpoint_durability else {}
        for chunk in workflow.stream(inputs, config=graph_config, **stream_options):
            if not chunk:
                continue

            self._collect_final_summaries_from_chunk(chunk, chunks_collector)

    def _collect_final_summaries_from_chunk(self, chunk, chunks_collector: list):
        """Extract and collect final_summary messages from workflow chunk."""
        for value in chunk.values():
            if self._is_final_summary(value):
                message = f"{value['final_summary']}"
                chunks_collector.append(message)

    def _is_final_summary(self, value) -> bool:
        """Check if chunk value contains a final summary."""
        return value and isinstance(value, dict) and "final_summary" in value

    def _check_for_interruption(self, workflow, graph_config: RunnableConfig):
        """Check if workflow was interrupted and raise exception if needed."""
        if not self._interrupt_before_states:
            return

        state = workflow.get_state(config=graph_config)
        if state.next:
            last_message = state.values['messages'][-1].content
            interrupted_state = next((s for s in state.next if s in self._interrupt_before_states), state.next[0])
            checkpoint_values = {
                k: v
                for k, v in state.values.items()
                if k not in (PREVIOUS_EXECUTION_STATE_NAMES, PREVIOUS_EXECUTION_STATE_ID)
            }
            try:
                serialized_checkpoint = check_state_size(
                    serialize_state(checkpoint_values),
                    self.execution_id or "",
                )
            except Exception:
                serialized_checkpoint = None
            raise InterruptedException(last_message, interrupted_state, serialized_checkpoint)

    def stream(self):
        """Execute workflow in background mode with ThoughtConsumer for database persistence"""
        self._execute_workflow_stream(enable_verbose_consumer=True)

    def stream_to_client(self):
        """
        Stream workflow execution directly to client via ThreadedGenerator.

        Also enables ThoughtConsumer for database persistence when using DualQueue,
        allowing thoughts to be saved even during streaming mode.
        """
        self._execute_workflow_stream(enable_verbose_consumer=True)

    def _create_recovery_record_if_managed(self) -> None:
        """Create the Redis recovery record of a root execution and mark its row managed. Runs on the worker thread."""
        if getattr(self, "manage_recovery", False) is not True or not workflow_recovery_hooks.is_active():
            return
        row = self.workflow_execution_config
        # No row (deleted before the start), a child, or a row already aborted: nothing to manage.
        if (
            row is None
            or row.parent_execution_id is not None
            or row.overall_status == WorkflowExecutionStatusEnum.ABORTED
        ):
            return
        result = workflow_recovery_hooks.create_record(self.execution_id)
        if result == workflow_recovery_hooks.EXISTS:
            raise RecoveryRecordExistsError(self.execution_id)
        if result == workflow_recovery_hooks.CREATED:
            # D19: generation 1 marks the root row as managed. The caller re-reads the row after this write,
            # so the run holds generation 1. Any other answer leaves the row null and the run unmanaged.
            WorkflowExecution.set_recovery_generation(row.id, None, 1)

    def _acquire_ownership(self, inherited: Ownership | None = None) -> None:
        """Hold the recovery generation of the row just read; a child holds the generation of its root row.

        A resumed root holds the generation it claimed, and a child holds the generation of its parent, not the one the
        row has now: when another pod took the execution over meanwhile, the row is newer and the run must be refused.
        """
        row = self.workflow_execution_config
        if row is None:
            return
        # A root whose caller holds no generation (unmanaged) still reads its row; a child always follows its parent.
        if inherited is not None and inherited.managed and (row.parent_execution_id or inherited.held is not None):
            self._ownership.acquire(inherited.held, inherited.root_execution_id or self.execution_id)
            return
        root_id, root_row = self.execution_id, row
        if row.parent_execution_id:
            root_id = workflow_recovery_hooks.find_root_id(self.execution_id, row)
            root_row = WorkflowService.find_workflow_execution_by_id(root_id) if root_id != self.execution_id else row
        self._ownership.acquire(getattr(root_row, "recovery_generation", None), root_id)

    def on_workflow_start(self):
        if self.user_input:
            input_message = HumanMessage(content=self.user_input)
            messages = [input_message]
            initial_context = parse_from_string_representation(self.user_input)
            if not isinstance(initial_context, dict):
                initial_context = {}
        else:
            messages = []
            initial_context = {}
        if self.file_names:
            from codemie_tools.base.file_object import FileObject

            initial_context[FILE_NAMES_CONTEXT_KEY] = [FileObject.from_encoded_url(fn).name for fn in self.file_names]
        if self.request_headers:
            safe_headers = {
                k: v.replace("\r", "").replace("\n", "")
                for k, v in self.request_headers.items()
                if k.lower() not in _SENSITIVE_HEADER_NAMES
            }
            if safe_headers:
                initial_context[PROPAGATED_HEADERS_CONTEXT_KEY] = safe_headers
        if self.resume_execution and self.execution_id:
            inputs = None  # None means langchain will use the last checkpoint
            self.workflow_execution_config = WorkflowService.find_workflow_execution_by_id(self.execution_id)
            self._acquire_ownership(self.held_ownership)
            # Idempotent and ABORTED-preserving: the resume service may have already set IN_PROGRESS.
            if self.workflow_execution_service.start_progress() is None:
                # ABORTED or missing: running the graph would spend tokens with no terminal status recorded.
                logger.warning(f"Execution {self.execution_id} is aborted or missing; resume does not run the graph")
                return _SKIP_RUN
            # The payload of the earlier stop is not this run's output: it must not show at INTERRUPTED either.
            self.workflow_execution_service.clear_stop_output()
            self.workflow_execution_service.resume_states()
        elif self.execution_id:
            # If the execution already present (normal flow from the frontend)
            # Store user_input as string directly
            inputs = {MESSAGES_VARIABLE: messages, CONTEXT_STORE_VARIABLE: initial_context, USER_INPUT: self.user_input}
            logger.debug(f"Streaming workflow. Name={self.workflow_config.name}. UserInput={messages}")
            self.workflow_execution_config = WorkflowService.find_workflow_execution_by_id(self.execution_id)
            self._create_recovery_record_if_managed()
            # Re-read after the record is created: the generation held for the run must be the current one.
            self.workflow_execution_config = WorkflowService.find_workflow_execution_by_id(self.execution_id)
            self._acquire_ownership(self.held_ownership)
        else:
            # Store user_input as string directly
            inputs = {MESSAGES_VARIABLE: messages, CONTEXT_STORE_VARIABLE: initial_context, USER_INPUT: self.user_input}
            logger.debug(f"Streaming workflow. Name={self.workflow_config.name}. UserInput={messages}")
            self.workflow_execution_config = WorkflowService.create_workflow_execution(
                self.workflow_config, self.user.as_user_model(), self.user_input
            )
            self.execution_id = self.workflow_execution_config.execution_id
        return inputs

    @property
    def _interrupt_before_states(self):
        """Returns array of states to wait for user confirmation"""
        return [state.id for state in self.workflow_config.states if state.interrupt_before]

    def _handle_interrupt(
        self,
        message: str,
        interrupted_state: str,
        chunks_collector: List[str],
        checkpoint_state: dict | None = None,
    ) -> None:
        """Handle when workflow was interrupted by user"""
        self.workflow_execution_service.interrupt(interrupted_state, checkpoint_state)

        chunks_collector.append(self.INTERRUPT_CONFIRMATION_MSG)
        chunks_collector.append(message)
        logger.info("Workflow was interrupted")

    def _handle_task_exception(self, e: Exception, chunks_collector: List[str]) -> None:
        """Handle when an exception is raised during the workflow execution"""
        self.contract_failure = isinstance(getattr(e, "original_exc", None) or e, CONTRACT_FAILURE_TYPES)
        stacktrace = traceback.format_exc()
        exception_type = type(e).__name__
        error_message = str(e)
        full_error_message = f"An error occured during execution: \n {exception_type}: {error_message}"

        state_id = self.workflow_execution_service.start_state(workflow_state_id="AI/Run Thoughts", task="")
        logger.error(full_error_message)
        self.thought_queue.send(
            StreamedGenerationResult(
                thought=Thought(
                    id=str(uuid.uuid4()),
                    in_progress=False,
                    message=full_error_message,
                    author_type=ThoughtAuthorType.System.value,
                    author_name=exception_type,
                ),
                context={"execution_state_id": state_id},
            ).model_dump_json()
        )

        self.workflow_execution_service.finish_state(
            execution_state_id=state_id, output=error_message, status=WorkflowExecutionStatusEnum.FAILED
        )

        self.workflow_execution_service.fail(error_class=exception_type, error_message=error_message)

        chunks_collector.append(f"AI Agent run failed with error: {exception_type}: {error_message}")

        logger.error(f"AI Agent run failed with error: {stacktrace}", exc_info=True)

    def _auto_delete_execution(self):
        """Auto-delete workflow execution after completion if delete_on_completion is set."""
        try:
            execution = WorkflowService.find_workflow_execution_by_id(self.execution_id)
            if not execution:
                logger.warning(f"Cannot auto-delete: execution {self.execution_id} not found")
                return

            # Only delete on terminal states (success/failure), not interrupt/abort
            terminal_states = (WorkflowExecutionStatusEnum.SUCCEEDED, WorkflowExecutionStatusEnum.FAILED)
            if execution.overall_status not in terminal_states:
                logger.info(
                    f"Skipping auto-delete for execution {self.execution_id}: "
                    f"status={execution.overall_status}, not terminal"
                )
                return

            # Skip auto-delete only if the linked conversation still exists
            if execution.conversation_id:
                from codemie.rest_api.models.conversation import Conversation

                if Conversation.exists(execution.conversation_id):
                    logger.warning(
                        f"Skipping auto-delete for execution {self.execution_id}: "
                        f"linked to conversation {execution.conversation_id}"
                    )
                    return
                logger.info(
                    f"Conversation {execution.conversation_id} no longer exists; "
                    f"proceeding with auto-delete for execution {self.execution_id}"
                )

            # Langfuse trace safety: By this point (finally block of _execute_workflow_stream),
            # all LangGraph callbacks have fired and any Langfuse trace is already formed
            # and queued in the SDK's internal buffer for async sending. No explicit check needed.
            WorkflowExecution.delete(execution.id)
            logger.info(f"Auto-deleted workflow execution {self.execution_id}")
        except Exception as e:
            logger.error(f"Failed to auto-delete workflow execution {self.execution_id}: {e}")
