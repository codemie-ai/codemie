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
Registry that materializes reference entries (workflow executions, ...) in conversation history.

This module provides functionality to resolve workflow execution references stored
in conversation history into their full materialized form (thoughts, output, etc.).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from codemie.configs import logger
from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionStatusEnum
from codemie.core.workflow_models.workflow_execution import ACTIVE_STATUSES
from codemie.rest_api.models.conversation import GeneratedMessage

if TYPE_CHECKING:
    from codemie.rest_api.models.conversation import Conversation

_VISIBLE_WITHOUT_OUTPUT = {
    *ACTIVE_STATUSES,
    WorkflowExecutionStatusEnum.ABORTED,
    WorkflowExecutionStatusEnum.FAILED,
    WorkflowExecutionStatusEnum.INTERRUPTED,
}


#: Expands the entries of one kind. Receives every entry of that kind in history order (so a kind can
#: batch its lookups) plus the conversation, and returns the expanded entries in the same order and count.
Materializer = Callable[[list[GeneratedMessage], "Conversation"], list[GeneratedMessage]]

WORKFLOW_KIND = "workflow"

_MATERIALIZERS: dict[str, Materializer] = {}
_BOUNDS: ContextVar[Mapping[str, int]] = ContextVar("history_materializer_bounds", default={})
_LIGHT_MATERIALIZERS: dict[str, Materializer] = {}


def register(kind: str, materializer: Materializer, *, light: Materializer | None = None) -> None:
    """Register (or replace) the materializer for a reference kind. ``light`` is the kind's expansion for a load
    that does not render the history (``materialize(..., content=False)``): only the fields bookkeeping reads (cost),
    with no read of the referenced content; without one, such a load leaves the kind's entries raw."""
    _MATERIALIZERS[kind] = materializer
    if light is None:
        _LIGHT_MATERIALIZERS.pop(kind, None)
    else:
        _LIGHT_MATERIALIZERS[kind] = light


@contextmanager
def bounded(bounds: Mapping[str, int]) -> Iterator[None]:
    """Within the block, the materializer of each kind in ``bounds`` expands its open entry only up to the given
    position (``bound_of``): the position a live cursor was taken at, so a history page and the stream resumed after
    that cursor do not overlap. A kind not named is not bounded. Scoped to the calling context (thread or task)."""
    token = _BOUNDS.set(dict(bounds))
    try:
        yield
    finally:
        _BOUNDS.reset(token)


def bound_of(kind: str) -> int | None:
    """The position the materializer of ``kind`` expands up to inside ``bounded``, else None (no bound)."""
    return _BOUNDS.get().get(kind)


def current_bounds() -> Mapping[str, int]:
    """The positions of the enclosing ``bounded`` block by kind (empty outside one). A reference entry of a bounded kind
    is inside the snapshot only while its ref's last ``:``-separated part, the position of its input, is at most the
    bound; a page of the history leaves the others out (``ConversationService.get_conversation_history_slice``)."""
    return _BOUNDS.get()


def reference_kind(message: GeneratedMessage) -> str | None:
    """The reference kind of a history entry, or None for an ordinary entry.

    The only mapping from `history_ref.kind` / `workflow_execution_ref` + `execution_id` to a kind string.
    """
    if message.history_ref is not None:
        return message.history_ref.kind
    if message.workflow_execution_ref and message.execution_id:
        return WORKFLOW_KIND
    return None


def materialize(
    history: list[GeneratedMessage], conversation: Conversation, *, content: bool = True
) -> list[GeneratedMessage]:
    """Expand the reference entries of `history` through the registered materializers.

    Order is preserved. Entries of an unregistered kind pass through; if a kind's materializer raises
    (or breaks the same-count contract) its entries stay raw and only ids are logged. ``content=False`` (a load that
    does not render the history) uses each kind's light materializer and leaves a kind without one raw.
    """
    if not history:
        return []
    registry = _MATERIALIZERS if content else _LIGHT_MATERIALIZERS

    positions_by_kind: dict[str, list[int]] = {}
    for position, message in enumerate(history):
        kind = reference_kind(message)
        if kind is not None and kind in registry:
            positions_by_kind.setdefault(kind, []).append(position)

    result = list(history)
    for kind, positions in positions_by_kind.items():
        entries = [history[position] for position in positions]
        try:
            expanded = registry[kind](entries, conversation)
            if len(expanded) != len(entries):
                raise ValueError("materializer changed the number of entries")
        except Exception as e:
            logger.error(
                f"Failed to materialize '{kind}' references of conversation {getattr(conversation, 'id', None)} "
                f"(history_index={[m.history_index for m in entries]}): {type(e).__name__}"
            )
            continue
        for position, message in zip(positions, expanded, strict=True):
            result[position] = message
    return result


def _materialize_workflow_entries(
    entries: list[GeneratedMessage], conversation: Conversation
) -> list[GeneratedMessage]:
    workflow_id = conversation.initial_assistant_id
    expanded = []
    for message in entries:
        try:
            expanded.append(_materialize_execution_reference(message, workflow_id))
        except Exception as e:
            logger.error(
                f"Failed to materialize execution reference {message.execution_id}: {type(e).__name__}",
            )
            expanded.append(message)
    return expanded


register(WORKFLOW_KIND, _materialize_workflow_entries)


def _materialize_execution_reference(message: GeneratedMessage, workflow_id: str | None = None) -> GeneratedMessage:
    """
    Materialize a single workflow execution reference into full message with thoughts.

    Args:
        message: GeneratedMessage with workflow_execution_ref=True and execution_id
        workflow_id: Optional workflow ID to set as assistant_id

    Returns:
        Materialized GeneratedMessage
    """
    from codemie.service.workflow_service import WorkflowService

    execution_id = message.execution_id

    execution = WorkflowService.find_workflow_execution_by_id(execution_id)
    if not execution:
        logger.warning(f"Workflow execution {execution_id} not found, keeping reference as-is")
        return message

    thoughts = _get_execution_thoughts(
        execution_id, history_index=message.history_index, run_status=execution.overall_status
    )
    final_output = _resolve_execution_output(execution, thoughts, execution_id)

    return GeneratedMessage(
        role=message.role,
        message=final_output,
        history_index=message.history_index,
        date=message.date or execution.update_date or execution.date,
        assistant_id=workflow_id or message.assistant_id,
        thoughts=thoughts,
        response_time=message.response_time,
        input_tokens=execution.tokens_usage.input_tokens if execution.tokens_usage else None,
        output_tokens=execution.tokens_usage.output_tokens if execution.tokens_usage else None,
        cache_read_input_tokens=execution.tokens_usage.cached_tokens if execution.tokens_usage else None,
        cache_creation_input_tokens=execution.tokens_usage.cache_creation_tokens if execution.tokens_usage else None,
        money_spent=execution.tokens_usage.money_spent if execution.tokens_usage else None,
        # **The flags travel with the figure.** This is a read path: it lifts the stored figure onto
        # the message being returned, and carrying the number without them hands a caller a settled
        # SUBTOTAL that is indistinguishable from a final cost. A dropped flag one layer out is the
        # same producer/consumer gap in a new place.
        money_spent_pending=execution.tokens_usage.money_spent_pending if execution.tokens_usage else None,
        money_spent_unavailable=(execution.tokens_usage.money_spent_unavailable if execution.tokens_usage else None),
        workflow_execution_ref=True,
        execution_id=execution_id,
        execution_status=execution.overall_status,
    )


def _resolve_execution_output(execution: WorkflowExecution, thoughts: list[dict], execution_id: str) -> str:
    """Return hydrated assistant text, empty while the workflow run is still in progress."""
    if execution.overall_status in ACTIVE_STATUSES:
        return ""

    final_output = execution.output or ""
    if not final_output and thoughts:
        final_output = thoughts[-1].get("message", "")
    if not final_output:
        final_output = _get_last_completed_state_output(execution_id) or ""
    return final_output


def _get_last_completed_state_output(execution_id: str) -> str | None:
    from codemie.core.workflow_models import WorkflowExecutionState

    try:
        states = WorkflowExecutionState.get_all_by_fields(
            fields={"execution_id.keyword": execution_id}, order_by="date"
        )
        return next((s.output for s in reversed(states) if s.output), None)
    except Exception as e:
        logger.error(f"Failed to get last state output for execution {execution_id}: {e}", exc_info=True)
        return None


def get_last_completed_state_output(execution_id: str) -> str | None:
    """Public entry to the last non-empty state output of an execution (None when absent or on lookup error)."""
    return _get_last_completed_state_output(execution_id)


def _get_execution_thoughts(
    execution_id: str,
    history_index: int | None = None,
    run_status: WorkflowExecutionStatusEnum | None = None,
) -> list[dict]:
    """
    Retrieve thoughts for a workflow execution ordered by creation time.

    Includes completed states with output and states that are still in progress,
    aborted, failed, or interrupted even when output is empty.

    Args:
        execution_id: The workflow execution ID
        history_index: When provided, return only states tagged with this turn index.
            Falls back to all states when no states carry a history_index (legacy data).
        run_status: The run's own overall_status. A step's own IN_PROGRESS status is only
            trusted to mean "still running" when the run itself is IN_PROGRESS -- otherwise
            it is a leftover row from a run that has since finished/aborted/interrupted/
            required auth, and must not be reported as in progress. Defaults to None (not
            live), so callers that don't pass it keep today's behavior.

    Returns:
        List of thought dicts, one per visible execution state
    """
    from codemie.core.workflow_models import WorkflowExecutionState

    run_is_live = run_status == WorkflowExecutionStatusEnum.IN_PROGRESS
    run_is_recovering = run_status == WorkflowExecutionStatusEnum.RECOVERING

    try:
        states = WorkflowExecutionState.get_all_by_fields(
            fields={"execution_id.keyword": execution_id}, order_by="date"
        )

        if history_index is not None and any(s.history_index is not None for s in states):
            filtered = [s for s in states if s.history_index == history_index]
            if filtered:
                states = filtered

        return [
            {
                "id": state.id,
                "author_name": state.name,
                "author_type": "WorkflowState",
                "message": state.output or "",
                "input_text": state.task or None,
                "children": [],
                "in_progress": run_is_live and state.status == WorkflowExecutionStatusEnum.IN_PROGRESS,
                "interrupted": state.status == WorkflowExecutionStatusEnum.INTERRUPTED
                or (run_is_recovering and state.status == WorkflowExecutionStatusEnum.IN_PROGRESS),
                "aborted": state.status == WorkflowExecutionStatusEnum.ABORTED,
                "truncated": state.truncated,
            }
            for state in states
            if state.output or state.status in _VISIBLE_WITHOUT_OUTPUT
        ]
    except Exception as e:
        logger.error(f"Failed to get thoughts for execution {execution_id}: {e}", exc_info=True)
        return []
