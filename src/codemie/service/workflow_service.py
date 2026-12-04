# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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
import math
import os
import uuid
from datetime import datetime
from typing import List

import yaml
from elasticsearch import NotFoundError
from sqlalchemy import Integer
from sqlmodel import Session, func, select
from sqlmodel.sql.expression import and_, or_

from codemie.configs import config, logger
from codemie.core.ability import Ability, Action
from codemie.core.constants import ChatRole, MermaidMimeType
from codemie.core.event_loop import run_coroutine_blocking
from codemie.core.exceptions import ExtendedHTTPException, MaterializationFailedException
from codemie.core.models import TokensUsage, UserEntity
from codemie.core.workflow_models import (
    WorkflowConfig,
    WorkflowConfigTemplate,
    WorkflowExecution,
    WorkflowExecutionResponse,
    WorkflowExecutionState,
    WorkflowExecutionStatusEnum,
    YamlConfigHistory,
)
from codemie.core.workflow_models.workflow_execution import FindingResponse
from codemie.core.workflow_models.workflow_execution_findings import WorkflowExecutionStateFinding
from codemie.core.workflow_models.workflow_config import WorkflowConfigBase
from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository
from codemie.repository.repository_factory import FileRepositoryFactory
from codemie.repository.workflow_config_repository import WorkflowConfigRepository
from codemie.rest_api.models.conversation import GeneratedMessage
from codemie.rest_api.security.user import User
from codemie.rest_api.utils.default_applications import ensure_application_exists
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.monitoring.workflow_monitoring_service import WorkflowMonitoringService
from codemie.service.spend.coverage import SpendDimension, SpendResult, TimeRange
from codemie.service.spend.hydration import hydrate_request_cost
from codemie.service.spend.ledger import ComposedScope, DimensionScope, UserTerm
from codemie.service.spend.rendering import RenderedSpend, render_composed_spend, render_spend, spend_fields
from codemie.service.spend.spend_service import spend_service
from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools
from codemie.workflows.runtime_contracts import runtime_checks_enabled

MAX_ITEMS_PER_PAGE = 10_000
_EXECUTION_ID_KEYWORD = "execution_id.keyword"

_workflow_config_repository = WorkflowConfigRepository()


async def _composed_per_workflow(
    workflow_ids: List[str],
    user_term: UserTerm | None,
    project: str | None,
    project_owners: tuple[str, ...],
    period: TimeRange,
) -> dict[str, SpendResult]:
    """One composed read per workflow, all within a single trip onto the app loop."""
    return {
        workflow_id: await spend_service.aggregate_composed(
            period,
            ComposedScope(
                user=user_term,
                project=project,
                dimension=DimensionScope(SpendDimension.WORKFLOW, workflow_id),
                project_owners=project_owners,
            ),
        )
        for workflow_id in workflow_ids
    }


def _workflow_breakdown_spend(
    workflow_ids: List[str],
    *,
    user_term: UserTerm | None,
    project: str | None,
    period: TimeRange | None,
    project_owners: tuple[str, ...] = (),
) -> List[RenderedSpend]:
    """Each workflow's own figure, read with the report's **whole** scope carried on every id.

    **Deliberately not `aggregate_by_dimension(period, WORKFLOW, ids)`.** That read is a dashboard
    table's: it narrows by a dashboard's `ReportFilter` at most and never by this report's
    `ComposedScope`, so using it here would silently drop this report's own conjunction and report every
    other user's spend on the same workflow as if it were this user's. One `aggregate_composed` per id
    keeps the conjunction the report was asked for. The id set is the workflows *this* filter matched, so
    the round-trip count is the breakdown's own row count and nothing wider.

    A `None` period means the port is not asked at all, and a timeout means it did not answer: both
    yield an absent figure per row rather than a zero, because a zero is a claim that nothing was
    spent. `run_coroutine_blocking` returns `None` on timeout instead of raising for exactly this -
    a slow ledger degrades a figure rather than failing the request.

    (A near-copy of `conversation_service._spend_per_dimension_value`. Kept a copy rather than
    shared, because the alternative is one of these two services importing the other for a bridge
    neither owns; the rule they must not diverge on - the whole scope on every id - is written out in
    both.)
    """
    if period is None or not workflow_ids:
        return [render_spend(None) for _ in workflow_ids]

    results = run_coroutine_blocking(
        _composed_per_workflow(workflow_ids, user_term, project, project_owners, period),
        on_timeout="workflow spending breakdown spend read",
    )
    if results is None:
        return [render_spend(None) for _ in workflow_ids]
    # One composed scope's figure per row: partial, never sized (`render_composed_spend`).
    return [render_composed_spend(results.get(workflow_id)) for workflow_id in workflow_ids]


def _average_cost(figure: float | None, item_count: int) -> float | None:
    """The per-execution cost, or **nothing at all** where no such cost exists.

    Two absences used to arrive as `0.0`, and on a report a zero is a claim: *this workflow costs
    nothing per run*. Neither absence supports it - no executions means there is no ratio to state,
    and an unknown numerator makes the quotient unknown too. A figure that exists but is *qualified*
    does yield a ratio, which inherits the qualification from the row's annotation exactly as the
    figure does: it is the same money, divided.
    """
    if figure is None or item_count <= 0:
        return None
    return round(figure / item_count, 5)


class WorkflowService:
    _cached_prebuilt_workflows = []
    _editable_non_boolean_fields = {
        "project",
        "name",
        "description",
        "icon_url",
        "mode",
        "yaml_config",
        "supervisor_prompt",
        "meta_config",
        "start_hint",
        "categories",
    }

    @staticmethod
    def _yaml_content_changed(old_yaml: str | None, new_yaml: str | None) -> bool:
        if old_yaml == new_yaml:
            return False
        try:
            return yaml.safe_load(old_yaml or "") != yaml.safe_load(new_yaml or "")
        except yaml.YAMLError:
            return old_yaml != new_yaml

    def get_workflow(self, workflow_id: str, user: User | None = None) -> WorkflowConfig:
        try:
            workflow = WorkflowConfig.get_by_id(workflow_id)
            if user:
                workflow.user_abilities = Ability(user).list(workflow)
            # Ensure assistants (and other actors) are populated from yaml_config so that
            # skill_ids and other fields added after the last DB save are always reflected.
            workflow.parse_execution_config()
            return workflow
        except Exception as e:
            logger.error(f"Failed to get workflow: {e}")
            raise e

    def delete_workflow(self, workflow_config: WorkflowConfig, user: User):
        from codemie.service.settings.scheduler_settings_service import SchedulerSettingsService
        from codemie_tools.base.models import CredentialTypes

        try:
            self.delete_all_executions_by_workflow_id(workflow_config.id)

            for credential_type in (CredentialTypes.SCHEDULER, CredentialTypes.WEBHOOK):
                try:
                    deleted = SchedulerSettingsService.delete_integrations_by_resource(
                        resource_id=str(workflow_config.id),
                        project_name=workflow_config.project,
                        credential_type=credential_type,
                    )
                    if deleted:
                        logger.info(
                            f"Deleted {deleted} {credential_type.value} integration(s) "
                            f"for workflow {workflow_config.id}"
                        )
                except Exception as e:
                    logger.warning(
                        f"Failed to delete {credential_type.value} integrations for workflow {workflow_config.id}: {e}"
                    )

            WorkflowConfig.delete(workflow_config.id)

            WorkflowMonitoringService.send_delete_workflow_metric(
                workflow_id=workflow_config.id,
                user_id=user.id,
                user_name=user.name,
                workflow_name=workflow_config.name,
                project=workflow_config.project,
                success=True,
            )
        except Exception as e:
            logger.error(f"Failed to delete workflow: {e}")
            raise e

    @staticmethod
    def _collect_governed_tool_names(workflow_config: WorkflowConfig) -> list[str]:
        """Tool names a save-time governance check must cover for this workflow.

        A step's own tool (e.g. `execute_workspace_script`), the tools of its assistant
        steps, and the tools an `execute_workspace_script` step's `tool_access` grants its
        workspace script are all reachable at run time (`ToolsService.find_tool_with_access`
        -> `ToolkitService.get_tools`, the same filter assistant/skill tools go through -
        see `VirtualAssistantService.create_from_tool_config`'s identical reading of
        `tool_access`), so all three must be checked at save time too, or one save path
        accepts a selection another rejects.
        """
        return (
            [t.tool for t in (workflow_config.tools or [])]
            + [t.name for a in (workflow_config.assistants or []) for t in (a.tools or [])]
            + [t.name for step in (workflow_config.tools or []) for t in (step.tool_access or [])]
        )

    def create_workflow(self, workflow_config: WorkflowConfig, user: User):
        try:
            # Ensure Application exists for the project
            if workflow_config.project:
                ensure_application_exists(workflow_config.project)

            workflow_config.created_by = user.as_user_model()
            tool_names = self._collect_governed_tool_names(workflow_config)
            enforce_toolkit_policy_for_tools(tool_names, user)
            workflow_config.save(refresh=True)
            WorkflowMonitoringService.send_create_workflow_metric(
                workflow_id=workflow_config.id,
                user_id=user.id,
                user_name=user.name,
                workflow_name=workflow_config.name,
                project=workflow_config.project,
                success=True,
                mode=workflow_config.mode,
            )
            return workflow_config
        except Exception as e:
            logger.error(f"Failed to create workflow: {e}")
            WorkflowMonitoringService.send_create_workflow_metric(
                user_id=user.id,
                user_name=user.name,
                workflow_name=workflow_config.name,
                project=workflow_config.project,
                success=False,
                additional_attributes={
                    "error_class": e.__class__.__name__,
                },
                mode=workflow_config.mode,
            )
            raise e

    def update_workflow(self, stored_config: WorkflowConfig, updated_workflow_config: WorkflowConfig, user: User):
        try:
            self._update_workflow_values(stored_config, updated_workflow_config, user)
            return stored_config
        except Exception as e:
            logger.error(f"Failed to update workflow: {e}")
            self._send_workflow_update_failed_metric(e, stored_config.id, updated_workflow_config, user)
            raise e

    @staticmethod
    def _get_or_create_conversation(
        conversation_id: str | None,
        workflow_config: WorkflowConfig,
        user: UserEntity,
    ) -> tuple:
        from codemie.rest_api.models.conversation import Conversation
        from codemie.service.conversation_service import _guard_finished

        if not conversation_id:
            conversation_id = str(uuid.uuid4())

        conversation_pre_existing = True
        try:
            conversation = Conversation.get_by_id(conversation_id)
            _guard_finished(conversation)
            logger.debug(f"Using existing conversation {conversation_id} for workflow execution")
        except ExtendedHTTPException:
            raise
        except Exception:
            conversation_pre_existing = False
            conversation = Conversation(
                id=conversation_id,
                conversation_id=conversation_id,
                conversation_name='',
                user_id=user.user_id,
                user_name=user.username,
                history=[],
                assistant_ids=[workflow_config.id],
                initial_assistant_id=workflow_config.id,
                project=workflow_config.project,
                is_workflow_conversation=True,
            )
            conversation.save(refresh=True)
            logger.debug(f"Created new conversation {conversation_id} for workflow chat")

        history_index = WorkflowService._next_history_index(conversation.history or [])
        return conversation_id, conversation, history_index, conversation_pre_existing

    @staticmethod
    def create_workflow_execution(
        workflow_config: WorkflowConfig,
        user: UserEntity,
        user_input: str | None = '',
        file_names: list[str] | None = None,
        conversation_id: str | None = None,
        parent_execution_id: str | None = None,
        attributes: dict[str, str] | None = None,
    ) -> WorkflowExecution:
        execution_id: str | None = None
        run_files_registered = False
        try:
            file_names = file_names or []
            # Only create conversation history for streamable executions (when conversation_id is provided)
            is_chat_execution = conversation_id is not None

            # Materialize execution history for chat mode
            augmented_input = WorkflowService._augment_user_input_with_history(
                user_input, conversation_id, workflow_config.id
            )

            # Mint the execution id first so run files are registered before any conversation write
            execution_id = str(uuid.uuid4())

            if file_names:
                # A failure from here on removes the workspace keyed by this execution id (see except below).
                # A client retry mints a new execution id, so the first workspace stays orphaned in that case.
                run_files_registered = True
                AgentWorkspaceService().register_run_files(execution_id, file_names, user)

            if is_chat_execution:
                conversation_id, conversation, history_index, _ = WorkflowService._get_or_create_conversation(
                    conversation_id, workflow_config, user
                )

            # Create history for WorkflowExecution (for standalone executions and backward compatibility)
            execution_history = [
                GeneratedMessage(
                    date=datetime.now(),
                    role=ChatRole.USER.value,
                    message=user_input,
                    message_raw=user_input,
                    history_index=0,
                    file_names=file_names,
                ),
                GeneratedMessage(
                    date=datetime.now(),
                    role=ChatRole.ASSISTANT.value,
                    history_index=0,
                    assistant_id=workflow_config.id,
                    thoughts=[],
                    message='',  # Will be updated by _update_assistant_response_in_history
                ),
            ]

            execution_config = WorkflowExecution(
                workflow_id=workflow_config.id,
                execution_id=execution_id,
                overall_status=WorkflowExecutionStatusEnum.IN_PROGRESS,
                created_by=user,
                history=execution_history,  # Store history for standalone executions
                project=workflow_config.project,
                prompt=augmented_input,  # Use augmented input with history for workflow execution
                file_names=file_names,
                conversation_id=conversation_id if is_chat_execution else None,
                parent_execution_id=parent_execution_id,
                attributes=attributes,
                config_hash=(
                    hashlib.sha256((workflow_config.yaml_config or '').encode('utf-8')).hexdigest()
                    if runtime_checks_enabled()
                    else None
                ),
            )

            # Only add conversation history for chat executions (streamable workflows)
            if is_chat_execution:
                user_message, assistant_message_ref = WorkflowService._chat_history_messages(
                    workflow_config, user_input, file_names, execution_id, history_index
                )
                conversation.history = [*(conversation.history or []), user_message, assistant_message_ref]
                conversation.update()
                AgentWorkspaceService().sync_uploaded_files(
                    conversation_id=conversation_id,
                    file_urls=file_names,
                    user=user,
                )

                logger.info(
                    "Created workflow execution with conversation reference",
                    extra={
                        "workflow_id": workflow_config.id,
                        "execution_id": execution_id,
                        "history_index": history_index,
                    },
                )

            execution_config.save(refresh=True)

            WorkflowService._link_parent_execution(parent_execution_id, execution_id)

            if not is_chat_execution:
                logger.info(
                    "Created non-chat workflow execution (no conversation history)",
                    extra={
                        "workflow_id": workflow_config.id,
                        "execution_id": execution_id,
                    },
                )

            return execution_config
        except Exception as e:
            logger.error(f"Failed to create workflow execution: {e}", exc_info=True)
            if run_files_registered and execution_id:
                WorkflowService._cleanup_run_files_workspace(execution_id, user.user_id)
            raise e

    @staticmethod
    def _chat_history_messages(
        workflow_config: WorkflowConfig,
        user_input: str | None,
        file_names: list[str],
        execution_id: str,
        history_index: int,
    ) -> tuple[GeneratedMessage, GeneratedMessage]:
        """The user message and the execution reference a chat execution adds to its conversation history."""
        user_message = GeneratedMessage(
            date=datetime.now(),
            role=ChatRole.USER.value,
            message=user_input,
            message_raw=user_input,
            history_index=history_index,
            file_names=file_names,
        )
        # The assistant message is a reference to the workflow execution
        assistant_message_ref = GeneratedMessage(
            date=datetime.now(),
            role=ChatRole.ASSISTANT.value,
            history_index=history_index,
            assistant_id=workflow_config.id,
            workflow_execution_ref=True,  # Mark as reference
            execution_id=execution_id,  # Reference to the execution
            thoughts=[],  # Will be materialized on retrieval
            message=None,  # Will be materialized on retrieval
        )
        return user_message, assistant_message_ref

    @staticmethod
    def _link_parent_execution(parent_execution_id: str | None, execution_id: str) -> None:
        """Point the parent execution, when there is one, at its active sub-execution."""
        if not parent_execution_id:
            return
        parent_exec = WorkflowService.find_workflow_execution_by_id(parent_execution_id)
        if parent_exec:
            parent_exec.active_sub_execution_id = execution_id
            parent_exec.save()

    @staticmethod
    def _cleanup_run_files_workspace(execution_id: str, user_id: str) -> None:
        """Best-effort removal of the run-files workspace of an execution that was never created."""
        try:
            AgentWorkspaceRepository().delete_by_execution_id(execution_id, user_id)
        except Exception as cleanup_error:  # noqa: BLE001
            logger.warning(f"Failed to clean up run files workspace for execution {execution_id}: {cleanup_error}")

    @classmethod
    def find_workflow_execution_by_id(cls, execution_id: str) -> WorkflowExecution:
        try:
            executions = WorkflowExecution.get_by_execution_id(execution_id)
            return executions[0] if len(executions) > 0 else None
        except Exception as e:
            logger.error(f"Failed to get workflow execution: {e}")
            raise e

    @classmethod
    async def hydrate_execution_cost(cls, execution: WorkflowExecution) -> TokensUsage | None:
        """The execution's usage with a pending cost settled from the ledger where it can be.

        AD-28 rule 7, at the execution's own grain: every LLM call of an execution left for the
        ledger under `request_id=execution_id` (`workflow_execution_service`), so that id is the
        key - a sub-execution is its own request and hydrates by its own id, never its parent's.
        Only a figure the ledger settled is written back to the row; a usage the ledger cannot
        answer for is returned flagged for this read and stored untouched.
        """
        usage = execution.tokens_usage
        if usage is None:
            return None
        hydrated = await hydrate_request_cost(
            request_id=execution.execution_id,
            money_spent=usage.money_spent,
            pending=usage.money_spent_pending,
            unavailable=usage.money_spent_unavailable,
        )
        presented = usage.model_copy(
            update={
                "money_spent": hydrated.money_spent,
                "money_spent_pending": hydrated.pending,
                "money_spent_unavailable": hydrated.unavailable,
            }
        )
        if hydrated.settled_now:
            execution.tokens_usage = presented
            # Not a change to the execution: its update_date is when it last ran, and the UI derives
            # "Finished" and the runtime from it - a read settling the cost must not move either.
            execution.update(touch_timestamp=False)
        return presented

    @classmethod
    def get_nesting_depth(cls, execution_id: str) -> int:
        """Count how many parent executions sit above ``execution_id``.

        Walks the ``parent_execution_id`` chain and returns the true depth. The
        functional nesting limit is enforced by the caller (which compares against a
        per-workflow ``max_nesting_level`` that may exceed the global default), so this
        must NOT cap on the config value. A ``visited`` set bounds the walk against
        corrupted/cyclic lineage instead.
        """
        depth = 0
        visited: set[str] = set()
        current_id = execution_id
        while current_id and current_id not in visited:
            visited.add(current_id)
            execution = cls.find_workflow_execution_by_id(current_id)
            if not execution or not execution.parent_execution_id:
                return depth
            current_id = execution.parent_execution_id
            depth += 1
        return depth

    @classmethod
    def find_execution_state_output(cls, state_id: str) -> str | None:
        try:
            state = WorkflowExecutionState.get_by_id(id_=state_id)
            return state.output if state else None
        except Exception as e:
            logger.error(f"Failed to fetch execution state output for state_id={state_id}: {e}")
            return None

    @classmethod
    def find_last_execution_state_output(cls, execution_id: str) -> str | None:
        try:
            states = WorkflowExecutionState.get_all_by_fields(
                fields={_EXECUTION_ID_KEYWORD: execution_id},
                order_by="update_date",
                order_desc=True,
            )
            for state in states:
                if state.status == WorkflowExecutionStatusEnum.SUCCEEDED:
                    return state.output
            return None
        except Exception as e:
            logger.error(f"Failed to fetch last execution state output for execution_id={execution_id}: {e}")
            return None

    @classmethod
    def get_recent_workflows_for_user(cls, user: User, limit: int = 3):
        """
        Get recent workflows used in chat by the user.
        Returns unique workflows (not conversations) ordered by most recent use.

        This follows the assistant conversation pattern - queries Conversations table
        and uses is_workflow_conversation flag to filter.

        Args:
            user: The authenticated user
            limit: Maximum number of workflows to return (default: 3)

        Returns:
            List of workflows with their metadata, ordered by most recent use
        """
        try:
            from codemie.rest_api.models.conversation import Conversation

            # Get all workflow conversations for user (similar to get_user_conversations)
            conversations = Conversation.get_all_by_fields(
                {
                    "user_id.keyword": user.id,
                    "is_workflow_conversation": True,
                }
            )

            # Track unique workflows by initial_assistant_id and find most recent usage
            workflow_last_used = {}  # workflow_id -> most_recent_date

            for conv in conversations:
                # Skip conversations without workflow reference
                if not conv.initial_assistant_id:
                    continue

                workflow_id = conv.initial_assistant_id
                conv_date = conv.update_date or conv.date

                # Keep only the most recent date for each workflow
                if workflow_id not in workflow_last_used or conv_date > workflow_last_used[workflow_id]:
                    workflow_last_used[workflow_id] = conv_date

            # Sort workflows by most recent use and take top N
            sorted_workflow_ids = sorted(
                workflow_last_used.keys(),
                key=lambda wid: workflow_last_used[wid],
                reverse=True,
            )[:limit]

            # Build workflow list with details
            workflows = []
            for workflow_id in sorted_workflow_ids:
                try:
                    workflow = WorkflowConfig.get_by_id(workflow_id)

                    # Check user has access to this workflow
                    if not Ability(user).can(Action.READ, workflow):
                        continue

                    workflows.append(
                        {
                            "id": workflow.id,
                            "name": workflow.name,
                            "description": workflow.description,
                            "icon_url": workflow.icon_url,
                            "project": workflow.project,
                            "last_used": workflow_last_used[workflow_id],
                            "user_abilities": Ability(user).list(workflow),
                        }
                    )
                except Exception as e:
                    logger.warning(f"Failed to get workflow details for {workflow_id}: {e}")
                    continue

            return workflows

        except Exception as e:
            logger.error(f"Failed to get recent workflows for user: {e}", exc_info=True)
            raise e

    @staticmethod
    def _load_findings(execution_id: str) -> tuple[int, list[WorkflowExecutionStateFinding]]:
        """``(findings_total, rows)`` from one snapshot."""
        return WorkflowExecutionStateFinding.load_with_total(execution_id)

    @staticmethod
    def _saved_finding_counts(execution_ids: list[str]) -> dict[str, tuple[int, int]]:
        """``(findings_total, saved rows)`` per execution from one snapshot."""
        return WorkflowExecutionStateFinding.totals_and_counts(execution_ids)

    @classmethod
    def build_execution_response(
        cls,
        execution: WorkflowExecution,
        tokens_usage: TokensUsage | None = None,
        with_findings: bool = False,
        saved_count: int | None = None,
        runtime_fields: bool = True,
        findings_total: int | None = None,
    ) -> WorkflowExecutionResponse:
        """Build the execution response. Runtime fields are filled only while runtime checks are enabled.

        `with_findings` loads the finding rows (GET); `saved_count` and `findings_total` let the list pass what it
        already fetched in one grouped query instead of querying per row; `runtime_fields=False` leaves the runtime
        fields out. The total and the rows always come from one snapshot, never from the execution row read earlier,
        which can trail a finding committed since. `config_hash` is never copied.
        """
        row = execution.model_dump()
        if tokens_usage is not None:
            row["tokens_usage"] = tokens_usage
        if not runtime_fields or not runtime_checks_enabled():
            row.pop("findings_total", None)
            return WorkflowExecutionResponse(**row)

        if findings_total is None:
            findings_total = execution.findings_total or 0
        try:
            if with_findings:
                findings_total, findings = cls._load_findings(execution.execution_id)
                saved_count = len(findings)
                row["findings"] = [FindingResponse(**finding.model_dump()) for finding in findings]
            elif saved_count is None:
                snapshot = cls._saved_finding_counts([execution.execution_id])
                findings_total, saved_count = snapshot.get(execution.execution_id, (findings_total, 0))
        except Exception:
            # The write side is fail-open, so the read side is too: a findings table that lags or a database error
            # must not turn the execution into a 500. The runtime fields are left out of the response.
            logger.error("Runtime findings of execution '%s' could not be read", execution.execution_id, exc_info=True)
            row.pop("findings_total", None)
            return WorkflowExecutionResponse(**row)
        row["findings_total"] = findings_total
        row["dropped_count"] = max(findings_total - saved_count, 0)
        return WorkflowExecutionResponse(**row)

    @classmethod
    def build_execution_responses(cls, executions: List[WorkflowExecution]) -> List[WorkflowExecutionResponse]:
        """List shape: counts only, with one grouped query for the whole page."""
        counts: dict[str, tuple[int, int]] | None = {}
        if runtime_checks_enabled():
            try:
                counts = cls._saved_finding_counts([e.execution_id for e in executions])
            except Exception:
                logger.error("Runtime finding counts of the execution list could not be read", exc_info=True)
                counts = None
        if counts is None:
            return [cls.build_execution_response(execution, runtime_fields=False) for execution in executions]
        responses = []
        for execution in executions:
            total, saved = counts.get(execution.execution_id, (execution.findings_total or 0, 0))
            responses.append(cls.build_execution_response(execution, saved_count=saved, findings_total=total))
        return responses

    @classmethod
    def get_workflow_execution_list(
        cls,
        user: User,
        workflow_id: str,
        project: str,
        page: int = 0,
        per_page: int = MAX_ITEMS_PER_PAGE,
        filter_by_project: bool = True,
    ):
        with Session(WorkflowExecution.get_engine()) as session:
            query = select(WorkflowExecution).where(WorkflowExecution.workflow_id == workflow_id)

            if not user.is_admin_or_maintainer:
                user_id_expr = WorkflowExecution.created_by['user_id'].astext == user.id

                exprs = []
                if user.is_application_admin(project) and filter_by_project:
                    exprs.append(WorkflowExecution.project == project)

                query = query.where(or_(user_id_expr, *exprs))

            # Get total count for pagination
            total = session.exec(select(func.count()).select_from(query.subquery())).one()

            # Apply sorting and pagination
            query = query.order_by(WorkflowExecution.date.desc())
            query = query.offset(page * per_page).limit(per_page)

            executions = session.exec(query).all()

        # Convert to response model
        items = cls.build_execution_responses([execution for execution in executions if Ability(user).list(execution)])

        pages = math.ceil(total / per_page)
        meta = {"page": page, "per_page": per_page, "total": total, "pages": pages}

        return {"data": items, "pagination": meta}

    def get_workflow_executions(self, workflow_id: str, user=None) -> List[WorkflowExecution]:
        try:
            return WorkflowExecution.get_by_workflow_id(workflow_id, user)
        except NotFoundError as e:
            logger.debug(f"Workflow executions index not found: {e}")
            return []
        except Exception as e:
            logger.error(f"Failed to get workflow executions: {e}")
            raise e

    def append_user_message_on_resume(self, execution: WorkflowExecution, user_input: str) -> None:
        """Append a user message to execution history (and conversation history) on workflow resume.

        Args:
            execution: The workflow execution being resumed
            user_input: The user-provided input message to append
        """
        from codemie.rest_api.models.conversation import Conversation
        from codemie.service.conversation_service import _guard_finished

        history_index = self._next_history_index(execution.history or [])
        user_message = GeneratedMessage(
            date=datetime.now(),
            role=ChatRole.USER,
            message=user_input,
            message_raw=user_input,
            history_index=history_index,
        )

        if execution.conversation_id:
            assistant_message_ref = GeneratedMessage(
                date=datetime.now(),
                role=ChatRole.ASSISTANT,
                history_index=history_index,
                assistant_id=execution.workflow_id,
                workflow_execution_ref=True,
                execution_id=execution.execution_id,
                thoughts=[],
                message=None,
            )
            conversation = Conversation.get_by_id(execution.conversation_id)
            _guard_finished(conversation)
            conversation.history = [*(conversation.history or []), user_message, assistant_message_ref]
            conversation.update()
            logger.info(
                f"Appended user+assistant messages to conversation history on resume. "
                f"ConversationId={execution.conversation_id}"
            )

        execution.history = [*(execution.history or []), user_message]
        execution.update(refresh=True)
        logger.info(f"Appended user message to execution history on resume. ExecutionId={execution.execution_id}")

    def delete_workflow_execution(self, execution_config_id: str):
        try:
            return WorkflowExecution.delete(execution_config_id)
        except Exception as e:
            logger.error(f"Failed to delete workflow execution: {e}")
            raise e

    def delete_all_executions_by_workflow_id(self, workflow_id: str, user=None):
        from codemie.rest_api.models.conversation import Conversation

        try:
            workflow_executions = self.get_workflow_executions(workflow_id, user)
            conversation_ids = [e.conversation_id for e in workflow_executions if e.conversation_id is not None]
            existing_conversation_ids = Conversation.get_existing_ids(conversation_ids)
            for execution in workflow_executions:
                if execution.conversation_id is None or execution.conversation_id not in existing_conversation_ids:
                    self.delete_workflow_execution(execution.id)
        except Exception as e:
            logger.error(f"Failed to delete all workflow executions for workflow_id {workflow_id}: {e}")
            raise e

    def get_prebuilt_workflows(self) -> List[WorkflowConfigTemplate]:
        if self._cached_prebuilt_workflows:
            return self._cached_prebuilt_workflows

        prebuilt_workflows = []
        templates_dir = config.WORKFLOW_TEMPLATES_DIR
        logger.info(f"Loading prebuilt templates from {templates_dir}")
        try:
            filenames = os.listdir(templates_dir)
        except Exception as e:
            logger.error(f"Failed to load prebuilt workflows: {e}")
            return self._cached_prebuilt_workflows

        for filename in filenames:
            if not filename.endswith("_template.yaml"):
                continue
            try:
                with open(os.path.join(templates_dir, filename), 'r', encoding='utf-8') as file:
                    workflow_config = WorkflowConfigTemplate.from_yaml(file.read())
                if workflow_config:
                    prebuilt_workflows.append(workflow_config)
                else:
                    logger.warning(
                        "Skipped template file '%s' — failed to parse (invalid YAML structure "
                        "or incompatible field types; check for placeholders in numeric fields).",
                        filename,
                    )
            except Exception as e:
                logger.error("Failed to load prebuilt workflow template '%s': %s", filename, e)
        self._cached_prebuilt_workflows = sorted(prebuilt_workflows, key=lambda wf: wf.name)
        return self._cached_prebuilt_workflows

    def get_prebuilt_workflow_by_slug(self, slug: str) -> WorkflowConfigTemplate | None:
        prebuilt_workflows = self.get_prebuilt_workflows()
        matches = [item for item in prebuilt_workflows if item.slug == slug]
        if len(matches) == 1:
            return matches[0]
        elif len(matches) == 0:
            return None
        else:
            raise ValueError(f"Multiple workflows found with slug '{slug}'")

    def materialize_template(self, slug: str, variables: dict[str, str]) -> dict[str, str | None] | None:
        from codemie.workflows.placeholders import materialize_template_source

        template = self.get_prebuilt_workflow_by_slug(slug)
        if template is None:
            return None

        source = materialize_template_source(template.template_source, variables)
        materialized = WorkflowConfigBase.from_yaml(source)
        if materialized is None or not materialized.yaml_config:
            raise MaterializationFailedException("The template cannot be converted into a workflow seed.")

        return {
            "description": materialized.description,
            "start_hint": materialized.start_hint,
            "yaml_config": materialized.yaml_config,
        }

    def save_workflow_schema(self, workflow_config: WorkflowConfig, workflow_schema: bytes):
        try:
            if not workflow_schema:
                return

            exists, stored_yaml = _workflow_config_repository.get_yaml_config(workflow_config.id)
            if not exists or stored_yaml != workflow_config.yaml_config:
                logger.info(f"Skipping stale workflow schema for workflow_id: {workflow_config.id}")
                return

            files_repo = FileRepositoryFactory().get_current_repository()
            result = files_repo.write_file(
                name=f"workflows/{workflow_config.id}.svg",
                content=workflow_schema,
                owner=config.CODEMIE_STORAGE_BUCKET_NAME,
                mime_type=MermaidMimeType.SVG,
            )
            logger.debug(f"Saving workflow schema for workflow_id: {result}")

            workflow_config.schema_url = result.to_encoded_url()
            _workflow_config_repository.set_schema_url(workflow_config.id, workflow_config.schema_url)
        except Exception as e:
            logger.error(f"Failed to save workflow schema: {str(e)}")

    @classmethod
    def belongs_to_project(cls, workflow_id: str, project_name: str) -> bool:
        """
        Verify if a workflow with the given ID belongs to the specified project.

        Args:
            workflow_id: The ID of the workflow to verify
            project_name: The name of the project to check against

        Returns:
            bool: True if the workflow belongs to the project, False otherwise
        """
        try:
            workflow = WorkflowConfig.find_by_id(workflow_id)

            return workflow and workflow.project == project_name
        except Exception:
            return False

    @classmethod
    def get_workflow_spending_analytics(
        cls,
        workflow_id: str | None = None,
        project: str | None = None,
        since_date: datetime | None = None,
        include_breakdown: bool = False,
        *,
        user_term: UserTerm | None = None,
        period: TimeRange | None = None,
        project_owners: tuple[str, ...] = (),
    ) -> dict:
        """
        Get workflow execution activity, and read each workflow's money from the spend port.

        **Returns no money total, deliberately.** The one money figure this report has is read once,
        over the whole filter conjunction, by the caller that owns the report - `GetSpendingTool`. A
        total here would be the workflow half of a sum, and a sum of two independently floored figures
        is not a figure at all (AD-29): if either half were short the total would be short by an
        unknown amount and would say nothing about it. Only `breakdown` carries money, one port figure
        per workflow.

        Args:
            workflow_id: Filter by specific workflow ID
            project: Filter by project name
            since_date: Filter by creation date (>=) - the activity half only
            include_breakdown: Include detailed breakdown by individual workflows
            user_term: The person every figure names, already resolved to the canonical id and alias set.
                Resolved once by the caller and passed through unchanged, so the activity and the money on
                one response name the same person; `None` means unconstrained.
            period: The window every money figure covers. `None` is the whole of *do not ask the port*
                - no window it can read - and every figure is then absent
                rather than zero.
            project_owners: The `users.id`s owning `project` when it is a personal project: the port can
                match its money only through them (`ComposedScope.project_owners`).

        Returns:
            Dict with keys: total_input_tokens, total_output_tokens,
                           total_workflow_executions, breakdown (list of dicts)
        """
        filters = cls._build_workflow_filters(
            user_term.user_id if user_term else None, workflow_id, project, since_date
        )

        with Session(WorkflowExecution.get_engine()) as session:
            # Get totals
            totals = cls._get_workflow_totals(session, filters)

            # Get breakdown if requested
            breakdown = []
            if include_breakdown:
                breakdown = cls._get_workflow_breakdown(
                    session, filters, user_term=user_term, project=project, period=period, project_owners=project_owners
                )

            return {
                'total_input_tokens': totals['total_input_tokens'],
                'total_output_tokens': totals['total_output_tokens'],
                'total_workflow_executions': totals['total_workflow_executions'],
                'breakdown': breakdown,
            }

    def _send_workflow_update_failed_metric(
        self, e: Exception, stored_config_id: str, updated_workflow_config: WorkflowConfig, user: User
    ):
        WorkflowMonitoringService.send_update_workflow_metric(
            user_id=user.id,
            user_name=user.name,
            workflow_id=stored_config_id,
            workflow_name=updated_workflow_config.name,
            project=updated_workflow_config.project,
            success=False,
            additional_attributes={
                "error_class": e.__class__.__name__,
            },
            mode=updated_workflow_config.mode,
        )

    def _apply_editable_non_boolean_fields(
        self, stored_config: WorkflowConfig, updated_workflow_config: WorkflowConfig
    ) -> None:
        yaml_config_updated = False

        for attr_name in self._editable_non_boolean_fields:
            new_value = getattr(updated_workflow_config, attr_name)
            if new_value is not None:
                if attr_name == "yaml_config":
                    yaml_config_updated = True
                setattr(stored_config, attr_name, new_value)

        if yaml_config_updated:
            stored_config.parse_execution_config()

    def _update_workflow_values(
        self,
        stored_config: WorkflowConfig,
        updated_workflow_config: WorkflowConfig,
        user: User,
    ) -> None:
        old_yaml = stored_config.yaml_config

        self._apply_editable_non_boolean_fields(stored_config, updated_workflow_config)

        if stored_config.shared != updated_workflow_config.shared:
            stored_config.shared = updated_workflow_config.shared

        if updated_workflow_config.start_hint != stored_config.start_hint:
            stored_config.start_hint = updated_workflow_config.start_hint

        stored_config.updated_by = user.as_user_model()
        logger.debug(f"Store workflow: {stored_config.yaml_config}")

        yaml_changed = self._yaml_content_changed(old_yaml, stored_config.yaml_config)
        if not yaml_changed:
            stored_config.yaml_config = old_yaml

        tool_names = self._collect_governed_tool_names(stored_config)
        enforce_toolkit_policy_for_tools(tool_names, user)

        if yaml_changed:
            stored_config.update(
                yaml_config_history=[
                    YamlConfigHistory(
                        yaml_config=old_yaml or "",
                        date=datetime.now(),
                        created_by=user.as_user_model(),
                    ),
                    *(stored_config.yaml_config_history or []),
                ]
            )
        else:
            stored_config.update()

        logger.info(f"Workflow updated with ID: {stored_config.id}")
        WorkflowMonitoringService.send_update_workflow_metric(
            workflow_id=stored_config.id,
            user_id=user.id,
            user_name=user.name,
            workflow_name=stored_config.name,
            project=stored_config.project,
            success=True,
            mode=stored_config.mode,
        )

    @staticmethod
    def _augment_user_input_with_history(user_input: str, conversation_id: str | None, workflow_id: str) -> str:
        """
        Augment user input with previous workflow execution history for chat mode.

        Args:
            user_input: Original user input
            conversation_id: Conversation ID if in chat mode
            workflow_id: Workflow ID to query executions

        Returns:
            Augmented input with history prepended, or original input if no history
        """
        if not conversation_id:
            return user_input

        from codemie.service.workflow_execution.workflow_execution_history_formatter import format_execution_history

        # Format and inject previous execution history
        history_context = format_execution_history(conversation_id, workflow_id)
        if history_context:
            # Prepend history to user input for workflow execution
            augmented_input = f"{history_context}\n{user_input}"
            logger.debug(
                "Injected execution history into workflow input",
                extra={
                    "workflow_id": workflow_id,
                    "history_length": len(history_context),
                    "original_input_length": len(user_input),
                    "augmented_input_length": len(augmented_input),
                },
            )
            return augmented_input

        return user_input

    @staticmethod
    def _next_history_index(history: list) -> int:
        return max((m.history_index for m in history if m.history_index is not None), default=-1) + 1

    @staticmethod
    def _build_workflow_filters(
        user_id: str | None = None,
        workflow_id: str | None = None,
        project: str | None = None,
        since_date: datetime | None = None,
    ) -> List:
        """Build filter conditions for workflow execution queries.

        The user is matched on `created_by.user_id`, never on the stored display name: the money beside
        these counts is read for one resolved person, and a display-name match would count a different
        population - none at all for a username or an email, everybody sharing the name for a display name.
        """
        filters = []

        if user_id:
            filters.append(WorkflowExecution.created_by['user_id'].astext == user_id)

        if workflow_id:
            filters.append(WorkflowExecution.workflow_id == workflow_id)

        if project:
            filters.append(WorkflowExecution.project == project)

        if since_date:
            filters.append(WorkflowExecution.date >= since_date)

        return filters

    @staticmethod
    def _extract_token_field(field_name: str, field_type):
        """
        Extract a field from tokens_usage JSONB column with null safety.

        Returns COALESCE to 0 for null values to prevent aggregation issues.
        """
        extracted = func.jsonb_extract_path_text(WorkflowExecution.tokens_usage, field_name)
        # Use COALESCE to handle null values - cast to text '0' first, then to target type
        return func.coalesce(extracted, '0').cast(field_type)

    @classmethod
    def _get_workflow_totals(cls, session: Session, filters: List) -> dict:
        """Get total activity across all workflow executions.

        **No money.** `tokens_usage.money_spent` is a persisted per-execution subtotal whose source of
        truth is the spend port, and a SQL sum over those copies is the second route to one number this
        refactor removes. The caller reads the money it needs from `spend_service`.
        """
        total_stmt = select(
            func.sum(cls._extract_token_field('input_tokens', Integer)).label('total_input'),
            func.sum(cls._extract_token_field('output_tokens', Integer)).label('total_output'),
            func.count(WorkflowExecution.id).label('total_executions'),
        )

        if filters:
            total_stmt = total_stmt.where(and_(*filters))

        total_result = session.exec(total_stmt).one()

        return {
            'total_input_tokens': int(total_result.total_input or 0),
            'total_output_tokens': int(total_result.total_output or 0),
            'total_workflow_executions': int(total_result.total_executions or 0),
        }

    @classmethod
    def _get_workflow_breakdown(  # noqa: PLR0913 - one filter per breakdown dimension, keyword-only
        cls,
        session: Session,
        filters: list,
        *,
        user_term: UserTerm | None = None,
        project: str | None = None,
        period: TimeRange | None = None,
        project_owners: tuple[str, ...] = (),
    ) -> list[dict]:
        """Get spending breakdown by individual workflows.

        The SQL groups **activity** by `WorkflowExecution.workflow_id` - the id, never the mutable
        name, which would split one workflow across a rename and merge two that share a name. Money
        is not summed here and is not ordered here: each workflow's figure is one spend-port read
        keyed on the same id the group-by used, and the ordering follows those figures.
        """
        # Join WorkflowExecution with WorkflowConfig to get workflow names
        breakdown_stmt = (
            select(
                WorkflowExecution.workflow_id,
                WorkflowConfig.name,
                func.sum(cls._extract_token_field('input_tokens', Integer)).label('input_tokens'),
                func.sum(cls._extract_token_field('output_tokens', Integer)).label('output_tokens'),
                func.count(WorkflowExecution.id).label('execution_count'),
            )
            .join(WorkflowConfig, WorkflowExecution.workflow_id == WorkflowConfig.id, isouter=True)
            .group_by(WorkflowExecution.workflow_id, WorkflowConfig.name)
        )

        if filters:
            breakdown_stmt = breakdown_stmt.where(and_(*filters))

        # Ordered by the id rather than by money: the money is not in this query any more, and a
        # stable key keeps the rows and the figures read for them lined up.
        breakdown_stmt = breakdown_stmt.order_by(WorkflowExecution.workflow_id)

        breakdown_results = session.exec(breakdown_stmt).all()

        workflow_ids = [row[0] for row in breakdown_results]
        spend = _workflow_breakdown_spend(
            workflow_ids, user_term=user_term, project=project, period=period, project_owners=project_owners
        )
        logger.info(
            f"Workflow spending breakdown read the ledger for {len(workflow_ids)} workflow(s) "
            "over one window, each with the report's whole scope"
        )

        breakdown = []
        for row, rendered in zip(breakdown_results, spend, strict=True):
            workflow_id_val = row[0]
            exec_count = int(row[4] or 0)

            breakdown.append(
                {
                    'dimension_type': 'workflow',
                    'dimension_id': workflow_id_val,
                    'dimension_name': row[1] or workflow_id_val,
                    'money_spent': rendered.figure,
                    'input_tokens': int(row[2] or 0),
                    'output_tokens': int(row[3] or 0),
                    'workflow_execution_count': exec_count,
                    'average_cost_per_item': _average_cost(rendered.figure, exec_count),
                    **spend_fields(rendered),
                }
            )

        # Ordered by the port figure, descending. An absent figure sorts **last** rather than as a
        # zero: the first key separates the two outright, so no row nobody has a figure for is ranked
        # among the figures.
        breakdown.sort(key=lambda row: (row['money_spent'] is not None, row['money_spent'] or 0.0), reverse=True)

        return breakdown

    @classmethod
    def get_pool_enabled_workflow_configs(cls) -> list[WorkflowConfig]:
        return _workflow_config_repository.get_pool_enabled_workflow_configs()
