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

import json
import traceback
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Generic, TypeVar, Type, Any, Optional

from langgraph.types import Command

from codemie.chains.base import (
    StreamedGenerationResult,
    WorkflowStateEvent,
    WorkflowStateEventType,
)
from codemie.configs import logger
from codemie.core.dependecies import scoped_llm_context
from codemie.core.exceptions import (
    MCPAuthenticationRequiredException,
    ModelAvailabilityException,
    NoCommonModelException,
    NotFoundException,
    OwnershipLostError,
    TaskException,
    RUN_STOP_EXCEPTIONS,
    UserTokenRequiredException,
)
from codemie.core.workflow_models import (
    WorkflowExecutionStatusEnum,
    WorkflowExecutionState,
    WorkflowState,
    WorkflowConfig,
)
from codemie.core.thought_queue import ThoughtQueue
from codemie.rest_api.models.assistant import AssistantBase
from codemie.rest_api.models.guardrail import GuardrailEntity, GuardrailSource
from codemie.service.guardrail.guardrail_service import GuardrailService
from codemie.service.guardrail.utils import EntityConfig
from codemie.service.llm.model_access import ModelAccess
from codemie.service.llm.model_access_context import cohort_list, current_user_id
from codemie.service.llm.model_availability_service import ModelAvailabilityService
from codemie.service.workflow_execution import WorkflowExecutionService
from codemie.service.workflow_service import WorkflowService
from codemie.workflows.callbacks.base_callback import BaseCallback
from codemie.workflows.ownership import find_refusal
from codemie.workflows.constants import (
    CONTEXT_STORE_VARIABLE,
    END_NODE,
    FIRST_STATE_IN_ITERATION,
    GUARDRAIL_CHECKED_FLAG,
    ITER_SOURCE,
    ITERATION_NODE_NUMBER_KEY,
    OUTER_ITERATION_NODE_NUMBER_KEY,
    OUTER_TOTAL_ITERATIONS_KEY,
    PREV_STATE_NAMES_TO_MERGE,
    MESSAGES_VARIABLE,
    ABORTED_MSG,
    NEXT_KEY,
    PREVIOUS_EXECUTION_STATE_NAMES,
    TASK_KEY,
    TOTAL_ITERATIONS_KEY,
    PREVIOUS_EXECUTION_STATE_ID,
    SUMMARIZE_MEMORY_NODE,
)
from codemie.workflows.context_rules import build_context_update, output_key_context_value
from codemie.workflows.contracts.reader import ContractForm, classify_output_contract, read_input_contract_fields
from codemie.workflows.runtime_contracts import (
    RuntimeContractChecker,
    finding_identity,
    runtime_checks_enabled,
)
from codemie.workflows.utils import (
    prepare_messages,
    get_context_store_from_state_schema,
    parse_from_string_representation,
    evaluate_next_candidate,
    exclude_prior_messages,
    serialize_state,
    check_state_size,
)
from codemie.workflows.utils.guardrail_replacement_utils import extract_message_texts, update_message_texts

StateSchemaType = TypeVar('StateSchemaType', bound=dict[str, Any])


class ExecutionAbortedException(Exception):
    pass


def _apply_cohort(
    workflow_config: WorkflowConfig, model: str | None, context: str, *, fail_open: bool = False
) -> str | None:
    """Swap a resolved model the user's cohort does not allow; raise NoCommonModelException if none is.

    Runs after the resolvers' own try/except, so fail_open never hides NoCommonModelException. Any other
    ModelAvailabilityException or NotFoundException (a deleted or broken project read by the project step)
    honours fail_open like the resolvers do: logged, and the resolved model is kept. Does nothing when no
    cohort limit applies, which keeps today's resolution.
    """
    if not model or cohort_list(context) is None:
        return model
    project = None if workflow_config.is_global else workflow_config.project
    try:
        return ModelAccess.for_user(current_user_id(), project).choose([model], context=context)
    except NoCommonModelException:
        raise
    except (ModelAvailabilityException, NotFoundException) as e:
        if not fail_open:
            raise
        logger.warning(
            f"cohort_step_event=resolution_failed context={context} model={model} "
            f"project={workflow_config.project} error={e}"
        )
        return model


class BaseNode(ABC, Generic[StateSchemaType]):
    # False for a class whose output shape is fixed by the class: the save-time model ignores a declared output
    # contract on it (`_fixed_output_effect` in contracts/effects.py), so the runtime does not check it either.
    checks_declared_output_contract: bool = True

    def __init__(
        self,
        callbacks: list[BaseCallback],
        workflow_execution_service: WorkflowExecutionService,
        thought_queue: ThoughtQueue,
        node_name: Optional[str] = "",
        execution_id: Optional[str] = None,
        workflow_state: WorkflowState = None,
        workflow_config: Optional[WorkflowConfig] = None,
        *args,
        **kwargs,
    ):
        """Initialize the BaseNode with required services and configuration.

        Args:
            callbacks: List of callback handlers for node lifecycle events
            workflow_execution_service: Service for managing workflow execution states
            thought_queue: Queue for managing AI agent thoughts and reasoning
            node_name: Optional name identifier for this node. Defaults to class name if empty
            execution_id: Optional unique identifier for the current execution
            workflow_state: Configuration and state information for the workflow
            workflow_config: Optional workflow configuration containing assistants, tools, and settings
            *args: Additional positional arguments passed to child classes
            **kwargs: Additional keyword arguments passed to child classes
        """
        self.node_name = node_name
        self.callbacks = callbacks
        self.workflow_execution_service = workflow_execution_service
        self.thought_queue = thought_queue
        self.execution_id = execution_id
        self.workflow_state: WorkflowState = workflow_state
        self.workflow_config: Optional[WorkflowConfig] = workflow_config
        self.args = args
        self.kwargs = kwargs

    def resolve_user_override_model(self, requested_model: str | None, fail_open: bool = False) -> str | None:
        """The requested model if the user's override allows it, else its fallback; None if no override applies.

        Args:
            fail_open: Same contract as resolve_execution_model. When True, a ModelAvailabilityException/
                NotFoundException from resolution is logged and swallowed, and None is returned so the
                caller continues with project-level resolution instead of aborting the workflow run.
        """
        if not self.workflow_config:
            return None
        user = self.kwargs.get("user")
        try:
            resolved = ModelAvailabilityService.resolve_user_override_model(
                requested_model=requested_model,
                user_id=getattr(user, "id", None),
                project_name=self.workflow_config.project,
                is_global=self.workflow_config.is_global,
            )
        except NoCommonModelException:
            raise
        except (ModelAvailabilityException, NotFoundException) as e:
            if not fail_open:
                raise
            logger.warning(
                f"user_model_override=resolution_failed "
                f"requested_model={requested_model or 'None'} "
                f"project={self.workflow_config.project} "
                f"execution_id={self.execution_id} "
                f"error={e}"
            )
            return None
        return _apply_cohort(self.workflow_config, resolved, "workflow_user_override", fail_open=fail_open)

    def resolve_execution_model(
        self, requested_model: Optional[str], fallback_model: str = "", fail_open: bool = False
    ) -> tuple[str, bool]:
        """Resolve the model to use for this node, falling back to the project default when needed.

        Shared by every node that needs project-aware model resolution so the lookup
        and logging aren't duplicated per node.

        Args:
            fail_open: When True, a ModelAvailabilityException/NotFoundException from
                resolution is caught and swallowed, returning the originally requested
                model unchanged. Use this when the call happens outside the node's own
                try/except (e.g. during execution-context setup, before BaseNode.__call__'s
                error handling is active) so a resolution failure can't abort the whole
                workflow run instead of just degrading this node's model choice.

        Returns:
            (actual_model, was_fallback_applied)
        """
        if not self.workflow_config:
            return requested_model or fallback_model, False

        try:
            resolved_model, was_fallback = ModelAvailabilityService.resolve_model_for_execution(
                requested_model=requested_model,
                project_name=self.workflow_config.project,
                is_global=self.workflow_config.is_global,
                fallback_model=fallback_model,
            )
        except NoCommonModelException:
            raise
        except (ModelAvailabilityException, NotFoundException) as e:
            if not fail_open:
                raise
            logger.warning(
                f"model_availability=resolution_failed "
                f"requested_model={requested_model or 'None'} "
                f"project={self.workflow_config.project} "
                f"execution_id={self.execution_id} "
                f"error={e}"
            )
            resolved_model, was_fallback = requested_model or fallback_model, False

        cohort_model = _apply_cohort(self.workflow_config, resolved_model, "workflow_execution", fail_open=fail_open)
        was_fallback = was_fallback or cohort_model != resolved_model
        resolved_model = cohort_model

        if was_fallback:
            logger.info(
                f"model_availability=fallback_applied "
                f"requested_model={requested_model or 'None'} "
                f"fallback_model={resolved_model} "
                f"project={self.workflow_config.project} "
                f"execution_id={self.execution_id}"
            )

        return resolved_model, was_fallback

    @abstractmethod
    def execute(self, state_schema: Type[StateSchemaType], execution_context: dict) -> Any:
        """Execute the main logic of this node.

        This is an abstract method that must be implemented by child classes.
        It contains the core functionality that the node performs during workflow execution.

        Args:
            state_schema: The current state schema containing workflow data and messages
            execution_context: Dictionary containing execution context variables and services

        Returns:
            Any: The result of the node execution, which will be processed by post_process_output

        Raises:
            NotImplementedError: If not implemented by child class
        """
        pass

    @abstractmethod
    def get_task(self, state_schema: Type[StateSchemaType], *arg, **kwargs):
        """Get the task description for this node.

        This is an abstract method that must be implemented by child classes.
        It should return a string describing what task this node is performing,
        which is used for logging, monitoring, and user feedback.

        Args:
            state_schema: The current state schema containing workflow data and messages
            *arg: Additional positional arguments
            **kwargs: Additional keyword arguments

        Returns:
            str: A human-readable description of the task being performed

        Raises:
            NotImplementedError: If not implemented by child class
        """
        pass

    def __call__(self, state_schema: Type[StateSchemaType]):
        """Run the node; its own LLM attribution is undone afterwards (EPMCDME-16625).

        LangGraph runs a lone task inline in the caller's context, so a node's billing context would
        otherwise be inherited by the nodes and workflow code that run after it.
        """
        with scoped_llm_context():
            return self._call_node(state_schema)

    def _call_node(self, state_schema: Type[StateSchemaType]):  # noqa: PLR0911 - one return per lifecycle exit
        """Execute the node with full lifecycle management.

        This method orchestrates the complete node execution lifecycle including:
        - Pre-execution hooks and checks
        - Callback notifications
        - Actual execution
        - Post-processing
        - Error handling
        - State finalization

        Args:
            state_schema: The current state schema containing workflow data and messages

        Returns:
            dict: Updated state schema with execution results and next step information

        Raises:
            ExecutionAbortedException: If execution is aborted during processing
            Exception: Any exception from the execute method is re-raised after cleanup
        """
        try:
            execution_context = self.generate_execution_context(state_schema)
        except RUN_STOP_EXCEPTIONS as stop:
            # An agent step builds its assistant and loads its MCP tools here, before the lifecycle below starts.
            return self._stop_during_setup(stop, state_schema)

        if command := self.before_execution(state_schema, execution_context, self.args, self.kwargs):
            logger.info(f"Redirecting to: {command}, from: {self.get_node_name(state_schema)}")
            return command

        task = self.get_task(state_schema, self.args, self.kwargs)
        current_node_name = self.get_node_name(state_schema)

        execution_state_id = self.workflow_execution_service.start_state(
            workflow_state_id=current_node_name,
            task=task,
            preceding_state_ids=state_schema.get(PREVIOUS_EXECUTION_STATE_NAMES),
            state_id=self.node_name,
            iteration_number=state_schema.get(ITERATION_NODE_NUMBER_KEY),
        )
        self._record_incoming_transition(state_schema, execution_state_id)
        raw_output = None

        try:
            raw_output, final_state = self._run_success_path(
                state_schema, execution_context, execution_state_id, task, current_node_name
            )
            return final_state
        except ExecutionAbortedException:
            self.workflow_execution_service.abort_state(execution_state_id)
            return {MESSAGES_VARIABLE: [ABORTED_MSG], NEXT_KEY: [END_NODE]}
        except RUN_STOP_EXCEPTIONS as e:
            # The stop leaves the node: the graph stops and the checkpoint keeps this step as next.
            self._handle_mcp_auth_required(e, execution_state_id, current_node_name)
            if self._stop_only_ends_node(e):
                return {NEXT_KEY: [END_NODE]}
            raise
        except Exception as e:
            if isinstance(e, TaskException) and isinstance(e.original_exc, RUN_STOP_EXCEPTIONS):
                # A stop wrapped by a lower layer is still a stop: unwrap it and stop the run.
                self._handle_mcp_auth_required(e.original_exc, execution_state_id, current_node_name)
                if self._stop_only_ends_node(e.original_exc):
                    return {NEXT_KEY: [END_NODE]}
                raise e.original_exc from e
            return self._handle_execution_exception(e, execution_state_id)
        finally:
            self.after_execution(result=raw_output, state_schema=state_schema, args=self.args, kwargs=self.kwargs)

    def _stop_only_ends_node(self, stop: Exception) -> bool:
        """Tell whether the stop must act as before this feature: the node ends and the graph goes on.

        A run with no checkpointer (workflow recovery off, no `interrupt_before`) cannot hold a stopped step: the
        checkpoint a resume needs does not exist. Only the MCP sign-in stop can reach such a run, and it keeps its
        old behaviour there. A run that has a checkpointer re-raises, so the checkpoint keeps the stopped step.
        """
        resumable = getattr(self.workflow_execution_service, "stop_is_resumable", True)
        return isinstance(stop, MCPAuthenticationRequiredException) and resumable is False

    def _stop_during_setup(self, stop: Exception, state_schema: Type[StateSchemaType]):
        """Record a stop that left `generate_execution_context`: the node has no state row yet, so it starts one."""
        task = self.get_task(state_schema, self.args, self.kwargs)
        current_node_name = self.get_node_name(state_schema)
        execution_state_id = self.workflow_execution_service.start_state(
            workflow_state_id=current_node_name,
            task=task,
            preceding_state_ids=state_schema.get(PREVIOUS_EXECUTION_STATE_NAMES),
            state_id=self.node_name,
            iteration_number=state_schema.get(ITERATION_NODE_NUMBER_KEY),
        )
        self._record_incoming_transition(state_schema, execution_state_id)
        self._handle_mcp_auth_required(stop, execution_state_id, current_node_name)
        if self._stop_only_ends_node(stop):
            return {NEXT_KEY: [END_NODE]}
        raise stop

    def _record_incoming_transition(
        self,
        state_schema: Type[StateSchemaType],
        execution_state_id: str,
    ) -> None:
        """Record transition from previous state to current state with incoming context snapshot."""
        previous_state_id = state_schema.get(PREVIOUS_EXECUTION_STATE_ID)
        state_for_serialization = {
            k: v
            for k, v in state_schema.items()
            if k not in (PREVIOUS_EXECUTION_STATE_NAMES, PREVIOUS_EXECUTION_STATE_ID)
        }
        serialized_state = serialize_state(state_for_serialization)
        checked_state = check_state_size(serialized_state, self.workflow_execution_service.workflow_execution_id)

        self.workflow_execution_service.record_transition(
            from_state_id=previous_state_id,
            to_state_id=execution_state_id,
            workflow_context=checked_state,
        )

    def _run_success_path(
        self,
        state_schema: Type[StateSchemaType],
        execution_context: dict,
        execution_state_id: str,
        task: str,
        current_node_name: str,
    ) -> tuple[Any, Any]:
        if self._is_execution_aborted():
            raise ExecutionAbortedException

        for callback in self.callbacks:
            callback.on_node_start(
                state_id=execution_state_id,
                node_name=current_node_name,
                task=task,
                execution_context=execution_context,
            )

        # A parallel branch may have lost ownership while this node waited: start no new LLM or tool call.
        self.workflow_execution_service.ownership.ensure_active()
        checks_enabled = runtime_checks_enabled()
        if checks_enabled:
            self._check_runtime_input(state_schema, execution_state_id)

        raw_output = self.execute(state_schema, execution_context)
        processed_output = self.post_process_output(state_schema, task, raw_output)

        aborted = self._is_execution_aborted()
        if checks_enabled and not aborted:
            self._check_runtime_output(state_schema, processed_output, execution_state_id)

        status = WorkflowExecutionStatusEnum.ABORTED if aborted else WorkflowExecutionStatusEnum.SUCCEEDED

        truncated = getattr(raw_output, "truncated", False)

        self.workflow_execution_service.finish_state(
            execution_state_id=execution_state_id,
            output=processed_output,
            status=status,
            truncated=truncated,
        )

        for callback in self.callbacks:
            callback.on_node_end(
                output=processed_output,
                execution_state_id=execution_state_id,
                execution_context=execution_context,
                truncated=truncated,
            )

        final_state = self.finalize_and_update_state(
            raw_output=raw_output,
            processed_output=processed_output,
            success=True,
            state_schema=state_schema,
        )

        prev_state_names = self._get_prev_state_names(state_schema, raw_output)

        if isinstance(final_state, Command):
            update = dict(final_state.update) if final_state.update else {}
            update[PREVIOUS_EXECUTION_STATE_NAMES] = prev_state_names
            update[PREVIOUS_EXECUTION_STATE_ID] = execution_state_id
            final_state = Command(goto=final_state.goto, update=update)
        else:
            final_state[PREVIOUS_EXECUTION_STATE_NAMES] = prev_state_names
            final_state[PREVIOUS_EXECUTION_STATE_ID] = execution_state_id

        return raw_output, final_state

    def _readable_input_context(self, state_schema: Type[StateSchemaType]) -> dict:
        """The values this node can read as input: the context store plus the iteration item on the first state.

        Subclasses override this to mirror how they resolve placeholders. Returns a new dict. Tool nodes use it as is:
        arguments resolve against the whole store plus the item, and `input_key` only narrows where a tool looks, not
        what the node is declared to read.
        """
        context = dict(get_context_store_from_state_schema(state_schema))
        if state_schema.get(FIRST_STATE_IN_ITERATION):
            task = state_schema.get(TASK_KEY)
            if isinstance(task, dict):
                context.update(task)
        return context

    def _runtime_checker(self) -> RuntimeContractChecker | None:
        """The checker the executor built, shared by every node of this run."""
        return getattr(self.workflow_execution_service, "runtime_contract_checker", None)

    def _check_runtime_input(self, state_schema: Type[StateSchemaType], execution_state_id: str) -> None:
        try:
            workflow_state = getattr(self, "workflow_state", None)
            if workflow_state is None or read_input_contract_fields(workflow_state.input_schema) is None:
                return
            checker = self._runtime_checker()
            if checker is None:
                return
            context = self._readable_input_context(state_schema)
            iteration_key = finding_identity(state_schema)
        except Exception:
            logger.warning("Runtime contract input check could not be prepared and was skipped", exc_info=True)
            return
        checker.check_input(workflow_state, context, execution_state_id, iteration_key)

    def _check_runtime_output(
        self, state_schema: Type[StateSchemaType], processed_output: str, execution_state_id: str
    ) -> None:
        try:
            workflow_state = getattr(self, "workflow_state", None)
            if workflow_state is None or not self.checks_declared_output_contract:
                return
            if classify_output_contract(workflow_state.output_schema).form is not ContractForm.SCHEMA:
                return
            checker = self._runtime_checker()
            if checker is None:
                return
            parsed = self._parse_output_object(processed_output)
            iteration_key = finding_identity(state_schema)
        except Exception:
            logger.warning("Runtime contract output check could not be prepared and was skipped", exc_info=True)
            return
        checker.check_output(workflow_state, parsed, execution_state_id, iteration_key)

    def _direct_state_update(self, execution_state_id: str) -> None:
        """Fallback when finish_state fails: update the state row directly and emit the stream event."""
        try:
            state = WorkflowExecutionState.get_by_id(execution_state_id)
            if state and state.status == WorkflowExecutionStatusEnum.IN_PROGRESS:
                state.status = WorkflowExecutionStatusEnum.FAILED
                completed_at = datetime.now()
                state.completed_at = completed_at
                self.workflow_execution_service.ownership.save_state(state)
                if self.thought_queue:
                    state_event = WorkflowStateEvent(
                        id=state.id,
                        name=state.name,
                        task=state.task,
                        status=WorkflowExecutionStatusEnum.FAILED.value,
                        event_type=WorkflowStateEventType.STATE_FINISH,
                        started_at=state.started_at.isoformat() if state.started_at else None,
                        completed_at=completed_at.isoformat(),
                    )
                    self.thought_queue.send(StreamedGenerationResult(workflow_state=state_event).model_dump_json())
        except OwnershipLostError:
            raise
        except Exception as direct_exc:
            logger.error(
                f"Direct state update also failed for {execution_state_id}: {direct_exc}. "
                + "State will be recovered at startup."
            )

    def _handle_execution_exception(self, e: Exception, execution_state_id: str):
        """Handle generic execution failure, including LiteLLM BadRequestError."""
        from litellm.exceptions import BadRequestError as LiteLLMBadRequestError

        # A refused write means another owner runs this execution: stop before any failure bookkeeping.
        if refusal := find_refusal(e):
            self.workflow_execution_service.ownership.mark_stopped()
            raise refusal
        # A parallel branch already lost ownership: this independent error is not reported as a failure.
        self.workflow_execution_service.ownership.ensure_active()

        self.handle_execution_failure(e)
        try:
            self.workflow_execution_service.finish_state(
                execution_state_id,
                output=str(e),
                status=WorkflowExecutionStatusEnum.FAILED,
            )
        except OwnershipLostError:
            raise
        except Exception as finish_exc:
            logger.error(
                f"finish_state failed for state {execution_state_id}: {finish_exc}. "
                + "Attempting direct state update."
            )
            self._direct_state_update(execution_state_id)
        for callback in self.callbacks:
            callback.on_node_fail(exception=e, execution_state_id=execution_state_id)

        actual_exc = e.original_exc if isinstance(e, TaskException) and e.original_exc is not None else e
        if isinstance(actual_exc, LiteLLMBadRequestError):
            self.workflow_execution_service.fail(
                error_class=type(actual_exc).__name__,
                error_message=str(actual_exc),
            )
            return {NEXT_KEY: [END_NODE]}

        raise

    def _handle_mcp_auth_required(
        self,
        exc: MCPAuthenticationRequiredException | UserTokenRequiredException,
        execution_state_id: str,
        current_node_name: str,
    ) -> None:
        enriched_payload = {**exc.payload, "node_name": current_node_name}
        # The key is always set here: a stop that can be resumed says so, the others say they cannot.
        enriched_payload["resumable"] = getattr(self.workflow_execution_service, "stop_is_resumable", True) is not False
        enriched_payload_json = json.dumps(enriched_payload)
        self.workflow_execution_service.finish_state(
            execution_state_id,
            output=enriched_payload_json,
            status=WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED,
        )
        self.workflow_execution_service.mark_authentication_required(output=enriched_payload_json)
        for callback in self.callbacks:
            callback.on_node_fail(exception=exc, execution_state_id=execution_state_id)

    @classmethod
    def _prepare_iter_task_messages(cls, state_schema: Type[StateSchemaType]) -> list[str]:
        """Extract iteration task messages from state schema.

        Args:
            state_schema: The current state schema

        Returns:
            list[str]: List containing the task representation if task exists
        """
        fist_state_in_iteration = state_schema.get(FIRST_STATE_IN_ITERATION, False)
        if fist_state_in_iteration and (task := state_schema.get(TASK_KEY)):
            return [repr(task)]
        return []

    def _get_prev_state_names(self, state_schema: Type[StateSchemaType], raw_output) -> list[str]:
        # Case 1: raw_output is None meams summarization node was triggered w/o actual summarization
        # but don't want to writew the summarization node, so we grab the prevous node name
        if self.node_name == SUMMARIZE_MEMORY_NODE and raw_output is None:
            return [state_schema[NEXT_KEY][-1]]

        # Case 2: in state_ids fanout case, the PREV_STATE_NAMES_TO_MERGE are passed
        # so we don't lose the parrallel names
        if merge_state_names := state_schema.get(PREV_STATE_NAMES_TO_MERGE):
            names_to_merge = set(merge_state_names) | {self.node_name}
            return list(names_to_merge)

        return [self.node_name]  # Case 3: default, return just this node name

    def _prepare_context_store_update(self, iter_task_messages: list[str], processed_output: str) -> list[str]:
        """Prepare context store updates based on configuration flags.

        Args:
            iter_task_messages: List of iteration task messages
            processed_output: The processed output string

        Returns:
            list[str]: Context store strings to add
        """
        if not self.workflow_state:
            return []

        state_next = self.workflow_state.next
        if not state_next.store_in_context:
            return []

        # Convert all messages to strings for context store
        context_messages = iter_task_messages + [processed_output]
        prepared_context_store = [str(msg_content) for msg_content in context_messages]
        return prepared_context_store

    def _prepare_message_history_update(
        self, state_schema: Type[StateSchemaType], iter_task_messages: list[str], processed_output: str, success: bool
    ) -> list:
        """Prepare message history updates based on configuration flags.

        Args:
            state_schema: The current state schema
            iter_task_messages: List of iteration task messages
            processed_output: The processed output string
            success: Whether execution was successful

        Returns:
            list: Message history entries to add
        """
        if not self.workflow_state:
            return []

        state_next = self.workflow_state.next
        should_include_in_llm = state_next.include_in_llm_history
        should_exclude_prior = state_next.clear_prior_messages

        if not should_include_in_llm and not should_exclude_prior:
            return []

        if should_include_in_llm:
            llm_messages = iter_task_messages + [processed_output]
            new_messages = prepare_messages(
                llm_messages,
                success,
                self.workflow_state.result_as_human_message,
            )

            if should_exclude_prior:
                num_new = len(llm_messages)
                newly_added = new_messages[-num_new:] if num_new > 0 else []
                return exclude_prior_messages(state_schema, newly_added)
            return new_messages

        # Only exclude_prior is set
        return exclude_prior_messages(state_schema, [])

    def _build_base_final_state(
        self, processed_output: str, prepared_messages: list, prepared_context_store: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Build the base final state dictionary.

        Args:
            processed_output: The processed output string
            prepared_messages: Prepared message history
            prepared_context_store: Prepared context store dictionary

        Returns:
            dict: Base final state with messages and next key
        """
        enable_summarization = self.workflow_config.enable_summarization_node if self.workflow_config else False

        # Determine next node
        if self.workflow_state:
            next_node = evaluate_next_candidate(processed_output, self.workflow_state, enable_summarization)
        else:
            next_node = END_NODE

        return {
            MESSAGES_VARIABLE: prepared_messages,
            CONTEXT_STORE_VARIABLE: prepared_context_store,
            NEXT_KEY: [next_node],
        }

    def _add_iteration_state(
        self, final_state: dict[str, Any], state_schema: Type[StateSchemaType], processed_output: str
    ) -> None:
        """Add iteration-specific state if iter_key is configured.

        Args:
            final_state: The final state dictionary to update
            state_schema: The current state schema
            processed_output: The processed output string
        """
        if not self.workflow_state:
            return

        state_next = self.workflow_state.next
        if not state_next.iter_key:
            return

        final_state[ITER_SOURCE] = processed_output
        final_state[ITERATION_NODE_NUMBER_KEY] = state_schema.get(ITERATION_NODE_NUMBER_KEY, 0)
        final_state[TOTAL_ITERATIONS_KEY] = state_schema.get(TOTAL_ITERATIONS_KEY, 0)
        final_state[OUTER_ITERATION_NODE_NUMBER_KEY] = state_schema.get(OUTER_ITERATION_NODE_NUMBER_KEY)
        final_state[OUTER_TOTAL_ITERATIONS_KEY] = state_schema.get(OUTER_TOTAL_ITERATIONS_KEY)

        # Handle current_task_key if present (agent_node specific logic)
        current_task_key = self.kwargs.get('current_task_key')
        if current_task_key:
            final_state[state_next.iter_key] = (
                processed_output if state_next.override_task else state_schema.get(current_task_key, "")
            )

    def _add_output_key(self, final_state: dict[str, Any], raw_output: Any, processed_output: str) -> None:
        """Add output key to final state if configured.

        Args:
            final_state: The final state dictionary to update
            raw_output: The raw output from execution
            processed_output: The processed output string
        """
        if not self.workflow_state:
            return

        output_key = self.workflow_state.next.output_key
        if not output_key:
            return

        actual_value = raw_output.result if hasattr(raw_output, 'result') else processed_output

        # When accumulating, write only to context_store (not top-level state key)
        # so consumers read the accumulated list from context_store
        if not self.workflow_state.next.append_to_context:
            final_state[output_key] = actual_value
        final_state[CONTEXT_STORE_VARIABLE][output_key] = output_key_context_value(
            self.workflow_state.next, actual_value
        )

    @classmethod
    def _parse_output_object(cls, processed_output: str) -> Any:
        """Parse the output as the context write does: a list holding at least one dict is merged into one dict.

        Any other value (a string, a scalar, a list with no dict) is returned as parsed.
        """
        parsed = parse_from_string_representation(processed_output)
        if isinstance(parsed, list) and any(isinstance(item, dict) for item in parsed):
            return cls._merge_list_to_dict(parsed)
        return parsed

    @classmethod
    def _merge_list_to_dict(cls, parsed_output: list) -> dict:
        """Merge all dict items from a list into a single dictionary.

        Args:
            parsed_output: List potentially containing dict items

        Returns:
            dict: Merged dictionary from all dict items in the list
        """
        merged_dict = {}
        for item in parsed_output:
            if isinstance(item, dict):
                merged_dict.update(item)
        return merged_dict

    def _collect_new_values(self, state_schema: Type[StateSchemaType], processed_output: str) -> dict:
        """Collect new values from state schema task and processed output.

        Args:
            state_schema: The current state schema
            processed_output: The processed output string

        Returns:
            dict: Combined dictionary of new values from task and output
        """
        new_values = {}

        # Add task values if available and not in iteration
        # Skip task values when IN_ITERATION is true to avoid polluting context store
        first_state_in_iteration = state_schema.get(FIRST_STATE_IN_ITERATION, False)
        if first_state_in_iteration:
            task = state_schema.get(TASK_KEY)
            if isinstance(task, dict):
                new_values.update(task)

        # Parse and add output values
        parsed_output = self._parse_output_object(processed_output)

        if isinstance(parsed_output, dict):
            new_values.update(parsed_output)

        return new_values

    def _prepare_resolved_context_store(
        self, state_schema: Type[StateSchemaType], processed_output: str
    ) -> dict[str, Any] | None:
        """Prepare and resolve context store with new values and deletions.

        Args:
            state_schema: The current state schema
            processed_output: The processed output string

        Returns:
            dict[str, str] | None: Resolved context store, or None if fully cleared without an output key.
            A full clear with an output key returns only the keep-new-only flag so the output key can be added.
        """
        if not self.workflow_state:
            return {}

        return build_context_update(
            self.workflow_state.next, lambda: self._collect_new_values(state_schema, processed_output)
        )

    def finalize_and_update_state(
        self, raw_output: Any, processed_output: str, success: bool, state_schema: Type[StateSchemaType]
    ) -> dict[str, Any]:
        """Finalize execution and update workflow state with results.

        This method updates the workflow state schema based on the configured flags:
        - store_in_context: Controls whether to add to context store
        - include_in_llm_history: Controls whether to add to message history
        - clear_prior_messages: Removes all prior messages from LLM history
        - clear_context_store: Clears the context store

        NEW: Context store now contains pre-resolved dynamic values as dict[str, str]

        Args:
            raw_output: The raw output from execution
            processed_output: The processed output string
            success: Whether execution was successful
            state_schema: The current state schema to update

        Returns:
            dict: Updated state schema with messages, context store, and next step info
        """
        # Prepare iteration task messages
        prepared_context_store = self._prepare_resolved_context_store(state_schema, processed_output)

        # Prepare message history updates
        iter_task_messages = self._prepare_iter_task_messages(state_schema)
        prepared_messages = self._prepare_message_history_update(
            state_schema, iter_task_messages, processed_output, success
        )

        # Build final state
        final_state = self._build_base_final_state(processed_output, prepared_messages, prepared_context_store)
        self._add_iteration_state(final_state, state_schema, processed_output)
        self._add_output_key(final_state, raw_output, processed_output)

        return final_state

    def _is_execution_aborted(self) -> bool:
        """Check if the current workflow execution has been aborted.

        This method queries the workflow execution service to determine if the
        current execution has been marked as aborted by an external trigger.

        Returns:
            bool: True if execution is aborted, False otherwise
        """
        if not self.execution_id:
            return False

        workflow_execution = WorkflowService.find_workflow_execution_by_id(self.execution_id)
        if not workflow_execution:
            logger.warning(
                f"Workflow execution not found for execution_id: {self.execution_id}. "
                "Assuming execution is not aborted."
            )
            return False
        return workflow_execution.overall_status == WorkflowExecutionStatusEnum.ABORTED

    def before_execution(
        self, state_schema: Type[StateSchemaType], execution_context: dict, *args, **kwargs
    ) -> Command or None:
        """Hook method called before node execution.

        This method provides an opportunity for child classes to perform pre-execution
        logic, validation, or routing decisions. If a Command is returned, it will
        redirect the workflow to a different node.

        It also covers the guardrail application for each node validating the input based
        on assigned guardrails for the workflow itself and for specific assistants.

        Args:
            state_schema: The current state schema
            *args: Additional positional arguments
            **kwargs: Additional keyword arguments

        Returns:
            Command or None: Command to redirect workflow, or None to continue normal execution
        """
        if self.workflow_config and self.workflow_config.id:
            agent = execution_context.get("assistant")
            assistant = getattr(agent, 'assistant', None) if agent else None

            self._apply_node_input_guardrails(state_schema, assistant=assistant)

        pass

    def after_execution(self, state_schema: Type[StateSchemaType], result: Any, *args, **kwargs):
        """Hook method called after node execution.

        This method provides an opportunity for child classes to perform post-execution
        cleanup, logging, or state management.

        Args:
            state_schema: The current state schema
            result: The result returned from the execute method
            *args: Additional positional arguments
            **kwargs: Additional keyword arguments
        """
        pass

    def handle_execution_failure(self, e: Exception):
        """Handle execution failures and log error information.

        This method is called when an exception occurs during node execution.
        It logs the error with stack trace information for debugging purposes.

        Args:
            e: The exception that occurred during execution
        """
        logger.error(f"Exception occurred in node: {e}, {traceback.format_exc()}")

    def get_node_name(self, state_schema: type[StateSchemaType]):
        """Get the display name for this node.

        Returns the configured node name if available, otherwise falls back
        to the class name. This name is used for logging and monitoring.

        Args:
            state_schema: The current state schema (unused in base implementation)

        Returns:
            str: The display name for this node
        """
        return self.node_name if self.node_name else self.__class__.__name__

    def generate_execution_context(self, state_schema: type[StateSchemaType]):
        """Generate the execution context dictionary for this node.

        Creates a dictionary containing context variables that will be passed
        to the execute method. Child classes can override this to provide
        additional context-specific data.

        Returns:
            dict: Dictionary containing execution context variables
        """
        return {
            **self.kwargs,
        }

    def post_process_output(self, state_schema: type[StateSchemaType], task, output) -> str:
        """Post-process the raw output from the execute method.

        This method converts the raw output from execute() into a string format
        suitable for storage and further processing. Child classes can override
        this to implement custom output formatting.

        Args:
            state_schema: The current state schema
            task: The task description from get_task()
            output: The raw output from the execute method

        Returns:
            str: Processed output as a JSON string
        """
        return json.dumps(output)

    def _apply_node_input_guardrails(
        self, state_schema: type[StateSchemaType], assistant: Optional[AssistantBase] = None
    ):
        """
        Apply workflow guardrails to the input for this node.

        Extracts the most recent human message from state and validates it
        against workflow guardrails if configured.

        Args:
            state_schema: The current state schema containing messages

        Raises:
            ValueError: If input is blocked by guardrails
        """
        from codemie.workflows.utils import get_messages_from_state_schema

        workflow_state_id = self.workflow_state.id if self.workflow_state else None

        # Get messages from state and get the most recent message (the input to this node)
        messages = get_messages_from_state_schema(state_schema)

        recent_message = messages[-1] if messages else None
        if not recent_message or not self.workflow_config:
            return

        # Check if this message has already been guardrailed - each node only validates
        # the last message - this is for workflow retries only
        metadata = getattr(recent_message, 'additional_kwargs', {}).get("metadata", {})
        if metadata.get(GUARDRAIL_CHECKED_FLAG):
            logger.debug(f"Node {workflow_state_id}: Input already guardrailed, skipping")
            return

        logger.debug(
            f"Applying workflow guardrails to node input. "
            f"WorkflowId={self.workflow_config.id}, "
            f"NodeId={workflow_state_id}"
        )

        entity_configs = [
            EntityConfig(
                entity_type=GuardrailEntity.WORKFLOW,
                entity_id=str(self.workflow_config.id),
                project_name=self.workflow_config.project,
            )
        ]

        if assistant:
            entity_configs.append(
                EntityConfig(
                    entity_type=GuardrailEntity.ASSISTANT,
                    entity_id=str(assistant.id),
                    project_name=assistant.project,
                )
            )

        # We do not validate system prompts as the guardrails will just treat 99% of them as PROMPT_ATTACK
        text_contents = extract_message_texts(recent_message)
        if not text_contents:
            return

        guardrailed_texts, blocked_reasons = GuardrailService.apply_guardrails_for_entities(
            entity_configs=entity_configs,
            input=text_contents,
            source=GuardrailSource.INPUT,
        )

        # should never happen, but covering all bases
        if not isinstance(guardrailed_texts, list):
            logger.error(f"Apply guardrail returned unexpected response, guardrailed_texts={guardrailed_texts}")
            return

        if blocked_reasons:
            logger.warning(
                f"Node input blocked by guardrails. "
                f"WorkflowId={self.workflow_config.id}, "
                f"NodeId={workflow_state_id}, "
                f"Reasons={json.dumps(blocked_reasons, indent=2, default=str)}"
            )

            # Mark workflow as failed
            self.workflow_execution_service.fail(
                error_class="GuardrailBlockedException",
                error_message=(
                    f"Node input blocked by guardrails. Reasons: {json.dumps(blocked_reasons, indent=2, default=str)}"
                ),
            )

            raise ValueError(
                f"Node input blocked by guardrails. Reasons: {json.dumps(blocked_reasons, indent=2, default=str)}"
            )

        # Update message content with guardrailed text
        if any(g != o for g, o in zip(guardrailed_texts, text_contents, strict=True)):
            logger.info(
                f"Node input modified by guardrails. WorkflowId={self.workflow_config.id}, NodeId={workflow_state_id}"
            )
            # mutate the message in place
            update_message_texts(recent_message, guardrailed_texts)

        # ALWAYS mark message as guardrailed (even if content wasn't modified)
        if "metadata" not in recent_message.additional_kwargs:
            recent_message.additional_kwargs["metadata"] = {}

        recent_message.additional_kwargs["metadata"][GUARDRAIL_CHECKED_FLAG] = True
