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

import contextvars
import copy
import html
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, BinaryIO, List, Mapping, TYPE_CHECKING, NoReturn

from codemie_tools.base.utils import get_encoding
from fastapi import BackgroundTasks, status
from pydantic import BaseModel
from sqlalchemy import bindparam
from sqlalchemy import update as sa_update
from sqlmodel import select, and_, delete, func, or_, text, Session

from codemie.chains.base import Thought
from codemie.clients.postgres import get_session
from codemie.configs import config, logger
from codemie.core.ability import Ability, Action
from codemie.core.constants import ChatRole
from codemie.core.dependecies import get_current_project
from codemie.core.event_loop import run_coroutine_blocking
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import (
    AssistantChatRequest,
    UpdateConversationRequest,
    UpdateAiMessageRequest,
    TokensUsage,
    VirtualIdeChatRequest,
)
from codemie.rest_api.utils.client_context import ClientSource
from codemie.rest_api.models.base import ConversationStatus
from codemie.rest_api.models.conversation import (
    ChatTurnData,
    Conversation,
    ConversationMetrics,
    ConversationFinishResponse,
    ConversationFinishResult,
    ConversationHistoryEntry,
    GeneratedMessage,
    HistoryRef,
    UserMark,
    UpsertHistoryRequest,
    ConversationListItem,
    ConversationSearchResponse,
    SearchResultItem,
)
from codemie.rest_api.models.index import SortOrder
from codemie.rest_api.models.conversation_folder import ConversationFolder
from codemie.rest_api.models.assistant_folder import (
    AssistantFolderDeleteResponse,
    AssistantFolderListItem,
)
from codemie.rest_api.models.feedback import FeedbackRequest, FeedbackDeleteRequest
from codemie.rest_api.models.share.shared_conversation import SharedConversation
from codemie.rest_api.models.standard import AuthorEnum
from codemie.rest_api.security.user import User
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.assistant.assistant_repository import AssistantRepository, AssistantScope
from codemie.service.chat_naming_service import ChatNamingService
from codemie.service.conversation import clear_participants
from codemie.service.conversation.history_materializer import current_bounds, materialize
from codemie.service.conversation.history_write_guard import update_unless_fenced
from codemie.service.feed_wake import conversation_key, mark
from codemie.service.llm_service.llm_service import LLMService, llm_service
from codemie.service.monitoring.conversation_monitoring_service import ConversationMonitoringService
from codemie.service.monitoring.headroom_monitoring_service import HeadroomMonitoringService
from codemie.service.monitoring.routing_monitoring_service import RoutingMonitoringService
from codemie.service.spend.coverage import SpendDimension, SpendResult, TimeRange
from codemie.service.spend.hydration import Hydrated, hydrate_request_cost
from codemie.service.spend.ledger import ComposedScope, DimensionScope, LedgerUsage, UsageSoFar, UsageState, UserTerm
from codemie.service.spend.rendering import RenderedSpend, render_composed_spend, render_spend, spend_fields
from codemie.service.spend.spend_service import MarkRead, spend_service

if TYPE_CHECKING:
    from codemie.service.stt_service import SttResult
    from codemie.rest_api.models.assistant import Assistant
    from codemie.service.request_summary_manager import LLMRun
else:
    Assistant = Any


def _tombstone(conversation: Conversation, removed: list[GeneratedMessage]) -> None:
    """Add the references of the removed reference entries to `history_tombstones` (once each).

    Committed in one UPDATE before the history without them is saved (`update()` leaves the column out), so a writer
    of the kind sees the tombstone before the entry is gone and a save from an older read never drops it.
    """
    refs = [message.history_ref.model_dump() for message in removed if message.history_ref is not None]
    if not refs:
        return
    tombstones = Conversation.add_history_tombstones(conversation.id, refs)
    if tombstones is not None:
        conversation.history_tombstones = tombstones


def with_entry_keys(history: Sequence[GeneratedMessage]) -> list[ConversationHistoryEntry]:
    """``history`` (a page or the whole) as response entries, each with the key its live frames carry in
    ``history_ref`` (contract 7.2), so a client matches frames to an entry by one rule for every kind.

    - A reference entry (a CodeMinion's): its stored ``history_ref``.
    - An assistant exchange: ``assistant_ref`` of its answer's ``history_key``, else its ``request_id``, the key the
      turn's frames carry, on the answer and on its question. A resumed turn saves under its own request id and keeps
      the paused entry's key in ``history_key``, so the entry keeps one key across the resume. The n-th question at
      a ``history_index`` pairs with the n-th answer there (variants in order; a reversed page reverses both). An
      answer saved without a request id (before it was recorded, or imported) has no key: no turn that streams frames
      saves one, since every request has an id. A question whose answer is not on this page has no key.
    """
    answers = _answer_keys(history)
    questions: dict[int | None, int] = {}
    answered: dict[int | None, int] = {}
    entries: list[ConversationHistoryEntry] = []
    for message in history:
        if message.history_ref is not None:
            key = message.history_ref
        else:
            seen = questions if message.role == ChatRole.USER else answered
            key = _nth_key(answers.get(message.history_index, []), seen, message.history_index)
        entries.append(ConversationHistoryEntry.of(message, key))
    return entries


def _answer_keys(history: Sequence[GeneratedMessage]) -> dict[int | None, list[HistoryRef | None]]:
    """The key of each assistant answer without a stored reference, in order, per ``history_index``."""
    from codemie.service.conversation.feed_sources import assistant_ref  # noqa: PLC0415 - avoids an import cycle

    answers: dict[int | None, list[HistoryRef | None]] = {}
    for message in history:
        if message.history_ref is None and message.role == ChatRole.ASSISTANT:
            ref = message.history_key or message.request_id
            key = HistoryRef(**assistant_ref(ref, "")) if ref else None
            answers.setdefault(message.history_index, []).append(key)
    return answers


def _nth_key(
    keys: list[HistoryRef | None], seen: dict[int | None, int], history_index: int | None
) -> HistoryRef | None:
    """The next unused key at ``history_index`` (counted in ``seen``), None when the answers ran out."""
    nth = seen.get(history_index, 0)
    seen[history_index] = nth + 1
    return keys[nth] if nth < len(keys) else None


def _guard_finished(conversation: Conversation) -> None:
    if conversation.finished_at:
        _raise_conversation_finished(conversation.id)


def _raise_conversation_finished(conversation_id: str) -> NoReturn:
    raise ExtendedHTTPException(
        code=status.HTTP_409_CONFLICT,
        message="Conversation is finished",
        details=f"This conversation was closed and can no longer receive new messages (id={conversation_id}).",
        help="Start a new conversation to continue.",
    )


def _raise_conversation_not_found(conversation_id: str) -> NoReturn:
    raise ExtendedHTTPException(
        code=status.HTTP_404_NOT_FOUND,
        message="Conversation not found",
        details=f"The conversation with ID [{conversation_id}] could not be found in the system.",
        help="Please verify the conversation ID and try again. If you believe this is an error, contact support.",
    )


_CLIENT_TYPE_TO_IMPORT_SOURCE: dict[str, str] = {
    "codemie-claude": "claude_cli",
    "codemie-claude-acp": "claude_cli",
    "claude-desktop": "claude_desktop",
    "codemie-codex": "codex",
    "codemie-gemini": "gemini",
    "codemie-copilot": "copilot_cli",
    "codemie-opencode": "opencode",
    "codemie-pi": "pi",
    "codemie-kimi": "kimi",
    "codemie-kimi-acp": "kimi",
}


async def _composed_per_dimension_value(
    dimension: SpendDimension,
    values: List[str],
    user_term: UserTerm | None,
    project: str | None,
    project_owners: tuple[str, ...],
    period: TimeRange,
) -> dict[str, SpendResult]:
    """One composed read per dimension value, all within a single trip onto the app loop."""
    return {
        value: await spend_service.aggregate_composed(
            period,
            ComposedScope(
                user=user_term,
                project=project,
                dimension=DimensionScope(dimension, value),
                project_owners=project_owners,
            ),
        )
        for value in values
    }


def _spend_per_dimension_value(
    dimension: SpendDimension,
    values: List[str],
    *,
    user_term: UserTerm | None,
    project: str | None,
    period: TimeRange | None,
    project_owners: tuple[str, ...] = (),
) -> List[RenderedSpend]:
    """Each value's own figure, read with the report's **whole** scope carried on every one of them.

    **Deliberately not `aggregate_by_dimension`.** That read is a dashboard table's: it narrows by a
    dashboard's `ReportFilter` at most and never by this report's `ComposedScope`, so using it here would
    silently drop this report's own conjunction and foot one person's rows with every other person's
    spend on the same assistant. One `aggregate_composed` per value keeps the conjunction the report was
    asked for. The value set is what *this* filter matched, so the round-trip count is the breakdown's
    own row count and nothing wider.

    A `None` period means the port is not asked at all, and a timeout means it did not answer: both
    yield an absent figure per row rather than a zero, because a zero is a claim that nothing was
    spent. `run_coroutine_blocking` returns `None` on timeout instead of raising for exactly this -
    a slow ledger degrades a figure rather than failing the request.

    (A near-copy of `WorkflowService._workflow_breakdown_spend`. Kept a copy rather than shared,
    because the alternative is one of these two services importing the other for a bridge neither
    owns; the rule they must not diverge on - the whole scope on every value - is written out in
    both.)
    """
    if period is None or not values:
        return [render_spend(None) for _ in values]

    results = run_coroutine_blocking(
        _composed_per_dimension_value(dimension, values, user_term, project, project_owners, period),
        on_timeout=f"{dimension.value} spending breakdown spend read",
    )
    if results is None:
        return [render_spend(None) for _ in values]
    # One composed scope's figure per row: partial, never sized (`render_composed_spend`).
    return [render_composed_spend(results.get(value)) for value in values]


def _average_cost(figure: float | None, item_count: int) -> float | None:
    """The per-item cost, or **nothing at all** where no such cost exists.

    Two absences used to arrive as `0.0`, and on a report a zero is a claim: *this dimension costs
    nothing per item*. Neither absence supports it - no items means there is no ratio to state, and an
    unknown numerator makes the quotient unknown too. A figure that exists but is *qualified* does
    yield a ratio, which inherits the qualification from the row's annotation exactly as the figure
    does: it is the same money, divided.
    """
    if figure is None or item_count <= 0:
        return None
    return round(figure / item_count, 5)


class SpendingGroupBreakdown(BaseModel):
    """Spending breakdown by dimension.

    `money_spent` is one spend-port figure for this dimension value within the report's own scope,
    and it carries the port's three states: `None` is **no figure** and never a zero, and the
    `spend_*` triple says whether the figure is short and by how much.
    """

    dimension_type: str  # "assistant" or "workflow"
    dimension_id: str
    dimension_name: str
    money_spent: float | None = None
    input_tokens: int
    output_tokens: int
    conversation_count: int | None = None  # For assistants
    workflow_execution_count: int | None = None  # For workflows
    average_cost_per_item: float | None = None
    spend_unavailable: bool = False
    spend_partial: bool = False
    spend_missing_amount: float | None = None


class SpendingAnalyticsResult(BaseModel):
    """Result of spending analytics query from ConversationMetrics.

    **Carries no money total, deliberately.** The one money figure this report has is read once, over
    the whole filter conjunction, by the caller that owns the report - `GetSpendingTool`. A total here
    would be the conversation half of a sum, and a sum of two independently floored figures is not a
    figure at all (AD-29): if either half were short the total would be short by an unknown amount and
    would say nothing about it. Only `spending_breakdown` carries money, one port figure per assistant.
    """

    total_input_tokens: int
    total_output_tokens: int
    total_conversations: int
    spending_breakdown: List[SpendingGroupBreakdown]  # Only assistant breakdown


class ConversationMetricsWithAssistants(BaseModel):
    """Single conversation metric with associated assistant IDs."""

    metric: Any  # ConversationMetrics
    assistant_ids: List[str]


class ConversationMetricsResult(BaseModel):
    """Result of conversation metrics query."""

    total_count: int
    metrics_with_assistants: List[ConversationMetricsWithAssistants]


USER_FIELD_KEY = "user_id.keyword"
CATEGORY_FIELD_KEY = "folder.keyword"


@dataclass
class UpsertChatHistoryParams:
    """Parameters for upserting chat history and recording conversation metrics."""

    request: AssistantChatRequest
    assistant: Assistant
    user: User
    assistant_response: str = ""
    time_elapsed: float = 0.0
    tokens_usage: TokensUsage | None = None
    thoughts: List[Thought] = field(default_factory=list)
    status: ConversationStatus = ConversationStatus.SUCCESS
    user_message_received_at: datetime | None = None
    a2ui_envelopes: list[dict] | None = None
    request_id: str | None = None
    #: The GET key of the entry when it is not `request_id` (a resumed turn's paused entry); see `GeneratedMessage`.
    history_key: str | None = None
    background_tasks: BackgroundTasks | None = None
    llm_runs: List["LLMRun"] | None = None
    in_progress: bool = False
    client_source: ClientSource | None = None
    # The model the agent runs on (agent.llm_model); falls back to the request pick, then the assistant's own model.
    llm_model: str | None = None
    attributes: dict[str, str] | None = None

    def __post_init__(self) -> None:
        if self.tokens_usage is None:
            self.tokens_usage = TokensUsage(input_tokens=0, output_tokens=0, money_spent=0.0)
        if self.thoughts is None:
            self.thoughts = []


def _summed_ledger_usage(usages: Sequence[LedgerUsage]) -> LedgerUsage:
    """Token sums across ledger usages; a cache figure stays None only when every usage left it None."""

    def cache(values: list[int | None]) -> int | None:
        known = [value for value in values if value is not None]
        return sum(known) if known else None

    return LedgerUsage(
        input_tokens=sum(usage.input_tokens for usage in usages),
        output_tokens=sum(usage.output_tokens for usage in usages),
        cache_read_input_tokens=cache([usage.cache_read_input_tokens for usage in usages]),
        cache_creation_input_tokens=cache([usage.cache_creation_input_tokens for usage in usages]),
    )


def _summed_turns(parts: Sequence[Hydrated], money_spent: float | None) -> Hydrated:
    """One entry's money from the hydrations of its turn ids, each counted once: settled (the sum) when every id
    settled, unchanged while one is still pending, else presented unavailable with the settled part."""
    if all(part.settled_now for part in parts):
        usages = [part.usage for part in parts]
        usage = _summed_ledger_usage(usages) if all(u is not None for u in usages) else None
        return Hydrated.settled(sum((Decimal(str(part.money_spent)) for part in parts), Decimal(0)), usage)
    if any(part.pending for part in parts):
        return Hydrated.unchanged(money_spent, pending=True, unavailable=False)
    return Hydrated.presented_unavailable(sum(part.money_spent or 0.0 for part in parts if part.settled_now))


def _summed_usage_so_far(answers: Sequence[UsageSoFar | None]) -> UsageSoFar | None:
    """One entry's provisional usage from the answers for its request ids: unavailable when one is, the rows summed
    otherwise, None when no id has rows."""
    if any(answer is not None and answer.state is UsageState.UNAVAILABLE for answer in answers):
        return UsageSoFar.unavailable()
    rows = [answer for answer in answers if answer is not None and answer.state is UsageState.ROWS]
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]
    return UsageSoFar.rows(
        sum((answer.figure for answer in rows), Decimal(0)),
        _summed_ledger_usage([answer.usage for answer in rows]),
    )


_UNBOUNDED_META_SQL = """
    SELECT
        id, conversation_id, conversation_name, llm_model, folder, pinned,
        user_id, user_name, assistant_ids, assistant_data, initial_assistant_id,
        final_user_mark, final_operator_mark, project, mcp_server_single_usage,
        is_workflow_conversation, conversation_details, assistant_details,
        user_abilities, date, update_date, finished_at, attributes,
        jsonb_array_length(COALESCE(history, '[]'::jsonb)) AS total_count,
        (SELECT MIN((elem->>'date')::timestamptz)
         FROM jsonb_array_elements(COALESCE(history, '[]'::jsonb)) AS elem
         WHERE NULLIF(TRIM(elem->>'date'), '') IS NOT NULL) AS very_first_msg_at,
        (SELECT MAX((elem->>'date')::timestamptz)
         FROM jsonb_array_elements(COALESCE(history, '[]'::jsonb)) AS elem
         WHERE NULLIF(TRIM(elem->>'date'), '') IS NOT NULL) AS very_last_msg_at
    FROM conversations
    WHERE conversation_id = :cid
"""

_BOUNDED_META_SQL = """
    SELECT
        c.id, c.conversation_id, c.conversation_name, c.llm_model, c.folder, c.pinned,
        c.user_id, c.user_name, c.assistant_ids, c.assistant_data, c.initial_assistant_id,
        c.final_user_mark, c.final_operator_mark, c.project, c.mcp_server_single_usage,
        c.is_workflow_conversation, c.conversation_details, c.assistant_details,
        c.user_abilities, c.date, c.update_date, c.finished_at, c.attributes,
        jsonb_array_length(s.history) AS total_count,
        (SELECT MIN((elem->>'date')::timestamptz)
         FROM jsonb_array_elements(s.history) AS elem
         WHERE NULLIF(TRIM(elem->>'date'), '') IS NOT NULL) AS very_first_msg_at,
        (SELECT MAX((elem->>'date')::timestamptz)
         FROM jsonb_array_elements(s.history) AS elem
         WHERE NULLIF(TRIM(elem->>'date'), '') IS NOT NULL) AS very_last_msg_at
    FROM conversations c
    CROSS JOIN LATERAL (
        SELECT COALESCE(jsonb_agg(h.elem ORDER BY h.ord), '[]'::jsonb) AS history
        FROM jsonb_array_elements(COALESCE(c.history, '[]'::jsonb)) WITH ORDINALITY AS h(elem, ord)
        WHERE NOT (
            CASE
                WHEN (CAST(:bounds_json AS jsonb) ->> (h.elem->'history_ref'->>'kind')) IS NOT NULL
                     AND COALESCE(h.elem->'history_ref'->>'ref', '') ~ ':[0-9]+$'
                THEN substring(h.elem->'history_ref'->>'ref' from ':([0-9]+)$')::numeric
                     > (CAST(:bounds_json AS jsonb) ->> (h.elem->'history_ref'->>'kind'))::numeric
                ELSE false
            END
        )
    ) AS s
    WHERE c.conversation_id = :cid
"""

_UNBOUNDED_SLICE_SQL: dict[SortOrder | None, str] = {
    SortOrder.DESC: """
        SELECT elem FROM conversations c
        CROSS JOIN LATERAL jsonb_array_elements(c.history) WITH ORDINALITY AS t(elem, ord)
        WHERE c.conversation_id = :cid
        ORDER BY (elem->>'date')::timestamptz DESC NULLS LAST, ord ASC
        OFFSET :off LIMIT :lim
    """,
    SortOrder.ASC: """
        SELECT elem FROM conversations c
        CROSS JOIN LATERAL jsonb_array_elements(c.history) WITH ORDINALITY AS t(elem, ord)
        WHERE c.conversation_id = :cid
        ORDER BY (elem->>'date')::timestamptz ASC NULLS LAST, ord ASC
        OFFSET :off LIMIT :lim
    """,
    None: """
        SELECT elem FROM conversations c
        CROSS JOIN LATERAL jsonb_array_elements(c.history) WITH ORDINALITY AS t(elem, ord)
        WHERE c.conversation_id = :cid
        ORDER BY ord
        OFFSET :off LIMIT :lim
    """,
}

_BOUNDED_SLICE_SQL: dict[SortOrder | None, str] = {
    SortOrder.DESC: """
        SELECT elem FROM conversations c
        CROSS JOIN LATERAL jsonb_array_elements(c.history) WITH ORDINALITY AS t(elem, ord)
        WHERE c.conversation_id = :cid
          AND NOT (
              CASE
                  WHEN (CAST(:bounds_json AS jsonb) ->> (t.elem->'history_ref'->>'kind')) IS NOT NULL
                       AND COALESCE(t.elem->'history_ref'->>'ref', '') ~ ':[0-9]+$'
                  THEN substring(t.elem->'history_ref'->>'ref' from ':([0-9]+)$')::numeric
                       > (CAST(:bounds_json AS jsonb) ->> (t.elem->'history_ref'->>'kind'))::numeric
                  ELSE false
              END
          )
        ORDER BY (elem->>'date')::timestamptz DESC NULLS LAST, ord ASC
        OFFSET :off LIMIT :lim
    """,
    SortOrder.ASC: """
        SELECT elem FROM conversations c
        CROSS JOIN LATERAL jsonb_array_elements(c.history) WITH ORDINALITY AS t(elem, ord)
        WHERE c.conversation_id = :cid
          AND NOT (
              CASE
                  WHEN (CAST(:bounds_json AS jsonb) ->> (t.elem->'history_ref'->>'kind')) IS NOT NULL
                       AND COALESCE(t.elem->'history_ref'->>'ref', '') ~ ':[0-9]+$'
                  THEN substring(t.elem->'history_ref'->>'ref' from ':([0-9]+)$')::numeric
                       > (CAST(:bounds_json AS jsonb) ->> (t.elem->'history_ref'->>'kind'))::numeric
                  ELSE false
              END
          )
        ORDER BY (elem->>'date')::timestamptz ASC NULLS LAST, ord ASC
        OFFSET :off LIMIT :lim
    """,
    None: """
        SELECT elem FROM conversations c
        CROSS JOIN LATERAL jsonb_array_elements(c.history) WITH ORDINALITY AS t(elem, ord)
        WHERE c.conversation_id = :cid
          AND NOT (
              CASE
                  WHEN (CAST(:bounds_json AS jsonb) ->> (t.elem->'history_ref'->>'kind')) IS NOT NULL
                       AND COALESCE(t.elem->'history_ref'->>'ref', '') ~ ':[0-9]+$'
                  THEN substring(t.elem->'history_ref'->>'ref' from ':([0-9]+)$')::numeric
                       > (CAST(:bounds_json AS jsonb) ->> (t.elem->'history_ref'->>'kind'))::numeric
                  ELSE false
              END
          )
        ORDER BY ord
        OFFSET :off LIMIT :lim
    """,
}


class ConversationService:
    """
    Service class for Conversation and related models, captures all business logic.
    """

    @staticmethod
    def _truncate_name(msg: str | None) -> str:
        msg = msg or ""
        return (msg[:50] + "...") if len(msg) > 50 else msg

    @staticmethod
    def _get_initial_image_generation_settings(assistant: Assistant | None) -> dict[str, Any]:
        if not assistant:
            return {
                "enable_image_generation": None,
                "image_generation_model": None,
            }

        return {
            "enable_image_generation": getattr(assistant, "enable_image_generation", None),
            "image_generation_model": getattr(assistant, "image_generation_model", None),
        }

    @classmethod
    def _find_or_create_conversation(
        cls, request: AssistantChatRequest, assistant: Assistant, user: User
    ) -> tuple[Conversation, bool, bool]:
        conversation = Conversation.find_by_id(request.conversation_id)
        if not conversation:
            initial_image_settings = cls._get_initial_image_generation_settings(assistant)
            # Create since it does not exist
            conversation = Conversation(
                id=request.conversation_id,
                conversation_id=request.conversation_id,
                conversation_name=cls._truncate_name(request.text),
                user_id=user.id,
                user_name=user.name,
                assistant_ids=[assistant.id],
                initial_assistant_id=assistant.id,
                project=assistant.project,
                enable_image_generation=initial_image_settings["enable_image_generation"],
                image_generation_model=initial_image_settings["image_generation_model"],
            )
            return conversation, True, True

        is_first_turn = not conversation.history or all(
            getattr(msg, "history_index", None) in (None, 0) for msg in conversation.history
        )
        if is_first_turn and conversation.conversation_name in (
            None,
            "",
            cls._truncate_name(request.text),
        ):
            # Conversation was pre-created without a real name — either genuinely
            # unnamed, or only carrying the UI's optimistic client-side truncated
            # name (codemie-ui sets this via PUT /v1/conversations/{id} before the
            # streaming response completes, see _updateChatNameIfNeeded). Either
            # way it's still eligible for LLM naming; only a real user-chosen name
            # should block it.
            conversation.conversation_name = cls._truncate_name(request.text)
            return conversation, False, True

        return conversation, False, False

    @staticmethod
    def _resolve_history_index(request: AssistantChatRequest, conversation: Conversation) -> int:
        if request.history_index is not None:
            return request.history_index
        return Conversation.next_history_index(conversation.history)

    @staticmethod
    def _apply_virtual_ide_model_retention(
        request: AssistantChatRequest, conversation: Conversation, llm_model: str | None
    ) -> None:
        """Retain the resolved model selection on the conversation for CLI/IDE turns."""
        if not isinstance(request, VirtualIdeChatRequest):
            return
        conversation.llm_model = llm_model or conversation.llm_model
        if conversation.llm_model:
            conversation.legacy_ide_model_selection_pending = False
        conversation.image_generation_model = request.image_generation_model or conversation.image_generation_model

    @staticmethod
    def _schedule_naming_background_task(
        background_tasks: BackgroundTasks | None,
        request: AssistantChatRequest,
        assistant_response: str,
        request_id: str | None,
    ) -> None:
        if background_tasks is None:
            return

        # Starlette runs scheduled background tasks in the outer request task,
        # not the copy_context() snapshot active here (see save_chat_history's
        # set_llm_context re-set for why this context is special: it holds the
        # correct litellm_context/dial_credentials/current_username). Snapshot
        # it now and run the naming task inside it, or get_llm_by_credentials
        # sees an empty/stale context and every rename silently no-ops.
        naming_context = contextvars.copy_context()
        background_tasks.add_task(
            naming_context.run,
            ChatNamingService.rename_conversation,
            conversation_id=request.conversation_id,
            first_message=request.text,
            assistant_response=assistant_response,
            request_id=request_id,
        )

    @classmethod
    def _emit_routing_metrics(
        cls,
        *,
        user: User,
        assistant: Assistant,
        conversation,
        tokens_usage: TokensUsage,
        llm_runs: List["LLMRun"] | None,
        request_id: str | None,
    ) -> None:
        """Emit one routing metric per LLM run, or a single collapsed one as a fallback.

        Per-run emission: a single /model generation may involve multiple LLM runs
        (tool-calling loop, fallback/retry, classifier + routed call), each carrying
        its own routing decision. Emitting one event per run (instead of collapsing
        them into RequestSummary.calculate()'s merged RoutingInfo) preserves visibility
        into every routing decision made during the turn, not just the last one.
        """
        if llm_runs:
            for run in llm_runs:
                if run.routing is None or run.routing.is_empty():
                    continue
                RoutingMonitoringService.send_routing_metric(
                    user=user,
                    routing=run.routing,
                    conversation_id=conversation.conversation_id,
                    assistant_id=str(assistant.id),
                    project=get_current_project(fallback=assistant.project),
                    request_id=request_id,
                    llm_run_id=run.run_id,
                )
            return

        if tokens_usage.routing and not tokens_usage.routing.is_empty():
            RoutingMonitoringService.send_routing_metric(
                user=user,
                routing=tokens_usage.routing,
                conversation_id=conversation.conversation_id,
                assistant_id=str(assistant.id),
                project=get_current_project(fallback=assistant.project),
                request_id=request_id,
            )

    @classmethod
    def _emit_headroom_metric(
        cls,
        *,
        user: User,
        assistant: Assistant,
        conversation: Conversation,
        tokens_usage: TokensUsage,
        request_id: str | None,
    ) -> None:
        """Emit the request-level Headroom saving once per completed turn (no-op without savings)."""
        HeadroomMonitoringService.send_compaction_metric(
            user=user,
            savings=tokens_usage.headroom,
            conversation_id=conversation.conversation_id,
            assistant_id=str(assistant.id),
            project=get_current_project(fallback=assistant.project),
            request_id=request_id,
        )

    @staticmethod
    def _resolve_upsert_params(
        params: UpsertChatHistoryParams | None,
        kwargs: dict,
    ) -> UpsertChatHistoryParams:
        if params is None:
            return UpsertChatHistoryParams(**kwargs)
        if kwargs:
            raise TypeError("Cannot specify both params and individual keyword arguments to upsert_chat_history")
        return params

    @staticmethod
    def _resolve_turn_status(
        conversation: Conversation,
        status: ConversationStatus,
        in_progress: bool,
    ) -> ConversationStatus:
        if in_progress or not conversation.history:
            return status
        last_msg = conversation.history[-1]
        if getattr(last_msg, "status", None) == ConversationStatus.INTERRUPTED.value:
            return ConversationStatus.INTERRUPTED
        return status

    @classmethod
    def _handle_turn_completion(
        cls,
        *,
        params: UpsertChatHistoryParams,
        conversation: Conversation,
        llm_model: str,
        status: ConversationStatus,
        schedule_naming: bool,
    ) -> None:
        cls.send_turn_end_metrics(
            user=params.user,
            assistant=params.assistant,
            conversation=conversation,
            tokens_usage=params.tokens_usage,
            time_elapsed=params.time_elapsed,
            llm_model=llm_model,
            status=status,
            request_id=params.request_id,
            client_source=params.client_source,
            attributes=params.attributes,
            llm_runs=params.llm_runs,
            conversation_id=params.request.conversation_id,
        )
        if schedule_naming:
            cls._schedule_naming_background_task(
                params.background_tasks,
                params.request,
                params.assistant_response,
                params.request_id,
            )

    @classmethod
    def send_turn_end_metrics(  # noqa: PLR0913 - keyword-only: what a completed turn reports
        cls,
        *,
        user: User,
        assistant: Assistant,
        conversation: Conversation,
        tokens_usage: TokensUsage,
        time_elapsed: float | None,
        llm_model: str,
        status: ConversationStatus,
        request_id: str | None,
        client_source: Any = None,
        attributes: Any = None,
        llm_runs: Any = None,
        conversation_id: str | None = None,
    ) -> None:
        """What a completed turn reports: the conversation, routing and Headroom metrics, then the upserted
        `ConversationMetrics` row recomputed from `conversation` (`conversation_id` defaults to the conversation's).
        A saved turn and a CodeMinion turn end both report through here."""
        # Rejected requests also reach completion through error-history persistence.
        # Their usage records must not expose attributes from an unreadable conversation.
        run_attributes = attributes
        if Ability(user).can(Action.READ, conversation):
            run_attributes = conversation.attributes

        ConversationMonitoringService.send_conversation_metric(
            user,
            assistant,
            tokens_usage,
            time_elapsed,
            conversation.conversation_id,
            llm_model,
            status,
            request_id=request_id,
            client_source=client_source,
            run_attributes=run_attributes,
        )
        cls._emit_routing_metrics(
            user=user,
            assistant=assistant,
            conversation=conversation,
            tokens_usage=tokens_usage,
            llm_runs=llm_runs,
            request_id=request_id,
        )
        cls._emit_headroom_metric(
            user=user,
            assistant=assistant,
            conversation=conversation,
            tokens_usage=tokens_usage,
            request_id=request_id,
        )
        cls._upsert_conversation_metrics(
            conversation_id=conversation_id or conversation.conversation_id,
            user=user,
            assistant_id=assistant.id,
            conversation=conversation,
            project=assistant.project,
        )

    @staticmethod
    def turn_generated_file_names(
        conversation_id: str | None,
        user_id: str,
        request_id: str | None,
        workspace_service: AgentWorkspaceService | None = None,
    ) -> list[str]:
        """Files the turn's tools published into the workspace; a lookup failure must not lose the turn."""
        if not (conversation_id and request_id):
            return []
        try:
            workspace_service = workspace_service or AgentWorkspaceService()
            return workspace_service.turn_artifact_tokens(conversation_id, user_id, request_id)
        except Exception:
            logger.exception(f"Could not list the files published in turn {request_id}")
            return []

    @staticmethod
    def _latest_pair_is_empty_answer_failure(conversation: Conversation, history_index: int) -> bool:
        """A retry at the index of an empty-answer failure replaces that pair instead of appending (EPMCDME-17344)."""
        return history_index in conversation.empty_answer_failure_indexes()

    @classmethod
    def _turn_generated_file_names(
        cls, workspace_service: AgentWorkspaceService, params: UpsertChatHistoryParams
    ) -> list[str]:
        return cls.turn_generated_file_names(
            params.request.conversation_id, params.user.id, params.request_id, workspace_service
        )

    @classmethod
    def upsert_chat_history(
        cls,
        params: UpsertChatHistoryParams | None = None,
        **kwargs,
    ) -> None:
        """Upsert chat history for a completed or in-progress turn."""
        params = cls._resolve_upsert_params(params, kwargs)

        request = params.request
        assistant = params.assistant
        user = params.user
        in_progress = params.in_progress

        llm_model = params.llm_model or request.llm_model or assistant.llm_model_type

        conversation, should_create_conversation, schedule_naming = cls._find_or_create_conversation(
            request, assistant, user
        )
        if not should_create_conversation:
            _guard_finished(conversation)
        if params.attributes and (should_create_conversation or not conversation.history):
            conversation.attributes = params.attributes

        cls._apply_virtual_ide_model_retention(request, conversation, llm_model)

        request.history_index = cls._resolve_history_index(request, conversation)
        history_index = request.history_index

        replace_latest_variant = request.has_persisted_history_variant() or cls._latest_pair_is_empty_answer_failure(
            conversation, history_index
        )
        status = cls._resolve_turn_status(conversation, params.status, in_progress)
        workspace_service = AgentWorkspaceService()

        conversation.update_chat_history(
            ChatTurnData(
                user_query=request.text,
                user_query_raw=request.content_raw or html.escape(request.text or ""),
                assistant_id=assistant.id,
                assistant_response=params.assistant_response,
                thoughts=params.thoughts,
                history_index=history_index,
                file_names=request.file_names,
                time_elapsed=params.time_elapsed,
                input_tokens=params.tokens_usage.input_tokens,
                output_tokens=params.tokens_usage.output_tokens,
                cache_read_input_tokens=params.tokens_usage.cached_tokens,
                cache_creation_input_tokens=params.tokens_usage.cache_creation_tokens,
                money_spent=params.tokens_usage.money_spent,
                # The same object already carries the qualification that
                # `send_conversation_metric` below consults; the persisted turn must not be the
                # one place that drops it. An in-progress turn has run nothing yet: its zero is the
                # flagged placeholder, not a measured $0, until the completed turn replaces it.
                money_spent_pending=params.tokens_usage.money_spent_pending or in_progress,
                money_spent_unavailable=params.tokens_usage.money_spent_unavailable,
                request_id=params.request_id,
                history_key=params.history_key,
                user_message_received_at=params.user_message_received_at,
                a2ui_envelopes=params.a2ui_envelopes,
                # getattr: the request-side A2UI intake fields arrive with the
                # separate intake task; persistence stays additive until then.
                a2ui_action=getattr(request, "a2ui_action", None),
                a2ui_data_model=getattr(request, "a2ui_data_model", None),
                in_progress=in_progress,
                status=status,
                generated_file_names=cls._turn_generated_file_names(workspace_service, params),
                headroom=params.tokens_usage.headroom,
            ),
            project=assistant.project,
            replace_latest_variant=replace_latest_variant,
        )
        conversation.update_conversation_assistants(assistant.id)

        if should_create_conversation:
            conversation.save()
        elif not update_unless_fenced(conversation, params.request_id, in_progress=in_progress):
            return

        workspace_service.sync_uploaded_files(
            conversation_id=request.conversation_id,
            file_urls=request.file_names or [],
            user=user,
        )

        if not in_progress:
            cls._handle_turn_completion(
                params=params,
                conversation=conversation,
                llm_model=llm_model,
                status=status,
                schedule_naming=schedule_naming,
            )

        request.mark_history_variant_persisted()

    @classmethod
    def resolve_chat_import_source(cls, client_type: str | None, cli_header: str | None) -> str | None:
        if client_type:
            return _CLIENT_TYPE_TO_IMPORT_SOURCE.get(client_type) or ("claude_code" if cli_header else None)
        return "claude_code" if cli_header else None

    @classmethod
    def upsert_conversation_with_history(
        cls, conversation_id: str, request: UpsertHistoryRequest, user: User, import_source: str | None = None
    ) -> dict[str, Any]:
        """
        Upsert conversation with history (idempotent operation).

        Behavior:
        - If conversation doesn't exist: Create with custom ID and provided history
        - If conversation exists: Append only NEW messages (not already present)
        - Uses timestamp comparison to detect new messages

        This enables incremental updates for bulk history imports from any client.

        Args:
            conversation_id: The conversation ID to upsert
            request: UpsertHistoryRequest with assistant_id, folder, and history
            user: The authenticated user

        Returns:
            dict with keys:
            - conversation_id: str
            - new_messages: int (number of messages added)
            - total_messages: int (total messages in conversation)
            - created: bool (whether conversation was newly created)
        """
        # Sanitize messages (ensure message_raw is populated)
        cls._sanitize_message_raw_fields(request.history)

        # Find or create conversation
        conversation = Conversation.find_by_id(conversation_id)

        if conversation:
            _guard_finished(conversation)
            # UPDATE EXISTING - append only new messages
            new_messages = cls._append_new_messages(conversation, request.history, request.assistant_id)
            conversation.update()
            created = False
            logger.info(
                f"Updated existing conversation {conversation_id}: added {len(new_messages)} new messages, "
                f"total={len(conversation.history)}"
            )
        else:
            # CREATE NEW - with all history
            conversation = cls._create_conversation_with_history(
                conversation_id=conversation_id, user=user, request=request, import_source=import_source
            )
            conversation.save()
            new_messages = request.history
            created = True
            logger.info(f"Created new conversation {conversation_id} with {len(request.history)} messages")

        # Update metrics (DRY helper)
        cls._upsert_conversation_metrics(conversation_id, user, request.assistant_id, conversation)

        # Handle folder (DRY helper)
        if request.folder:
            cls._handle_conversation_folder(request.folder, user.id)

        # Write-once import_source: set only when the conversation has no existing value
        if import_source and conversation.import_source is None:
            conversation.import_source = import_source
            conversation.update()

        return {
            "conversation_id": conversation_id,
            "new_messages": len(new_messages),
            "total_messages": len(conversation.history),
            "created": created,
        }

    @classmethod
    def _sanitize_message_raw_fields(cls, messages: List[GeneratedMessage]) -> None:
        """
        Ensure message_raw is populated for all messages (required for UI rendering).

        Modifies messages in-place by adding HTML-escaped message_raw if missing.

        Args:
            messages: List of GeneratedMessage objects to sanitize
        """
        for msg in messages:
            if msg.message and not msg.message_raw:
                # Populate message_raw with HTML-escaped message for UI rendering
                msg.message_raw = html.escape(msg.message)

    @classmethod
    def _append_new_messages(
        cls, conversation: Conversation, new_history: List[GeneratedMessage], assistant_id: str
    ) -> List[GeneratedMessage]:
        """
        Merge or append messages to conversation history using full replacement strategy.

        Strategy:
        - If message with (history_index, role) exists: REPLACE entirely with new message
        - If message is new: APPEND

        This provides idempotency and simplicity - latest sync is source of truth.
        Benefits:
        - Simple: No complex field-by-field merge logic
        - Idempotent: Same request can be sent multiple times safely
        - Correct: Latest data always wins, no stale state

        Args:
            conversation: The existing conversation to update
            new_history: List of messages to merge/append
            assistant_id: The assistant ID to add to conversation.assistant_ids

        Returns:
            List of messages that were added or replaced
        """
        if not new_history:
            return []

        # Build index of existing messages by (history_index, role)
        existing_index = {}
        for idx, msg in enumerate(conversation.history):
            if msg.history_index is not None:
                key = (msg.history_index, msg.role)
                existing_index[key] = idx

        replaced_count = 0
        appended_count = 0

        for new_msg in new_history:
            if new_msg.history_index is None:
                # No history_index - always append (edge case, shouldn't happen normally)
                conversation.history.append(new_msg)
                appended_count += 1
                logger.warning(f"Message without history_index appended (role={new_msg.role})")
                continue

            key = (new_msg.history_index, new_msg.role)

            if key in existing_index:
                # REPLACE: Full message replacement (simple and atomic!)
                existing_idx = existing_index[key]
                conversation.history[existing_idx] = new_msg
                replaced_count += 1

                thought_count = len(new_msg.thoughts) if new_msg.thoughts else 0
                logger.debug(
                    f"Replaced message at history_index={new_msg.history_index}, role={new_msg.role} "
                    f"with {thought_count} thoughts"
                )
            else:
                # APPEND: New message
                conversation.history.append(new_msg)
                existing_index[key] = len(conversation.history) - 1
                appended_count += 1

                thought_count = len(new_msg.thoughts) if new_msg.thoughts else 0
                logger.debug(
                    f"Appended new message at history_index={new_msg.history_index}, role={new_msg.role} "
                    f"with {thought_count} thoughts"
                )

        # Update assistant_ids (avoid duplicates)
        if new_history:
            assistant_ids_set = set(conversation.assistant_ids or [])
            assistant_ids_set.add(assistant_id)
            conversation.assistant_ids = list(assistant_ids_set)

        logger.info(
            f"Conversation {conversation.id}: {appended_count} messages appended, "
            f"{replaced_count} messages replaced (total: {len(conversation.history)})"
        )

        return new_history  # Return all messages (both new and replaced)

    @classmethod
    def _create_conversation_with_history(
        cls, conversation_id: str, user: User, request: UpsertHistoryRequest, import_source: str | None = None
    ) -> Conversation:
        """
        Create a new conversation with provided history.

        Args:
            conversation_id: The conversation ID (custom ID from client)
            user: The authenticated user
            request: UpsertHistoryRequest with assistant_id, folder, and history

        Returns:
            New Conversation instance (not yet saved)
        """
        first_msg = (request.history[0].message or "") if request.history else ""
        conversation_name = cls._truncate_name(first_msg)
        return Conversation(
            id=conversation_id,
            conversation_id=conversation_id,
            user_id=user.id,
            user_name=getattr(user, 'name', None) or user.id,  # Fallback to user_id if name is None
            history=request.history,
            assistant_ids=[request.assistant_id],
            initial_assistant_id=request.assistant_id,
            folder=request.folder,
            import_source=import_source,
            conversation_name=conversation_name,
        )

    @classmethod
    def _upsert_conversation_metrics(
        cls, conversation_id: str, user: User, assistant_id: str, conversation: Conversation, project: str = None
    ) -> None:
        """
        Create or update conversation metrics (DRY helper).

        Args:
            conversation_id: The conversation ID
            user: The authenticated user
            assistant_id: The assistant ID
            conversation: The conversation instance with updated history
            project: Optional project name (for new metrics)
        """
        try:
            # Try to get existing metrics
            conversation_metrics = ConversationMetrics.get_by_conversation_id(conversation_id)
            conversation_metrics.calculate_metrics(conversation)
            conversation_metrics.save()
        except KeyError:
            # Create new metrics if they don't exist
            conversation_metrics = ConversationMetrics(
                conversation_id=conversation_id,
                user_id=user.id,
                user_name=getattr(user, 'name', None) or user.id,  # Fallback to user_id if name is None
                assistant_ids=[assistant_id],
                project=project or conversation.project,  # Use provided project or extract from conversation
            )
            conversation_metrics.calculate_metrics(conversation)
            conversation_metrics.save()

    @classmethod
    async def hydrate_conversation_metrics(
        cls, conversation: Conversation, metrics: ConversationMetrics
    ) -> ConversationMetrics:
        """The metrics row with every pending turn settled from the ledger where it can be.

        AD-28 rule 7: a turn written as pending hydrates by its own request id, never re-prices.
        Turns the ledger has settled are written back - onto the message and into the metrics row
        - and the row is recomputed from the conversation so the persisted total can never carry a
        settled turn it does not include. A turn the ledger cannot answer for, or one persisted
        before turns carried their request id, is *presented* as unavailable on the returned row
        and stored untouched: a transient ledger failure must not silence every later read.
        """
        if not metrics.money_spent_pending:
            return metrics

        outcomes, not_final_ledger_turns = await cls._settle_from_ledger(conversation)
        if any(hydrated.settled_now for _, hydrated in outcomes):
            metrics.calculate_metrics(conversation)
            metrics.save()
        cls._present_unavailable_turns(outcomes)
        if not_final_ledger_turns:
            provisional = await spend_service.usage_so_far(
                [request_id for message in not_final_ledger_turns for request_id in message.billed_request_ids()]
            )
            cls._present_provisional_turns(not_final_ledger_turns, provisional)
        # Recomputed in memory only: the presented figures and flags are for this response, not for the row.
        metrics.calculate_metrics(conversation)
        return metrics

    @classmethod
    async def settle_pending_turns(cls, conversation: Conversation) -> None:
        """Settle, in memory, the pending turns of `conversation` the ledger has final figures for; turns without a
        history reference are also written back. Nothing is presented and no metrics row is touched: the caller
        recomputes its row from `conversation` (the CodeMinion turn-end step, so the row keeps settled reference
        turns settled)."""
        await cls._settle_from_ledger(conversation)

    @classmethod
    async def _settle_from_ledger(
        cls, conversation: Conversation
    ) -> tuple[list[tuple[GeneratedMessage, Hydrated]], list[GeneratedMessage]]:
        """Settle the pending turns the ledger can answer for: onto the messages, and into the stored history for
        those without a `history_ref`. A reference entry persists reference fields only (its money comes from the
        ledger on every read), so writing it would store nothing and a read would lock the row for no write.
        Returns the hydration outcomes and the ledger turns not final yet."""
        pending = cls._pending_turns(conversation)
        ledger_turns = [message for message in pending if message.input_tokens is None]
        final_ledger_turns: list[GeneratedMessage] = []
        not_final_ledger_turns: list[GeneratedMessage] = []
        if ledger_turns:
            mark_read = await spend_service.copied_through()
            now = datetime.now(UTC)
            cls._warn_if_feed_row_stale(mark_read, now)
            for message in ledger_turns:
                bucket = final_ledger_turns if cls._is_final(message, mark_read, now) else not_final_ledger_turns
                bucket.append(message)
        final_ids = {id(message) for message in final_ledger_turns}
        to_settle = [message for message in pending if message.input_tokens is not None or id(message) in final_ids]

        outcomes = [(message, await cls._hydrate_turn(message)) for message in to_settle]
        settled, usage = cls._settle_turns(outcomes)
        if settled:
            cls._write_settled_turns(conversation.id, settled, usage)
        return outcomes, not_final_ledger_turns

    @staticmethod
    def _pending_turns(conversation: Conversation) -> list[GeneratedMessage]:
        """Pending turns the ledger may settle; one still generating is left to the upsert completing it,
        since a ledger answer now would settle a partial cost or write over the turn mid-generation.
        """
        return [
            message
            for message in conversation.history
            if isinstance(message, GeneratedMessage)
            and not message.in_progress
            and message.money_spent is not None
            and message.money_spent_pending
        ]

    @staticmethod
    def _is_final(message: GeneratedMessage, mark_read: MarkRead, now: datetime) -> bool:
        """Whether a turn saved with unset tokens has all its ledger rows copied, so settling it fixes the full sum.

        A present `feed` row decides alone: the turn is final once the uploader has run a settle margin past
        it and its watermark is within the lag of the turn; a stuck row never makes it final, however old.
        With no row the turn waits out the ingest allowance; a mark that could not be read settles nothing.
        A naive `date` is UTC.
        """
        if message.date is None:
            return True
        date = message.date if message.date.tzinfo is not None else message.date.replace(tzinfo=UTC)
        if mark_read.state == "present" and mark_read.mark is not None:
            margin = timedelta(seconds=config.SPEND_LEDGER_TURN_SETTLE_MARGIN_S)
            lag = timedelta(seconds=config.SPEND_LEDGER_TURN_WATERMARK_LAG_S)
            return mark_read.mark.updated_at >= date + margin and mark_read.mark.watermark >= date - lag
        if mark_read.state == "absent":
            return (now - date).total_seconds() >= config.SPEND_LEDGER_TURN_INGEST_ALLOWANCE_S
        return False

    @staticmethod
    def _warn_if_feed_row_stale(mark_read: MarkRead, now: datetime) -> None:
        if mark_read.state != "present" or mark_read.mark is None:
            return
        age_s = (now - mark_read.mark.updated_at).total_seconds()
        if age_s > 3 * config.SPEND_LEDGER_TURN_SETTLE_MARGIN_S:
            logger.warning(
                f"Spend uploader feed row is stale: updated_at={mark_read.mark.updated_at.isoformat()}, "
                f"{int(age_s)} s old; external agent turns stay provisional until it moves"
            )

    @staticmethod
    async def _hydrate_turn(message: GeneratedMessage) -> Hydrated:
        """The entry's money from the ledger; an entry billed for several turns (a CodeMinion entry's `turn_ids`)
        settles each turn id once and is the sum of them: settled when every id is, pending while one is."""
        pending = bool(message.money_spent_pending)
        unavailable = bool(message.money_spent_unavailable)
        request_ids = message.billed_request_ids()
        if len(request_ids) <= 1 or not pending or unavailable:
            return await hydrate_request_cost(
                request_id=message.request_id,
                money_spent=message.money_spent,
                pending=pending,
                unavailable=unavailable,
            )
        parts = [
            await hydrate_request_cost(request_id=request_id, money_spent=0.0, pending=True, unavailable=False)
            for request_id in request_ids
        ]
        return _summed_turns(parts, message.money_spent)

    @staticmethod
    def _settle_turns(
        outcomes: list[tuple[GeneratedMessage, Hydrated]],
    ) -> tuple[dict[str, float], dict[str, LedgerUsage]]:
        """Write the figures the ledger settled onto their turns; returns the money and the token sums by request id
        of the settled turns to store (none of a `history_ref` entry, which persists reference fields only).

        Tokens are filled only on a turn whose tokens are unset: a measured count is never overwritten.
        """
        settled = [(message, hydrated) for message, hydrated in outcomes if hydrated.settled_now]
        usage: dict[str, LedgerUsage] = {}
        for message, hydrated in settled:
            if hydrated.usage is not None and message.input_tokens is None:
                message.input_tokens = hydrated.usage.input_tokens
                message.output_tokens = hydrated.usage.output_tokens
                message.cache_read_input_tokens = hydrated.usage.cache_read_input_tokens
                message.cache_creation_input_tokens = hydrated.usage.cache_creation_input_tokens
                if message.history_ref is None:
                    usage[message.request_id] = hydrated.usage
            message.money_spent = hydrated.money_spent
            message.money_spent_pending = False
            message.money_spent_unavailable = False
        stored = {message.request_id: message.money_spent for message, _ in settled if message.history_ref is None}
        return stored, usage

    @staticmethod
    def _write_settled_turns(
        conversation_id: str, settled: Mapping[str, float], usage: Mapping[str, LedgerUsage] | None = None
    ) -> None:
        """Persist settled figures onto the stored history, re-read under a row lock.

        Saving the history loaded before the ledger read would overwrite a turn a chat request saved
        meanwhile. `update_date` is left alone: a read settling a cost is not usage, and bumping it would
        reorder the recency-sorted conversation list. Token sums go only onto a stored turn whose tokens
        are still unset.
        """
        usage = usage or {}
        with get_session() as session:
            history = session.exec(
                select(Conversation.history).where(Conversation.id == conversation_id).with_for_update()
            ).one_or_none()
            changed = False
            for message in history or []:
                if (
                    isinstance(message, GeneratedMessage)
                    and message.history_ref is None
                    and message.money_spent_pending
                    and not message.in_progress
                    and message.request_id in settled
                ):
                    if message.request_id in usage and message.input_tokens is None:
                        ledger_usage = usage[message.request_id]
                        message.input_tokens = ledger_usage.input_tokens
                        message.output_tokens = ledger_usage.output_tokens
                        message.cache_read_input_tokens = ledger_usage.cache_read_input_tokens
                        message.cache_creation_input_tokens = ledger_usage.cache_creation_input_tokens
                    message.money_spent = settled[message.request_id]
                    message.money_spent_pending = False
                    message.money_spent_unavailable = False
                    changed = True
            if changed:
                session.execute(
                    sa_update(Conversation).where(Conversation.id == conversation_id).values(history=history)
                )
            session.commit()

    @staticmethod
    def _present_unavailable_turns(outcomes: list[tuple[GeneratedMessage, Hydrated]]) -> None:
        """Flag, for this read only, the turns no figure is coming for."""
        for message, hydrated in outcomes:
            if not hydrated.settled_now and hydrated.unavailable:
                message.money_spent_pending = False
                message.money_spent_unavailable = True

    @staticmethod
    def _present_provisional_turns(not_final: list[GeneratedMessage], answers: Mapping[str, UsageSoFar]) -> None:
        """Show, for this read only, the ledger rows copied so far for turns the copy mark has not passed.

        The money stays pending: the figure may still grow. Nothing here is stored.
        """
        for message in not_final:
            answer = _summed_usage_so_far([answers.get(request_id) for request_id in message.billed_request_ids()])
            if answer is None or answer.state is UsageState.NO_ROWS:
                continue
            if answer.state is UsageState.UNAVAILABLE or answer.usage is None or answer.figure is None:
                message.money_spent_pending = False
                message.money_spent_unavailable = True
                continue
            message.money_spent = float(answer.figure)
            message.input_tokens = answer.usage.input_tokens
            message.output_tokens = answer.usage.output_tokens
            message.cache_read_input_tokens = answer.usage.cache_read_input_tokens
            message.cache_creation_input_tokens = answer.usage.cache_creation_input_tokens

    @classmethod
    def _handle_conversation_folder(cls, folder: str, user_id: str) -> None:
        """
        Create folder if needed, or touch timestamp if it exists (DRY helper).

        Args:
            folder: The folder name
            user_id: The user ID
        """
        existing_folder = ConversationFolder.get_by_folder(folder, user_id)

        if not existing_folder:
            # Create folder using model method
            ConversationFolder.create_folder(folder, user_id)
            logger.info(f"Created folder '{folder}' for user {user_id}")
        else:
            # Touch folder to update timestamp
            ConversationFolder.touch_folder(folder, user_id)

    @classmethod
    def _finish_loaded_conversation(cls, conversation: Conversation) -> ConversationFinishResponse:
        _guard_finished(conversation)
        now = datetime.now()
        with get_session() as session:
            result = session.execute(
                sa_update(Conversation)
                .where(Conversation.id == conversation.id, Conversation.finished_at.is_(None))
                .values(finished_at=now)
            )
            if result.rowcount == 0:
                if session.get(Conversation, conversation.id) is None:
                    _raise_conversation_not_found(conversation.id)
                _raise_conversation_finished(conversation.id)
            session.commit()
        conversation.finished_at = now
        return ConversationFinishResponse(
            conversation_id=conversation.id,
            finished_at=now,
        )

    @classmethod
    def finish_conversation(cls, conversation_id: str) -> ConversationFinishResponse:
        conversation = Conversation.find_by_id(conversation_id)
        if not conversation:
            _raise_conversation_not_found(conversation_id)
        return cls._finish_loaded_conversation(conversation)

    @classmethod
    def finish_conversations_bulk(cls, conversation_ids: list[str]) -> list[ConversationFinishResult]:
        with get_session() as session:
            rows = session.exec(
                select(Conversation.id, Conversation.finished_at).where(Conversation.id.in_(conversation_ids))
            ).all()

        found: dict[str, datetime | None] = {row.id: row.finished_at for row in rows}
        to_finish = list(dict.fromkeys(cid for cid in conversation_ids if cid in found and found[cid] is None))

        now = datetime.now()
        finished_ids: set[str] = set()
        if to_finish:
            with get_session() as session:
                result = session.execute(
                    sa_update(Conversation)
                    .where(Conversation.id.in_(to_finish), Conversation.finished_at.is_(None))
                    .values(finished_at=now)
                    .returning(Conversation.id)
                )
                finished_ids = set(result.scalars().all())
                session.commit()

        unmatched = [cid for cid in to_finish if cid not in finished_ids]
        raced: dict[str, datetime | None] = {}
        if unmatched:
            with get_session() as session:
                raced_rows = session.exec(
                    select(Conversation.id, Conversation.finished_at).where(Conversation.id.in_(unmatched))
                ).all()
                raced = {row.id: row.finished_at for row in raced_rows}

        results = []
        for cid in conversation_ids:
            if cid not in found:
                results.append(ConversationFinishResult(conversation_id=cid, already_finished=False, error="not_found"))
            elif found[cid] is not None:
                results.append(
                    ConversationFinishResult(
                        conversation_id=cid,
                        already_finished=True,
                        finished_at=found[cid],
                    )
                )
            elif cid in finished_ids:
                results.append(ConversationFinishResult(conversation_id=cid, already_finished=False, finished_at=now))
            elif cid not in raced:
                results.append(ConversationFinishResult(conversation_id=cid, already_finished=False, error="not_found"))
            else:
                results.append(
                    ConversationFinishResult(
                        conversation_id=cid,
                        already_finished=True,
                        finished_at=raced[cid],
                    )
                )
        return results

    @classmethod
    def add_feedback(cls, request: FeedbackRequest, user: User):
        user_mark = UserMark(
            mark=request.mark,
            comments=request.comments,
            date=datetime.now(),
            type=request.type,
            feedback_id=request.feedback_id,
        )
        conversation = Conversation.get_by_id(request.conversation_id)
        conversation_metrics = ConversationMetrics.get_by_conversation_id(request.conversation_id)

        # Create a new list to ensure SQLAlchemy detects the change
        history = copy.deepcopy(conversation.history)
        # Update the object in the list
        history_message = history[request.message_index]
        history_message.user_mark = user_mark

        # Force SQLAlchemy to detect the change by reassigning the entire list
        conversation.history = history

        conversation_metrics.calculate_metrics(conversation)

        # Send feedback metric for monitoring
        ConversationMonitoringService.send_feedback_metric(
            conversation_id=request.conversation_id,
            assistant_id=request.assistant_id,
            mark=request.mark,
            message_index=request.message_index,
            feedback_id=request.feedback_id,
            comments=request.comments,
            user=user,
            request_type=request.type,
            app_name=request.appName,
            repo_name=request.repoName,
            index_type=request.indexType,
        )

        # Update with refresh to ensure changes are committed
        conversation.update()
        conversation_metrics.update()

    @classmethod
    def remove_feedback(cls, request: FeedbackDeleteRequest, user: User):
        conversation = Conversation.get_by_id(request.conversation_id)
        conversation_metrics = ConversationMetrics.get_by_conversation_id(request.conversation_id)

        # Create a new list to ensure SQLAlchemy detects the change
        history = copy.deepcopy(conversation.history)

        # Update the object in the list
        if request.author == AuthorEnum.OPERATOR:
            history[request.message_index].operator_mark = None
        else:
            history[request.message_index].user_mark = None

        # Force SQLAlchemy to detect the change by reassigning the entire list
        conversation.history = history

        conversation_metrics.calculate_metrics(conversation)

        # Send metric for feedback deletion
        ConversationMonitoringService.send_feedback_delete_metric(
            conversation_id=request.conversation_id,
            feedback_id=request.feedback_id,
            message_index=request.message_index,
            assistant_id=request.assistant_id,
            user=user,
        )

        conversation.update()
        conversation_metrics.update()

    @classmethod
    def calculate_tokens(cls, text: str):
        encoding = get_encoding(LLMService.BASE_NAME_GPT_41_MINI)
        return len(encoding.encode(str(text)))

    @classmethod
    def create_conversation(
        cls,
        user: User,
        initial_assistant_id: str = None,
        folder: str = None,
        mcp_server_single_usage: bool = False,
        is_workflow_conversation: bool = False,
        name: str | None = None,
    ):
        conversation_id = str(uuid.uuid4())
        initial_image_settings = {"enable_image_generation": None, "image_generation_model": None}
        project = None

        if initial_assistant_id and not is_workflow_conversation:
            from codemie.rest_api.models.assistant import Assistant

            assistants = Assistant.get_by_ids(ids=[initial_assistant_id], user=user)
            assistant = assistants[0] if assistants else None
            initial_image_settings = cls._get_initial_image_generation_settings(assistant)
            # Capture project from assistant so chat can filter models by project (EPMCDME-14452)
            project = assistant.project if assistant else None

        conversation = Conversation(
            id=conversation_id,
            conversation_id=conversation_id,
            conversation_name=name or '',
            user_id=user.id,
            user_name=user.name,
            history=[],
            assistant_ids=[] if not initial_assistant_id else [initial_assistant_id],
            initial_assistant_id=initial_assistant_id,
            folder=folder,
            enable_image_generation=initial_image_settings["enable_image_generation"],
            image_generation_model=initial_image_settings["image_generation_model"],
            mcp_server_single_usage=mcp_server_single_usage,
            is_workflow_conversation=is_workflow_conversation,
            project=project,
        )
        conversation.save(refresh=True)

        # Create metrics using DRY helper
        cls._upsert_conversation_metrics(
            conversation_id=conversation_id,
            user=user,
            assistant_id=initial_assistant_id or '',
            conversation=conversation,
        )

        # Handle folder using DRY helper
        if folder:
            cls._handle_conversation_folder(folder, user.id)

        return conversation

    @classmethod
    def get_assistant_folders(cls, user: User) -> list[AssistantFolderListItem]:
        with get_session() as session:
            assistant_ids = list(
                session.exec(
                    select(Conversation.initial_assistant_id)
                    .where(
                        Conversation.user_id == user.id,
                        Conversation.initial_assistant_id.is_not(None),
                        Conversation.import_source.is_(None),
                        or_(
                            Conversation.is_workflow_conversation.is_(None),
                            Conversation.is_workflow_conversation.is_(False),
                        ),
                    )
                    .distinct()
                ).all()
            )

        if not assistant_ids:
            return []

        from codemie.rest_api.models.assistant import Assistant

        assistants = Assistant.get_by_ids(user=user, ids=assistant_ids)
        assistants_by_id = {assistant.id: assistant for assistant in assistants}
        return [
            AssistantFolderListItem(
                assistant_id=asst_id,
                name=assistants_by_id[asst_id].name,
                icon_url=assistants_by_id[asst_id].icon_url,
            )
            for asst_id in assistant_ids
            if asst_id in assistants_by_id
        ]

    @classmethod
    def user_conversation_ids(cls, user_id: str) -> list[str]:
        """The ids of every conversation of ``user_id``, read before a delete of all of them."""
        with get_session() as session:
            return list(session.exec(select(Conversation.id).where(Conversation.user_id == user_id)).all())

    @classmethod
    def delete_assistant_folder(
        cls,
        user: User,
        assistant_id: str,
        remove_conversations: bool,
    ) -> AssistantFolderDeleteResponse:
        return cls.delete_assistant_folder_rows(user, assistant_id, remove_conversations)[0]

    @classmethod
    def delete_assistant_folder_rows(
        cls,
        user: User,
        assistant_id: str,
        remove_conversations: bool,
    ) -> tuple[AssistantFolderDeleteResponse, list[str]]:
        """``delete_assistant_folder`` plus the row ids (``Conversation.id``) of the deleted chats, which the
        conversation delete hook takes; the response carries the business ids."""
        if not remove_conversations:
            return AssistantFolderDeleteResponse(deleted_conversation_ids=[], folder_deleted=False), []

        with get_session() as session:
            conversations_to_delete = list(
                session.exec(
                    select(Conversation.id, Conversation.conversation_id).where(
                        Conversation.user_id == user.id,
                        Conversation.initial_assistant_id == assistant_id,
                        or_(Conversation.folder.is_(None), Conversation.folder == ""),
                        Conversation.import_source.is_(None),
                        Conversation.pinned.is_not(True),
                        or_(
                            Conversation.is_workflow_conversation.is_(None),
                            Conversation.is_workflow_conversation.is_(False),
                        ),
                    )
                ).all()
            )
            conversation_ids = [row[0] for row in conversations_to_delete]
            conversation_business_ids = [row[1] for row in conversations_to_delete]

            if conversation_ids:
                from codemie.core.workflow_models.workflow_execution import WorkflowExecution

                WorkflowExecution.delete_by_conversation_ids(session, conversation_ids)
                session.exec(
                    delete(SharedConversation).where(SharedConversation.conversation_id.in_(conversation_business_ids))
                )
                session.exec(
                    delete(ConversationMetrics).where(
                        ConversationMetrics.conversation_id.in_(conversation_business_ids)
                    )
                )
                # Scoped by the PK, not conversation_id (which carries no unique constraint),
                # so this can only ever remove exactly the rows the SELECT above identified.
                session.exec(delete(Conversation).where(Conversation.id.in_(conversation_ids)))

            session.commit()

        response = AssistantFolderDeleteResponse(
            deleted_conversation_ids=conversation_business_ids,
            folder_deleted=bool(conversation_ids),
        )
        return response, conversation_ids

    @classmethod
    def build_new_conversation(
        cls,
        user: User,
        initial_assistant_id: str | None = None,
        is_workflow: bool = False,
        folder: str | None = None,
    ) -> "Conversation":
        """Build a new non-persisted conversation."""

        from codemie.rest_api.models.conversation import Conversation, AssistantDetails
        from codemie.rest_api.models.assistant import Assistant
        from codemie_tools.base.models import Tool
        from codemie.core.workflow_models import WorkflowConfig

        assistant_data: list[AssistantDetails] = []
        assistant_ids: list[str] = []
        initial_image_settings = {"enable_image_generation": None, "image_generation_model": None}
        project = None

        if initial_assistant_id:
            assistant_ids = [initial_assistant_id]
            if is_workflow:
                try:
                    workflow = WorkflowConfig.get_by_id(initial_assistant_id)
                    assistant_data = [
                        AssistantDetails(
                            assistant_id=workflow.id,
                            assistant_name=workflow.name,
                            assistant_icon=workflow.icon_url,
                            assistant_type=None,
                            context=None,
                            tools=None,
                            conversation_starters=workflow.conversation_starters or [],
                        )
                    ]
                    # For workflows, get project from workflow if available
                    project = getattr(workflow, "project", None)
                except KeyError:
                    raise ExtendedHTTPException(
                        code=404,
                        message=f"Workflow {initial_assistant_id} not found.",
                    )
            else:
                assistants = Assistant.get_by_ids(ids=[initial_assistant_id], user=user)
                if not assistants:
                    raise ExtendedHTTPException(
                        code=404,
                        message=f"Assistant {initial_assistant_id} not found.",
                    )
                assistant_data = [
                    AssistantDetails(
                        assistant_id=a.id,
                        assistant_type=a.type,
                        assistant_name=a.name,
                        assistant_icon=a.icon_url,
                        context=a.context,
                        conversation_starters=a.conversation_starters,
                        hide_tool_outputs=a.hide_tool_outputs,
                        tools=[
                            Tool(name=tool.name, label=tool.label) for toolkit in a.toolkits for tool in toolkit.tools
                        ],
                    )
                    for a in assistants
                ]
                assistant = assistants[0]
                initial_image_settings = cls._get_initial_image_generation_settings(assistant)
                # Capture project from assistant so chat can filter models by project (EPMCDME-14452)
                project = assistant.project

        return Conversation(
            id="new",
            conversation_id="new",
            conversation_name="",
            folder=folder,
            pinned=False,
            history=[],
            user_id=user.id,
            user_name=getattr(user, "name", None) or "",
            assistant_ids=assistant_ids,
            assistant_data=assistant_data,
            initial_assistant_id=initial_assistant_id,
            project=project,
            enable_image_generation=initial_image_settings["enable_image_generation"],
            image_generation_model=initial_image_settings["image_generation_model"],
            mcp_server_single_usage=False,
            is_workflow_conversation=bool(is_workflow),
            is_folder_migrated=False,
        )

    @classmethod
    def delete_conversation_folder(cls, user: User, folder: str, remove_conversations: bool = False) -> list[str]:
        """Delete the folder; return the row ids (``Conversation.id``) of the chats removed with it (for the hook)."""
        folder_conversations = (
            Conversation.get_all_by_fields(
                {
                    CATEGORY_FIELD_KEY: folder,
                    USER_FIELD_KEY: user.id,
                }
            )
            or []
        )

        removed_row_ids: list[str] = []
        if remove_conversations:
            for conversation in folder_conversations:
                Conversation.delete_by_id(conversation.id)
                SharedConversation.delete_by_conversation(conversation.id)
                removed_row_ids.append(conversation.id)
        else:
            for conversation in folder_conversations:
                conversation.folder = ""
                conversation.update(refresh=True)

        ConversationFolder.delete_by_folder(folder, user.id)
        return removed_row_ids

    @classmethod
    def update_conversation_folder(cls, user: User, folder: str, new_folder: str):
        """Rename a conversation folder."""
        # Rename in place rather than delete+recreate: a rename must not bump the folder's own
        # update_date (EPMCDME-15009 reopened AC) and must not lose the folder's id/date to a
        # transient delete if a later step in this method were to fail.
        existing_folder = ConversationFolder.get_by_folder(folder, user.id)
        if existing_folder:
            existing_folder.folder_name = new_folder
            existing_folder.update(touch_timestamp=False)
        else:
            ConversationFolder.create_folder(new_folder, user.id)

        # Update all conversations in the old folder
        folder_conversations = (
            Conversation.get_all_by_fields(
                {
                    CATEGORY_FIELD_KEY: folder,
                    USER_FIELD_KEY: user.id,
                }
            )
            or []
        )

        for conversation in folder_conversations:
            conversation.folder = new_folder
            # A folder rename is not usage for its member conversations either.
            conversation.update(refresh=True, touch_timestamp=False)

    @classmethod
    def move_conversations_to_folder(cls, user: User, conversation_ids: List[str], target_folder: str) -> int:
        """Atomically move user-owned, non-import conversations to an existing Custom Folder."""
        unique_ids = list(dict.fromkeys(conversation_id.strip() for conversation_id in conversation_ids))
        if not unique_ids or any(not conversation_id for conversation_id in unique_ids):
            raise ValueError("At least one valid conversation ID is required")
        if not target_folder.strip():
            raise ValueError("Target folder is required")

        with get_session() as session:
            folder_stmt = text("""
                SELECT id
                FROM conversation_folders
                WHERE user_id = :uid AND folder_name = :folder
                FOR UPDATE
            """).bindparams(uid=user.id, folder=target_folder)
            if session.exec(folder_stmt).first() is None:
                raise ValueError("Target folder does not exist")

            conversations_stmt = (
                text("""
                    SELECT conversation_id, import_source
                    FROM conversations
                    WHERE user_id = :uid AND conversation_id IN :conversation_ids
                    FOR UPDATE
                """)
                .bindparams(bindparam("conversation_ids", expanding=True))
                .bindparams(uid=user.id, conversation_ids=unique_ids)
            )
            conversations = list(session.exec(conversations_stmt).all())
            if len(conversations) != len(unique_ids):
                raise ValueError("One or more conversations were not found")
            if any(conversation.import_source is not None for conversation in conversations):
                raise ValueError("Imported conversations cannot be moved to Custom Folders")

            # A move is not usage and not folder activity (EPMCDME-15009 reopened AC): update
            # only `folder`, never `update_date` on the moved conversations or the target folder.
            update_stmt = (
                text("""
                    UPDATE conversations
                    SET folder = :folder
                    WHERE user_id = :uid AND conversation_id IN :conversation_ids
                """)
                .bindparams(bindparam("conversation_ids", expanding=True))
                .bindparams(uid=user.id, folder=target_folder, conversation_ids=unique_ids)
            )
            session.exec(update_stmt)
            session.commit()

        return len(unique_ids)

    @classmethod
    def update_conversation(cls, conversation: Conversation, request: UpdateConversationRequest):
        fields_set = request.model_fields_set

        if request.name:
            conversation.conversation_name = request.name
        if 'llm_model' in fields_set:
            llm_service.assert_model_selectable(request.llm_model, previous_model_name=conversation.llm_model)
            conversation.llm_model = request.llm_model
            conversation.legacy_ide_model_selection_pending = False
        if 'enable_image_generation' in fields_set:
            conversation.enable_image_generation = request.enable_image_generation
        if 'image_generation_model' in fields_set:
            if request.image_generation_model:
                llm_service.assert_model_selectable(
                    request.image_generation_model, previous_model_name=conversation.image_generation_model
                )
            conversation.image_generation_model = request.image_generation_model
        if request.pinned is not None:
            conversation.pinned = request.pinned
        if request.folder is not None:
            conversation.folder = request.folder
        if 'tool_call_policy' in fields_set:
            conversation.tool_call_policy = request.tool_call_policy
        if request.active_assistant_id and request.active_assistant_id in conversation.assistant_ids:
            # Make active_assistant_id to be the first in assistant_ids array
            assistant_ids = list(conversation.assistant_ids)
            assistant_ids.insert(0, assistant_ids.pop(assistant_ids.index(request.active_assistant_id)))
            conversation.assistant_ids = assistant_ids

        # None of the fields this method sets are "usage" (rename, pin/unpin, folder move,
        # model/tool-call-policy config) — real usage is recorded separately when a message is
        # sent/received. Do not bump update_date here, and do not touch the target folder's own
        # update_date on move: neither should reorder the sidebar's recency-based sort.
        conversation.update(touch_timestamp=False)

        return conversation

    @classmethod
    def remove_conversation_history_index(cls, conversation: Conversation, history_index: int):
        """Remove the exchange at `history_index` and renumber the later ones. A removed reference entry leaves its
        reference in `history_tombstones`, so the writer of its kind never puts it back."""
        _guard_finished(conversation)
        _tombstone(conversation, [m for m in conversation.history if m.history_index == history_index])
        conversation.history = [
            history_message
            for history_message in conversation.history
            if history_message.history_index is not history_index
        ]
        if not conversation.history:
            conversation.legacy_ide_model_selection_pending = False
        for history_message in conversation.history:
            current_index = history_message.history_index
            history_message.history_index = current_index if current_index < history_index else current_index - 1

        conversation.update_conversation_assistants()
        conversation.update()
        return conversation

    @classmethod
    def clear_conversation(cls, conversation_id: str) -> Conversation:
        """Clear a chat in ONE transaction: the clear participants of its kind, then the history itself.

        Lock order: what the participants lock (a session row, then executions), then the conversation row. The
        references of the removed reference entries become tombstones before the history is emptied. 404 when there is
        no such chat, 409 when it is finished.
        """
        with Session(Conversation.get_engine()) as db:
            conversation = db.exec(select(Conversation).where(Conversation.id == conversation_id)).first()
            if conversation is None:
                _raise_conversation_not_found(conversation_id)
            for participant in clear_participants.participants_for(conversation):
                participant.clear_in(db, conversation)
            conversation = db.exec(
                select(Conversation)
                .where(Conversation.id == conversation_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).one()
            _guard_finished(conversation)
            refs = [m.history_ref.model_dump() for m in conversation.history if m.history_ref is not None]
            if refs:
                Conversation.add_history_tombstones_in(db, conversation_id, refs)
            conversation.history = []
            conversation.legacy_ide_model_selection_pending = False
            conversation.update_conversation_assistants()
            conversation.update_date = datetime.now()
            db.add(conversation)
            mark(db, conversation_key(conversation_id))
            db.commit()
            db.refresh(conversation)
            return conversation

    @classmethod
    def clear_conversation_history(cls, conversation: Conversation):
        """``clear_conversation`` for a loaded chat; the loaded object shows the cleared state and is returned."""
        _guard_finished(conversation)
        cls.clear_conversation(conversation.id)
        conversation.history = []
        conversation.legacy_ide_model_selection_pending = False
        conversation.update_conversation_assistants()
        return conversation

    @classmethod
    def update_conversation_ai_message(
        cls, conversation: Conversation, history_index: int, request: UpdateAiMessageRequest
    ):
        _guard_finished(conversation)
        messages = [
            history_message
            for history_message in conversation.history
            if history_message.history_index == history_index
        ]
        if any(m.role == ChatRole.USER for m in messages):
            user_message = messages[request.message_index * 2]
            ai_message = messages[request.message_index * 2 + 1]
            if user_message and ai_message:
                new_user_message = copy.deepcopy(user_message)
                new_ai_message = copy.deepcopy(ai_message)
                new_ai_message.message = request.message

                conversation.history.append(new_user_message)
                conversation.history.append(new_ai_message)
        elif messages:
            ai_message = messages[request.message_index]
            if ai_message:
                new_ai_message = copy.deepcopy(ai_message)
                new_ai_message.message = request.message
                conversation.history.append(new_ai_message)

        conversation.update()
        return conversation

    @classmethod
    def recognize_speech(
        cls,
        file: BinaryIO,
        user: User | None = None,
        model: str | None = None,
        language: str | None = None,
        forward_headers: Mapping[str, str] | None = None,
        conversation_id: str | None = None,
    ) -> 'SttResult':
        from codemie.service.stt_service import stt_service

        return stt_service.transcribe(
            file,
            user=user,
            model_name=model,
            language=language,
            forward_headers=forward_headers,
            conversation_id=conversation_id,
        )

    @classmethod
    def get_conversation_metrics_with_filters(
        cls,
        user_name: str | None = None,
        assistant_ids: List[str] | None = None,
        project: str | None = None,
        since_date: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> ConversationMetricsResult:
        """
        Query conversation metrics with platform analytics filters.

        Args:
            user_name: Filter by user name (case-insensitive)
            assistant_ids: Filter by assistant IDs (conversations with ANY of these assistants)
            project: Filter by project name
            since_date: Filter by creation date (>=)
            limit: Max results
            offset: Pagination offset

        Returns:
            ConversationMetricsResult with total count and list of metrics with assistant IDs
        """
        filters = []

        if user_name:
            filters.append(func.lower(ConversationMetrics.user_name) == user_name.lower())

        if project:
            filters.append(ConversationMetrics.project == project)

        if since_date:
            filters.append(ConversationMetrics.update_date >= since_date)

        with get_session() as session:
            # Build join query to get assistant_ids from Conversation
            join_stmt = select(ConversationMetrics, Conversation.assistant_ids).join(
                Conversation, ConversationMetrics.conversation_id == Conversation.conversation_id
            )

            # Add assistant_ids filter if specified
            if assistant_ids:
                assistant_filters = [func.jsonb_exists(Conversation.assistant_ids, aid) for aid in assistant_ids]
                filters.append(or_(*assistant_filters))

            # Apply filters
            if filters:
                join_stmt = join_stmt.where(and_(*filters))

            # Count query
            count_stmt = select(func.count(func.distinct(ConversationMetrics.id)))
            count_stmt = count_stmt.select_from(ConversationMetrics).join(
                Conversation, ConversationMetrics.conversation_id == Conversation.conversation_id
            )
            if filters:
                count_stmt = count_stmt.where(and_(*filters))
            total_count = session.exec(count_stmt).one()

            # Data query with pagination
            join_stmt = join_stmt.offset(offset).limit(limit).order_by(ConversationMetrics.update_date.desc())
            results = session.exec(join_stmt).all()

        # Transform results to structured objects
        metrics_with_assistants = [
            ConversationMetricsWithAssistants(metric=metric, assistant_ids=assistant_ids or [])
            for metric, assistant_ids in results
        ]

        return ConversationMetricsResult(total_count=total_count, metrics_with_assistants=metrics_with_assistants)

    @classmethod
    def get_raw_conversations_with_filters(
        cls,
        user_name: str | None = None,
        assistant_ids: List[str] | None = None,
        project: str | None = None,
        since_date: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, List[Conversation]]:
        """
        Query raw conversations with platform analytics filters.

        Args:
            user_name: Filter by user name (case-insensitive)
            assistant_ids: Filter by assistant IDs (conversations with ANY of these assistants)
            project: Filter by project name
            since_date: Filter by creation date (>=)
            limit: Max results
            offset: Pagination offset

        Returns:
            Tuple of (total_count, conversations_list)
        """
        filters = []

        if user_name:
            filters.append(func.lower(Conversation.user_name) == user_name.lower())

        if assistant_ids:
            # Filter conversations that have ANY of the specified assistant IDs
            assistant_filters = [func.jsonb_exists(Conversation.assistant_ids, aid) for aid in assistant_ids]
            filters.append(or_(*assistant_filters))

        if project:
            filters.append(Conversation.project == project)

        if since_date:
            filters.append(Conversation.update_date >= since_date)

        with get_session() as session:
            # Count query
            count_stmt = select(func.count(Conversation.id))
            if filters:
                count_stmt = count_stmt.where(and_(*filters))
            total_count = session.exec(count_stmt).one()

            # Data query with pagination
            stmt = select(Conversation)
            if filters:
                stmt = stmt.where(and_(*filters))
            stmt = stmt.order_by(Conversation.update_date.desc())
            stmt = stmt.offset(offset).limit(limit)
            conversations = session.exec(stmt).all()

        return total_count, list(conversations)

    @classmethod
    def get_spending_analytics(
        cls,
        assistant_id: str | None = None,
        project: str | None = None,
        since_date: datetime | None = None,
        include_breakdown: bool = False,
        *,
        user_term: UserTerm | None = None,
        period: TimeRange | None = None,
        project_owners: tuple[str, ...] = (),
    ) -> SpendingAnalyticsResult:
        """
        Aggregate conversation activity, and read each assistant's money from the spend port.

        Data sources:
        ConversationMetrics: Token counts and conversation counts.
        SpendLedger (via `spend_service`): every money figure, per assistant.

        Args:
            assistant_id: Filter by assistant ID
            project: Filter by project name
            since_date: Filter by creation date (>=) - the activity half only
            include_breakdown: Include detailed breakdown by assistants
            user_term: The person every figure names, already resolved to the canonical id and alias
                set. Resolved once by the caller and passed through unchanged, so the activity and the
                money on one response name the same person; `None` means unconstrained.
            period: The window every money figure covers. `None` is the whole of *do not ask the
                port* - no window it can read - and every figure is then
                absent rather than zero.
            project_owners: The `users.id`s owning `project` when it is a personal project: the port can
                match its money only through them (`ComposedScope.project_owners`).

        Returns:
            SpendingAnalyticsResult with conversation activity and per-assistant spend
        """
        # Step 1: Get ConversationMetrics data (tokens, conversations) - no money lives here.
        metrics_data = cls._get_conversation_metrics_data(
            user_id=user_term.user_id if user_term else None,
            assistant_id=assistant_id,
            project=project,
            since_date=since_date,
        )

        # Step 2: Build assistant breakdown if requested
        spending_breakdown = []
        if include_breakdown:
            spending_breakdown = cls._get_assistant_spending_breakdown(
                assistant_id=assistant_id,
                project=project,
                since_date=since_date,
                user_term=user_term,
                period=period,
                project_owners=project_owners,
            )

        return SpendingAnalyticsResult(
            total_input_tokens=metrics_data['total_input_tokens'],
            total_output_tokens=metrics_data['total_output_tokens'],
            total_conversations=metrics_data['total_conversations'],
            spending_breakdown=spending_breakdown,
        )

    @classmethod
    def _get_conversation_metrics_data(
        cls,
        user_id: str | None = None,
        assistant_id: str | None = None,
        project: str | None = None,
        since_date: datetime | None = None,
    ) -> dict:
        """
        Get aggregated activity data from ConversationMetrics.

        **No money.** `ConversationMetrics.total_money_spent` is a persisted copy of a figure whose
        source of truth is the spend port, and summing copies here is the second route to one number
        this refactor removes. The caller reads the money it needs from `spend_service`.

        **Keyed on `users.id`, never on the stored display name.** The money beside these counts is
        read for one resolved person; a display-name match would count a different population - none
        at all for a username or an email, and everybody sharing the name for a display name.

        Returns:
            Dict with keys: total_input_tokens, total_output_tokens, total_conversations
        """
        filters = []

        if user_id:
            filters.append(ConversationMetrics.user_id == user_id)

        if project:
            filters.append(ConversationMetrics.project == project)

        if since_date:
            filters.append(ConversationMetrics.update_date >= since_date)

        # Join with Conversation if filtering by assistant_id
        needs_join = assistant_id is not None

        with get_session() as session:
            total_stmt = select(
                func.sum(ConversationMetrics.total_input_tokens).label('total_input'),
                func.sum(ConversationMetrics.total_output_tokens).label('total_output'),
                func.count(func.distinct(ConversationMetrics.conversation_id)).label('total_conversations'),
            )

            if needs_join:
                total_stmt = total_stmt.select_from(ConversationMetrics).join(
                    Conversation, ConversationMetrics.conversation_id == Conversation.conversation_id
                )
                filters.append(func.jsonb_exists(Conversation.assistant_ids, assistant_id))

            if filters:
                total_stmt = total_stmt.where(and_(*filters))

            result = session.exec(total_stmt).one()

        return {
            'total_input_tokens': int(result.total_input or 0),
            'total_output_tokens': int(result.total_output or 0),
            'total_conversations': int(result.total_conversations or 0),
        }

    @classmethod
    def _get_assistant_spending_breakdown(
        cls,
        assistant_id: str | None = None,
        project: str | None = None,
        since_date: datetime | None = None,
        *,
        user_term: UserTerm | None = None,
        period: TimeRange | None = None,
        project_owners: tuple[str, ...] = (),
    ) -> List[SpendingGroupBreakdown]:
        """
        Get spending breakdown by assistant.

        Activity (tokens, conversation counts) is aggregated from ConversationMetrics, grouping by
        assistant IDs. Since assistant_ids is a JSONB array in Conversation, we fetch the data and
        aggregate in Python to avoid raw SQL. **Money is not aggregated here at all**: each assistant's
        figure is one spend-port read carrying this report's whole scope.

        Note: To prevent memory issues, this method limits results to 10,000 conversations.
        For larger datasets, use additional filters (date range, project, user).

        Returns:
            List of assistant spending breakdowns
        """
        from collections import defaultdict

        # Build filters for query
        filters = []

        if user_term:
            # The person each row's money is read for, by id - see `_get_conversation_metrics_data`.
            filters.append(ConversationMetrics.user_id == user_term.user_id)

        if project:
            filters.append(ConversationMetrics.project == project)

        if since_date:
            filters.append(ConversationMetrics.update_date >= since_date)

        # Query ConversationMetrics with Conversation to get assistant_ids
        # Limit to 10K records to prevent memory issues
        max_records = 10000
        with get_session() as session:
            stmt = select(ConversationMetrics, Conversation.assistant_ids).join(
                Conversation, ConversationMetrics.conversation_id == Conversation.conversation_id
            )

            # Add assistant_id filter if specified
            if assistant_id:
                filters.append(func.jsonb_exists(Conversation.assistant_ids, assistant_id))

            if filters:
                stmt = stmt.where(and_(*filters))

            # Add limit and ordering
            stmt = stmt.order_by(ConversationMetrics.update_date.desc()).limit(max_records)

            results = session.exec(stmt).all()

        # Aggregate *activity* by assistant in Python. No money key: a per-assistant sum of
        # `ConversationMetrics.total_money_spent` is a second route to a figure the port owns.
        assistant_data = defaultdict(
            lambda: {
                "input_tokens": 0,
                "output_tokens": 0,
                "conversation_ids": set(),
            }
        )

        for metric, assistant_ids in results:
            # Distribute metrics across all assistants in the conversation
            for aid in assistant_ids or []:
                assistant_data[aid]["input_tokens"] += metric.total_input_tokens or 0
                assistant_data[aid]["output_tokens"] += metric.total_output_tokens or 0
                assistant_data[aid]["conversation_ids"].add(metric.conversation_id)

        # Batch fetch all assistant names to avoid N+1 queries
        assistant_names = cls._batch_fetch_assistant_names(list(assistant_data.keys()))

        assistant_ids_in_order = list(assistant_data.keys())
        spend = _spend_per_dimension_value(
            SpendDimension.ASSISTANT,
            assistant_ids_in_order,
            user_term=user_term,
            project=project,
            period=period,
            project_owners=project_owners,
        )

        breakdown = [
            cls._create_assistant_spending_breakdown(
                assistant_id=assistant_id_str,
                assistant_name=assistant_names.get(assistant_id_str, assistant_id_str),
                spend=rendered,
                input_tokens=assistant_data[assistant_id_str]["input_tokens"],
                output_tokens=assistant_data[assistant_id_str]["output_tokens"],
                conversation_count=len(assistant_data[assistant_id_str]["conversation_ids"]),
            )
            for assistant_id_str, rendered in zip(assistant_ids_in_order, spend, strict=True)
        ]

        # Ordered by the port figure, descending. An absent figure sorts **last** rather than as a
        # zero: the first key separates the two outright, so no row nobody has a figure for is
        # ranked among the figures.
        breakdown.sort(key=lambda row: (row.money_spent is not None, row.money_spent or 0.0), reverse=True)

        return breakdown

    @classmethod
    def _batch_fetch_assistant_names(cls, assistant_ids: List[str]) -> dict[str, str]:
        """
        Batch fetch assistant names for multiple assistant IDs.

        Args:
            assistant_ids: List of assistant IDs to fetch

        Returns:
            Dictionary mapping assistant_id -> assistant_name
        """
        from codemie.rest_api.models.assistant import Assistant

        if not assistant_ids:
            return {}

        try:
            # Fetch all assistants in one query without permission checks
            # Permission validation is already done at the tool level
            assistants = Assistant.get_by_ids_no_permission_check(assistant_ids)
            return {assistant.id: assistant.name for assistant in (assistants or [])}
        except Exception as e:
            logger.warning(f"Failed to batch fetch assistant names: {e}")
            return {}

    @classmethod
    def _create_assistant_spending_breakdown(  # noqa: PLR0913 - explicit collaborators and keyword options, no natural parameter object
        cls,
        assistant_id: str,
        assistant_name: str,
        spend: RenderedSpend,
        input_tokens: int,
        output_tokens: int,
        conversation_count: int,
    ) -> SpendingGroupBreakdown:
        """
        Create SpendingGroupBreakdown for an assistant.

        Args:
            assistant_id: The assistant ID
            assistant_name: The assistant name (pre-fetched)
            spend: This assistant's spend-port figure and the two annotations that qualify it. The
                figure and its annotation are written in the same pass so a short total cannot reach
                a reader looking like a whole one.
            input_tokens: Total input tokens
            output_tokens: Total output tokens
            conversation_count: Number of conversations

        Returns:
            SpendingGroupBreakdown instance
        """
        return SpendingGroupBreakdown(
            dimension_type="assistant",
            dimension_id=assistant_id,
            dimension_name=assistant_name,
            money_spent=spend.figure,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            conversation_count=conversation_count,
            workflow_execution_count=None,
            average_cost_per_item=_average_cost(spend.figure, conversation_count),
            **spend_fields(spend),
        )

    @classmethod
    def get_conversation_analytics_with_metrics(
        cls,
        user_name: str | None = None,
        project: str | None = None,
        since_date: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, List[tuple]]:
        """
        Query conversation analytics with joined metrics data.

        Fetches conversation analytics with filters and batch-joins metrics data
        for comprehensive conversation analysis including both qualitative insights
        and quantitative measurements.

        Args:
            user_name: Filter by user name (case-insensitive)
            project: Filter by project name
            since_date: Filter by last analysis date (>=)
            limit: Max results
            offset: Pagination offset

        Returns:
            Tuple of (total_count, list of (ConversationAnalytics, ConversationMetrics or None))
        """
        from codemie.rest_api.models.conversation_analysis import ConversationAnalytics
        from sqlmodel import select, and_, func

        # Build filters for analytics query
        filters = []

        if user_name:
            filters.append(func.lower(ConversationAnalytics.user_name) == user_name.lower())

        if project:
            filters.append(ConversationAnalytics.project == project)

        if since_date:
            filters.append(ConversationAnalytics.last_analysis_date >= since_date)

        with get_session() as session:
            # Count query
            count_stmt = select(func.count(ConversationAnalytics.id))
            if filters:
                count_stmt = count_stmt.where(and_(*filters))
            total_count = session.exec(count_stmt).one()

            # Data query with pagination
            analytics_stmt = select(ConversationAnalytics)
            if filters:
                analytics_stmt = analytics_stmt.where(and_(*filters))
            analytics_stmt = (
                analytics_stmt.order_by(ConversationAnalytics.last_analysis_date.desc()).offset(offset).limit(limit)
            )
            analytics_results = session.exec(analytics_stmt).all()

            # Extract conversation IDs for batch metrics fetch
            conversation_ids = [a.conversation_id for a in analytics_results]

            # Batch fetch metrics by conversation IDs
            metrics_map = {}
            if conversation_ids:
                metrics_stmt = select(ConversationMetrics).where(
                    ConversationMetrics.conversation_id.in_(conversation_ids)
                )
                metrics_results = session.exec(metrics_stmt).all()
                metrics_map = {m.conversation_id: m for m in metrics_results}

        # Combine analytics with metrics (maintaining order)
        combined_results = [(analytics, metrics_map.get(analytics.conversation_id)) for analytics in analytics_results]

        return total_count, combined_results

    # ========== Pagination Helpers ==========
    @classmethod
    def get_user_conversations_paginated(
        cls,
        user_id: str,
        page: int,
        per_page: int,
        is_finished: bool | None = None,
    ) -> List[ConversationListItem]:
        """DB-level paginated list of user conversations.

        Selects only the scalar columns required for ConversationListItem — the history
        column is never loaded, avoiding expensive TOAST reads for large conversations.
        Timestamp bounds are computed only when CONVERSATION_HISTORY_STATS_ENABLED is True.
        """
        offset = page * per_page

        if config.CONVERSATION_HISTORY_STATS_ENABLED:
            timestamp_sql = """
                (SELECT MIN((elem->>'date')::timestamptz)
                 FROM jsonb_array_elements(COALESCE(history, '[]'::jsonb)) AS elem
                 WHERE NULLIF(TRIM(elem->>'date'), '') IS NOT NULL) AS very_first_msg_at,
                (SELECT MAX((elem->>'date')::timestamptz)
                 FROM jsonb_array_elements(COALESCE(history, '[]'::jsonb)) AS elem
                 WHERE NULLIF(TRIM(elem->>'date'), '') IS NOT NULL) AS very_last_msg_at
            """
        else:
            timestamp_sql = "NULL AS very_first_msg_at, NULL AS very_last_msg_at"

        if is_finished is None:
            is_finished_clause = ""
        elif is_finished:
            is_finished_clause = " AND c.finished_at IS NOT NULL"
        else:
            is_finished_clause = " AND c.finished_at IS NULL"

        with get_session() as session:
            stmt = text(f"""
                SELECT
                    c.conversation_id,
                    c.conversation_name,
                    c.folder,
                    c.assistant_ids,
                    c.initial_assistant_id,
                    c.pinned,
                    c.date,
                    c.update_date,
                    c.is_workflow_conversation,
                    c.finished_at,
                    a.icon_url AS assistant_icon,
                    ARRAY(
                        SELECT linked_assistant.name
                        FROM jsonb_array_elements_text(COALESCE(c.assistant_ids, '[]'::jsonb))
                            AS linked_assistant_id(id)
                        JOIN assistants linked_assistant ON linked_assistant.id = linked_assistant_id.id
                        ORDER BY linked_assistant.name
                    ) AS assistant_names,
                    c.import_source,
                    {timestamp_sql}
                FROM conversations c
                LEFT JOIN assistants a ON a.id = c.initial_assistant_id
                WHERE c.user_id = :uid{is_finished_clause}
                ORDER BY COALESCE(c.update_date, c.date) DESC NULLS LAST, c.conversation_id DESC
                OFFSET :off LIMIT :lim
            """).bindparams(uid=user_id, off=offset, lim=per_page)
            rows = list(session.exec(stmt).all())

        result = []
        for row in rows:
            is_workflow = row.is_workflow_conversation or False
            result.append(
                ConversationListItem(
                    id=row.conversation_id,
                    name=row.conversation_name or None,
                    folder=row.folder,
                    assistant_ids=row.assistant_ids,
                    initial_assistant_id=row.initial_assistant_id,
                    pinned=row.pinned,
                    date=row.update_date or row.date,
                    update_date=row.update_date,
                    is_workflow=is_workflow,
                    workflow_id=row.initial_assistant_id if is_workflow else None,
                    conversation_id=row.conversation_id if is_workflow else None,
                    very_first_msg_at=row.very_first_msg_at,
                    very_last_msg_at=row.very_last_msg_at,
                    assistant_icon=row.assistant_icon,
                    assistant_names=row.assistant_names,
                    import_source=row.import_source,
                    finished_at=row.finished_at,
                )
            )
        return result

    @classmethod
    def get_conversation_history_slice(
        cls,
        conversation_id: str,
        page: int,
        per_page: int,
        sort_order: SortOrder | None = None,
    ) -> tuple[Conversation | None, int, datetime | None, datetime | None]:
        """
        Retrieves a DB-level paginated and optionally sorted slice of conversation history.

        Returns:
            tuple: (Conversation instance with sliced history or None, total message count,
            first message timestamp, last message timestamp).
        """
        offset = page * per_page
        # Inside a live read (``history_materializer.bounded``) the entries whose input lies beyond the cursor belong to
        # the stream: they are left out before the rows are counted and sliced, so they take no slot of the page.
        bounds = {kind: int(position) for kind, position in current_bounds().items()}
        bound_params = {"bounds_json": json.dumps(bounds)} if bounds else {}
        meta_sql = _BOUNDED_META_SQL if bounds else _UNBOUNDED_META_SQL
        slice_table = _BOUNDED_SLICE_SQL if bounds else _UNBOUNDED_SLICE_SQL
        slice_sql = slice_table.get(sort_order, slice_table[None])

        with get_session() as session:
            # Retrieve metadata, total count, and true chronological boundary timestamps in one query.
            # MIN/MAX subqueries scan the JSONB array for true first/last by date value,
            # matching the semantics of the Python get_timestamp_bounds() used in other paths.
            meta_stmt = text(meta_sql).bindparams(cid=conversation_id, **bound_params)
            meta_row = session.exec(meta_stmt).first()

            if not meta_row:
                return None, 0, None, None

            # Execute DB-level pagination.
            # CROSS JOIN LATERAL unpacks only the necessary slice via LIMIT and OFFSET.
            slice_stmt = text(slice_sql).bindparams(cid=conversation_id, off=offset, lim=per_page, **bound_params)
            rows = session.exec(slice_stmt).all()

        raw_messages = [row[0] if hasattr(row, "__getitem__") else row for row in rows]
        messages = [GeneratedMessage.model_validate(m) for m in raw_messages]

        # Exclude synthetic aggregation columns before model instantiation.
        conv_kwargs = {
            k: v
            for k, v in meta_row._mapping.items()
            if k not in ('total_count', 'very_first_msg_at', 'very_last_msg_at')
        }

        conversation = Conversation(**conv_kwargs, history=messages)
        conversation.history = materialize(messages, conversation)

        return (
            conversation,
            meta_row.total_count,
            meta_row.very_first_msg_at,
            meta_row.very_last_msg_at,
        )

    @staticmethod
    def search_conversations(user: User, query: str, limit: int = 20) -> ConversationSearchResponse:
        """
        Search visible assistants plus conversations and folders by name for a specific user.

        Args:
            user: Authenticated user used for ownership and assistant visibility filters
            query: Search string (case-insensitive partial match)
            limit: Max results to return per entity type

        Returns:
            ConversationSearchResponse with typed assistant, chat, and folder results
        """
        # Search chats
        chat_results = Conversation.search_by_name_and_user(
            user_id=user.id,
            query=query,
            limit=limit,
        )

        # Search folders
        folder_results = ConversationFolder.search_by_name_and_user(
            user_id=user.id,
            query=query,
            limit=limit,
        )

        assistant_results = AssistantRepository().query(
            user=user,
            scope=AssistantScope.VISIBLE_TO_USER,
            filters={'search': query},
            page=0,
            per_page=limit,
            minimal_response=True,
        )['data']

        combined = []

        for assistant in assistant_results:
            combined.append(
                SearchResultItem(
                    id=assistant.id,
                    name=assistant.name,
                    type='assistant',
                    icon_url=assistant.icon_url,
                )
            )

        for chat in chat_results:
            combined.append(
                SearchResultItem(
                    id=chat.id,
                    name=chat.name or '',
                    updated_at=chat.date,
                    type='chat',
                    folder=chat.folder or None,
                    finished_at=chat.finished_at,
                )
            )

        for folder in folder_results:
            combined.append(
                SearchResultItem(
                    id=folder.id,
                    name=folder.folder_name,
                    updated_at=folder.update_date or folder.date,
                    type='folder',
                )
            )

        return ConversationSearchResponse(items=combined)
