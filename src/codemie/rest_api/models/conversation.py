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

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, ClassVar, List, Literal, Optional

from codemie_tools.base.models import Tool
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

from codemie.chains.base import Thought
from codemie.clients.postgres import get_session
from codemie.configs import config, logger
from codemie.core.ability import Owned, Action
from codemie.core.db_utils import escape_like_wildcards
from codemie.core.empty_answer import is_empty_answer_failure
from codemie.core.exceptions import ValidationException
from codemie.core.headroom_savings import HeadroomSavings
from codemie.core.models import CodeIndexType, ChatMessage, ChatRole, ConfiguredModel, ToolCallPolicy
from codemie.core.run_attributes import CONVERSATION_RUN_ATTRIBUTES_RESPONSE_DESC
from codemie.core.routing_info import RoutingInfo
from codemie.rest_api.models.assistant import Context, AssistantType
from codemie.rest_api.models.base import (
    BaseModelWithSQLSupport,
    PaginationData,
    PydanticListType,
    _remove_null_bytes,
    PydanticType,
    ConversationStatus,
)
from codemie.rest_api.models.conversation_feed import ConversationState, DecisionFeedItem
from codemie.rest_api.models.feedback import MarkEnum
from codemie.rest_api.security.user import User
from sqlmodel import Field as SQLField, Session, delete, select, Column, text
from sqlalchemy import BigInteger, Boolean, bindparam, func, String, update as sa_update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Dialect
from sqlalchemy.ext.mutable import MutableList
from enum import StrEnum


@dataclass
class ChatTurnData:
    """Per-turn payload for persisting one chat exchange (user + assistant messages).

    Bundles the fields that always travel together from upsert down to message
    construction, so the persistence methods stay well under the parameter limit.
    """

    user_query: str
    user_query_raw: str
    assistant_id: str
    assistant_response: str
    thoughts: List[Thought]
    history_index: int
    time_elapsed: float
    #: None on a pending turn means the ledger fills it by request_id.
    input_tokens: int | None
    output_tokens: int | None
    file_names: list[str]
    money_spent: float
    #: The two flags travel with the figure, spelled exactly as on `TokensUsage` (their producer)
    #: and on `GeneratedMessage` (their consumer). Both default False so a caller that never sets
    #: them keeps meaning "settled", unchanged.
    money_spent_pending: bool = False
    money_spent_unavailable: bool = False
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    #: The request this turn ran under - the key a pending `money_spent` is settled by later
    #: (AD-28 rule 7), and the same uuid the LLM calls carried to the ledger as `codemie_request_id`.
    request_id: Optional[str] = None
    #: The GET key of the entry this turn saves over when it is not `request_id`: a resumed turn's paused entry.
    history_key: str | None = None
    user_message_received_at: datetime | None = None
    a2ui_envelopes: Optional[list[dict]] = None
    a2ui_action: Optional[dict] = None
    a2ui_data_model: Optional[dict] = None
    in_progress: bool = False
    status: ConversationStatus = ConversationStatus.SUCCESS
    #: Encoded tokens of the files published during this turn (the assistant message's `file_names`;
    #: the user's `file_names` are the uploads).
    generated_file_names: list[str] = field(default_factory=list)
    headroom: HeadroomSavings | None = None


@dataclass(frozen=True)
class MoneySpentTotal:
    """A conversation's money figure together with whether that figure is the whole of it.

    `total` is `None` when the conversation measured nothing - AD-23: an absent figure is never a
    zero. The two flags are spelled exactly as on `TokensUsage` and `GeneratedMessage`, their
    producer and their carrier, and are the union of the per-turn flags: one pending turn makes the
    whole total a subtotal even when every other turn settled. A reader renders `pending` first
    (`ChatHeader.formatMoneySpentSuffix`, `index_service`), because "a figure is coming" is the
    claim a later read can honour and "no figure is coming" is the one it cannot.
    """

    total: Optional[float]
    pending: bool
    unavailable: bool


@dataclass
class SettledMoney:
    """The settled subtotals seen so far, and whether their sum is a total or only part of one.

    One accumulator for `Conversation.get_money_spent` and its workflow twin in the assistant router,
    so the rule that keeps two zeros apart is written once. A **measured** zero - a turn or execution
    that really cost nothing, both flags false - is a figure and is summed like any other. A
    **flagged** zero is what `RequestSummary.calculate` writes when no run has settled yet, which on
    the LiteLLM streaming path is the normal case for every turn: an absence wearing a number, which
    `money_spent is not None` cannot tell from the first - only the flag beside it can. A sum made
    only of flagged zeros has measured nothing and is no figure at all, never `$0.00` (AD-23).
    """

    subtotals: list[float] = field(default_factory=list)
    measured_anything: bool = False
    pending: bool = False
    unavailable: bool = False

    def add(self, money_spent: float, *, pending: bool, unavailable: bool) -> None:
        """One settled subtotal with the two flags its carrier recorded beside it."""
        self.subtotals.append(money_spent)
        # Each carrier's own flag is carried through, not collapsed into one "qualified" bit: the
        # reader renders "awaiting" and "unavailable" differently and must be told which.
        self.pending = self.pending or pending
        self.unavailable = self.unavailable or unavailable
        # Unflagged, or flagged and not zero: measured. A flagged zero is the placeholder.
        self.measured_anything = self.measured_anything or not (pending or unavailable) or bool(money_spent)

    def mark_unavailable(self) -> None:
        """A carrier with nothing settled at all: the sum is short by an amount nobody knows."""
        self.unavailable = True

    def total(self) -> MoneySpentTotal:
        """The sum of what was measured, or no figure at all - never a zero nobody measured."""
        return MoneySpentTotal(
            total=sum(self.subtotals) if self.measured_anything else None,
            pending=self.pending,
            unavailable=self.unavailable,
        )


class Operator(BaseModel):
    user_id: str
    name: str


class LegacyChatDetails(BaseModel):
    llm_model: Optional[str] = None
    context: Optional[List[Context]] = None

    # Legacy for backward compatibility
    app_name: Optional[str] = None
    repo_name: Optional[str] = None
    index_type: Optional[CodeIndexType] = None


class AssistantDetails(BaseModel):
    assistant_id: Optional[str] = None
    assistant_name: Optional[str] = None
    assistant_icon: Optional[str] = None
    assistant_type: Optional[AssistantType] = None
    context: Optional[List[Context | str]] = None
    tools: Optional[List[Tool]] = None
    conversation_starters: List[str] = Field(default_factory=list)
    hide_tool_outputs: bool = False
    # A CodeMinion assistant's sandbox takes file parts (EPMCDME-18557, decision 4); None for any other assistant.
    supports_files: bool | None = None


class UserMark(BaseModel):
    mark: MarkEnum
    rating: Optional[int] = Field(ge=0, le=100, default=None)
    comments: Optional[str] = None
    date: Optional[datetime] = None
    type: Optional[str] = None
    feedback_id: Optional[str] = None


class FinalOperatorFeedback(UserMark):
    mark: Optional[MarkEnum] = None
    rating: Optional[int] = Field(ge=0, le=100, default=None)
    comments: Optional[str] = None
    date: Optional[datetime] = None
    operator: Optional[Operator] = None


class HistoryRef(BaseModel):
    """Pointer a history entry holds instead of a stored copy; a materializer expands it on read.

    `kind` names the materializer that expands it (registered in `history_materializer`); `ref` is the kind's own
    opaque key of the referenced item. A new kind adds a materializer, never a field here.
    """

    kind: str
    ref: str


#: Fields a `history_ref` entry keeps in the JSONB history. The rest is expanded from the referenced
#: source on read, so persisting it would store a stale copy. The User text is kept: the writer stores it;
#: so are the Assistant's `file_names` when the turn published files and its `turn_ids` once a turn
#: ended in it (the turn-end step records them).
_HISTORY_REF_PERSISTED_FIELDS = frozenset({"role", "history_index", "date", "request_id", "history_ref"})


class GeneratedMessage(ChatMessage):
    history_index: Optional[int] = None
    date: Optional[datetime] = None
    response_time: Optional[float] = None
    # None on a pending turn means the ledger fills it by request_id.
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cache_creation_input_tokens: Optional[int] = None  # Cache write tokens (Claude prompt caching)
    cache_read_input_tokens: Optional[int] = None  # Cache read tokens (Claude prompt caching)
    money_spent: Optional[float] = None
    #: Whether `money_spent` above is final. Both default to None (absent), so every existing
    #: producer and consumer keeps meaning exactly what it meant - additive, like the same pair on
    #: `TokensUsage`. They are MUTUALLY EXCLUSIVE and say different things to a reader: pending means
    #: a figure is coming and a later read will carry it; unavailable means no figure is coming for
    #: this record and the number shown is the settled part only. Rendering the second as the first
    #: promises a human something that never arrives; rendering neither presents a subtotal as a
    #: total.
    money_spent_pending: Optional[bool] = None
    money_spent_unavailable: Optional[bool] = None
    #: The request id of the turn that produced this assistant message: what a pending
    #: `money_spent` above hydrates by (AD-28 rule 7). None on user messages and on every turn
    #: persisted before it was recorded - those can never settle and are presented as unavailable.
    request_id: Optional[str] = None
    #: A CodeMinion reference entry only: the ids of every runtime turn whose boundary falls in the entry, in order
    #: (the turn-end step appends them; `request_id` keeps the first). The entry is billed as the sum of these turns,
    #: each once. None everywhere else: the entry is billed by `request_id` alone (`billed_request_ids`).
    turn_ids: list[str] | None = None
    #: The key the entry is shown under (`with_entry_keys`) when it is not `request_id`: a resumed turn saves under
    #: its own request id but keeps the paused entry's key, so the client's entry and the live frames still match.
    #: Never a fence or ledger key; those stay on `request_id`.
    history_key: str | None = None
    user_mark: Optional[UserMark] = None
    operator_mark: Optional[UserMark] = None
    ## User message fields
    message_raw: Optional[str] = None
    file_names: Optional[List[str]] = Field(default_factory=list)
    ## Assistant message fields
    assistant_id: Optional[str] = None
    thoughts: Optional[List[Thought]] = None
    routing: Optional[RoutingInfo] = None
    headroom: HeadroomSavings | None = None
    in_progress: Optional[bool] = None
    status: Optional[str] = None
    ## Workflow execution reference fields
    workflow_execution_ref: Optional[bool] = None  # Marker that this is a reference to workflow execution
    execution_id: Optional[str] = None  # Reference to WorkflowExecution.execution_id
    execution_status: Optional[str] = None  # WorkflowExecutionStatusEnum value, e.g. "In Progress"
    ## History reference: when set, this entry is a pointer and persists as reference fields only
    history_ref: HistoryRef | None = None
    ## A2UI fields (assistant message carries the raw versioned surface envelopes,
    ## user message the action envelope + resulting data model). Explicit aliases:
    ## pydantic's to_camel would emit "a2Ui..." — the wire name is "a2ui...".
    a2ui_envelopes: Optional[List[dict]] = Field(default=None, alias="a2uiEnvelopes")
    a2ui_action: Optional[dict] = Field(default=None, alias="a2uiAction")
    a2ui_data_model: Optional[dict] = Field(default=None, alias="a2uiDataModel")

    @classmethod
    @model_validator(mode="before")
    def before_init(cls, values):
        """Handle backward compatibility for file_name/file_names fields."""
        if "file_name" in values:
            if "file_names" in values:
                raise ValueError("Cannot provide both file_name and file_names. Use only file_names.")

            file_name = values.pop("file_name")
            if file_name and isinstance(file_name, str) and file_name.strip():
                values["file_names"] = [file_name]
        return values

    def billed_request_ids(self) -> list[str]:
        """The request ids this entry's cost is the sum of: its `turn_ids`, else its `request_id`, else none."""
        if self.turn_ids:
            return list(dict.fromkeys(self.turn_ids))
        return [self.request_id] if self.request_id is not None else []

    def is_empty_answer_failure(self) -> bool:
        """True for a stored assistant message recorded as an empty-answer failure (EPMCDME-17344)."""
        return self.role == ChatRole.ASSISTANT.value and is_empty_answer_failure(self.status, self.message)

    def model_dump(self, **kwargs):
        """Custom model_dump method to include file_name if file_names has a single item."""
        data = super().model_dump(**kwargs)
        # If file_names has exactly one item, add it as file_name as well
        if data.get('file_names') and len(data['file_names']) == 1:
            data['file_name'] = data['file_names'][0]
        return data

    def model_dump_for_storage(self, **kwargs: Any) -> dict[str, Any]:
        """The JSONB form of this entry; a `history_ref` entry is reduced to its reference fields."""
        data = self.model_dump(**kwargs)
        if self.history_ref is None:
            return data
        kept = _HISTORY_REF_PERSISTED_FIELDS | ({"message"} if self.role == ChatRole.USER else set())
        if self.role == ChatRole.ASSISTANT and self.file_names:
            kept |= {"file_names"}
        if self.role == ChatRole.ASSISTANT and self.turn_ids:
            kept |= {"turn_ids"}
        return {key: value for key, value in data.items() if key in kept}


def turn_rows_of(
    history: Sequence[GeneratedMessage] | None, history_index: int
) -> tuple[GeneratedMessage | None, GeneratedMessage | None]:
    """The latest user row and the latest assistant row at `history_index`."""
    user_row: GeneratedMessage | None = None
    ai_row: GeneratedMessage | None = None
    for message in history or []:
        if message.history_index != history_index:
            continue
        if message.role == ChatRole.USER:
            user_row = message
        elif message.role == ChatRole.ASSISTANT:
            ai_row = message
    return user_row, ai_row


class ConversationHistoryEntry(GeneratedMessage):
    """A history entry as the conversation response shows it: the stored entry plus its read-only `entry_key`."""

    #: The key live frames of this entry carry in `history_ref` (contract 7.2): a reference entry's own `history_ref`;
    #: for an assistant exchange `{kind: "assistant", ref: <request id of its answer>}`, on both its entries. Computed
    #: when the response is built, never stored. None: no live frame can name the entry (an answer saved without a
    #: request id, or a question whose answer is not on this page).
    entry_key: HistoryRef | None = None

    @classmethod
    def of(cls, message: GeneratedMessage, entry_key: HistoryRef | None = None) -> ConversationHistoryEntry:
        """`message` as a response entry (no re-validation: the stored entry is already valid)."""
        values = {name: getattr(message, name) for name in GeneratedMessage.model_fields}
        return cls.model_construct(_fields_set=set(message.model_fields_set), **values, entry_key=entry_key)


class HistoryListType(PydanticListType):
    """`PydanticListType` for `GeneratedMessage` lists that persists through `model_dump_for_storage`."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if isinstance(value, list) and value and all(isinstance(item, GeneratedMessage) for item in value):
            return _remove_null_bytes([item.model_dump_for_storage() for item in value])
        return super().process_bind_param(value, dialect)


class UpsertHistoryRequest(BaseModel):
    """
    Request model for upserting conversation history.
    Used by clients to bulk import or incrementally sync conversation data.
    """

    assistant_id: str = Field(description="Assistant ID (can be placeholder for imports)")
    folder: Optional[str] = Field(default=None, description="Folder for organizing conversations")
    history: List[GeneratedMessage] = Field(description="List of conversation messages to upsert")


class UpsertHistoryResponse(BaseModel):
    """
    Response model for upsert conversation history endpoint.
    Provides metadata about the upsert operation results.
    """

    conversation_id: str = Field(description="The conversation ID")
    new_messages: int = Field(description="Number of messages added in this request")
    total_messages: int = Field(description="Total number of messages in the conversation after upsert")
    created: bool = Field(description="Whether the conversation was newly created (true) or updated (false)")


class ConversationMetrics(BaseModelWithSQLSupport, table=True):
    __tablename__ = "conversation_metrics"

    conversation_id: str = SQLField(index=True)
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    project: Optional[str] = None
    final_user_rating: Optional[int] = None
    final_operator_rating: Optional[int] = None
    avg_user_rating: Optional[float] = None
    avg_operator_rating: Optional[float] = None
    avg_response_time: Optional[float] = None
    number_of_messages: Optional[int] = None
    total_input_tokens: Optional[int] = None
    total_output_tokens: Optional[int] = None
    total_money_spent: Optional[float] = None
    #: Whether `total_money_spent` above is the whole cost. Without them a persisted subtotal is
    #: indistinguishable from a final cost - for this endpoint's reader and for every SQL consumer
    #: that sums the column (`leaderboard/collector.py`). Nullable and defaulting to None so a row
    #: written before this pair existed keeps meaning exactly what it meant: the response omits the
    #: fields (`response_model_exclude_none`) rather than asserting "settled" for a figure nobody
    #: qualified.
    money_spent_pending: Optional[bool] = None
    money_spent_unavailable: Optional[bool] = None

    @classmethod
    def get_by_conversation_id(cls, conversation_id: str) -> ConversationMetrics:
        res = cls.get_by_fields({"conversation_id": conversation_id})
        if res:
            return res
        else:
            raise KeyError(f"Metrics for conversation {conversation_id} does not exist")

    def calculate_metrics(self, conversation: "Conversation"):
        self.conversation_id = conversation.conversation_id
        self.project = conversation.project
        self.user_id = conversation.user_id
        self.final_user_rating = conversation.final_user_mark.rating if conversation.final_user_mark else None
        self.final_operator_rating = (
            conversation.final_operator_mark.rating if conversation.final_operator_mark else None
        )
        self.avg_user_rating = conversation.get_average_user_rating()
        self.avg_operator_rating = conversation.get_average_operator_rating()
        self.number_of_messages = len(conversation.history)
        self.total_input_tokens = conversation.get_total_input_tokens()
        self.total_output_tokens = conversation.get_total_output_tokens()
        # The figure and its qualification are read together, from one pass over the same messages,
        # so the persisted row can never carry a subtotal that looks exact.
        money_spent = conversation.get_money_spent()
        self.total_money_spent = money_spent.total
        self.money_spent_pending = money_spent.pending
        self.money_spent_unavailable = money_spent.unavailable
        self.avg_response_time = conversation.get_average_response_time()


class ConversationMetricsOut(BaseModel):
    """Response model for the metrics endpoint — includes computed savings fields."""

    conversation_id: str
    total_input_tokens: int | None = None
    total_output_tokens: int | None = None
    total_money_spent: float | None = None
    total_classifier_cost_usd: float | None = None
    #: Whether `total_money_spent` above is the whole cost, spelled exactly as on `ConversationMetrics`.
    money_spent_pending: bool | None = None
    money_spent_unavailable: bool | None = None
    # Present only when Headroom saved tokens in this conversation (None is dropped from the JSON).
    headroom_tokens_saved: int | None = None
    headroom_tokens_original: int | None = None

    @classmethod
    def headroom_fields(cls, savings: HeadroomSavings | None) -> dict[str, int | None]:
        """Field values for a conversation total; both None unless tokens were actually saved."""
        if savings is None or savings.tokens_saved <= 0:
            return {"headroom_tokens_saved": None, "headroom_tokens_original": None}
        return {
            "headroom_tokens_saved": savings.tokens_saved,
            "headroom_tokens_original": savings.tokens_original,
        }


#: The columns of the chat's one running turn; `service/conversation/turns.py` re-exports it.
TURN_COLUMNS = ("active_turn_id", "active_turn_source", "active_turn_owner", "turn_stop_requested")


class TurnFenced(Exception):
    """A write bound to a turn (``Conversation.expect_turn``) found the row no longer holding that turn: the write was
    rolled back and nothing changed."""


class Conversation(BaseModelWithSQLSupport, Owned, table=True):
    __tablename__ = "conversations"

    conversation_id: str = SQLField(index=True)
    conversation_name: Optional[str] = None
    llm_model: Optional[str] = None
    legacy_ide_model_selection_pending: bool = SQLField(
        default=False,
        exclude=True,
        sa_column=Column(Boolean, nullable=False, server_default=text("false")),
        description="Migration-set allowance to adopt a model once for a pre-release IDE conversation",
    )
    enable_image_generation: Optional[bool] = None
    image_generation_model: Optional[str] = None
    folder: Optional[str] = None
    pinned: Optional[bool] = False
    history: Optional[List[GeneratedMessage]] = SQLField(
        default_factory=list, sa_column=Column(HistoryListType(GeneratedMessage))
    )
    #: The one running turn of the chat, written only by targeted UPDATEs (`service/conversation/turns.py`); never
    #: part of the API and never written by `update()` (`_MERGE_EXCLUDED_COLUMNS`).
    active_turn_id: str | None = SQLField(default=None, exclude=True, sa_column=Column(String, nullable=True))
    active_turn_source: str | None = SQLField(default=None, exclude=True, sa_column=Column(String, nullable=True))
    active_turn_owner: int | None = SQLField(default=None, exclude=True, sa_column=Column(BigInteger, nullable=True))
    turn_stop_requested: bool = SQLField(
        default=False,
        exclude=True,
        sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    #: The references of reference entries the user deleted (`HistoryRef` dumps): the writer of a kind never puts
    #: a deleted reference back, and the repair of a dropped entry skips it. Not part of the API.
    history_tombstones: list[dict[str, str]] = SQLField(
        default_factory=list,
        exclude=True,
        sa_column=Column(MutableList.as_mutable(JSONB), nullable=False, server_default=text("'[]'")),
    )
    user_id: Optional[str] = SQLField(default=None, index=True)
    user_name: Optional[str] = None
    assistant_ids: Optional[List[str]] = SQLField(default_factory=list, sa_column=Column(MutableList.as_mutable(JSONB)))
    assistant_data: Optional[List[AssistantDetails]] = SQLField(
        default_factory=list, sa_column=Column(PydanticListType(AssistantDetails))
    )
    initial_assistant_id: Optional[str] = None
    final_user_mark: Optional[UserMark] = SQLField(default=None, sa_column=Column(PydanticType(UserMark)))
    final_operator_mark: Optional[FinalOperatorFeedback] = SQLField(
        default=None, sa_column=Column(PydanticType(FinalOperatorFeedback))
    )
    project: Optional[str] = None
    mcp_server_single_usage: Optional[bool] = SQLField(
        default=False,
        sa_column=Column(Boolean),
        description="Whether MCP servers should be single-use (True) or persistent (False)",
    )
    is_workflow_conversation: Optional[bool] = SQLField(
        default=False,
        sa_column=Column(Boolean),
        description="True if this conversation is based on a workflow, False for assistant conversations",
    )
    finished_at: Optional[datetime] = SQLField(
        default=None,
        description="Timestamp the conversation was finished, or None if still active",
    )
    attributes: dict[str, str] | None = SQLField(
        default=None, sa_column=Column(JSONB, nullable=True), description=CONVERSATION_RUN_ATTRIBUTES_RESPONSE_DESC
    )

    # Legacy
    conversation_details: Optional[LegacyChatDetails] = SQLField(
        default=None, sa_column=Column(PydanticType(LegacyChatDetails))
    )
    assistant_details: Optional[AssistantDetails] = SQLField(
        default=None, sa_column=Column(PydanticType(AssistantDetails))
    )

    user_abilities: Optional[List[Action]] = SQLField(default=None, sa_column=Column(JSONB))

    # Remove this after the migration is done
    is_folder_migrated: Optional[bool] = False
    category: Optional[str] = None
    import_source: Optional[str] = None

    tool_call_policy: Optional[ToolCallPolicy] = SQLField(default=None, sa_column=Column(String))

    #: `update()` never writes the turn columns or `history_tombstones` from this object: a save made from an older
    #: read would put a finished turn back, drop a running one or put a deleted entry's tombstone list back. Only
    #: targeted UPDATEs write them (tombstones are only appended, in one statement: `add_history_tombstones`).
    _MERGE_EXCLUDED_COLUMNS: ClassVar[tuple[str, ...]] = (*TURN_COLUMNS, "history_tombstones")

    def expect_turn(self, turn_id: str | None) -> None:
        """Bind this instance's next ``update()`` to the turn ``turn_id``: it locks the row and commits only while the
        row still holds that turn, else raises ``TurnFenced`` and writes nothing. ``None`` unbinds it.

        Set with ``object.__setattr__``, not a ``PrivateAttr``: instances SQLAlchemy loads carry no private dict."""
        object.__setattr__(self, "_expected_turn_id", turn_id)

    def _columns_kept_on_merge(self, existing: Any) -> tuple[str, ...]:
        expected = getattr(self, "_expected_turn_id", None)
        if expected is not None and existing.active_turn_id != expected:
            raise TurnFenced(f"Conversation {self.id} no longer holds turn {expected}")
        if expected is not None:
            self._own_entry_onto(existing.history)
        return super()._columns_kept_on_merge(existing)

    def _own_entry_onto(self, stored: list[GeneratedMessage] | None) -> None:
        """A turn-bound save writes the history read under its row lock with only its own entry applied, so an entry
        another writer (the CodeMinion pair writer, the turn-end step) put there after this save's load survives. The
        loaded history is put back on the instance after the write (`update`), so callers see what they built."""
        own = getattr(self, "_own_entry", None)
        if own is None:
            return
        history_index, replace_latest_variant, user_message, assistant_message = own
        retained = self._build_retained_history(list(stored or []), history_index, replace_latest_variant)
        object.__setattr__(self, "_loaded_history", self.history)
        self.history = [*retained, user_message, assistant_message]

    def update(self, refresh=False, validate=True, touch_timestamp=True):
        try:
            return super().update(refresh=refresh, validate=validate, touch_timestamp=touch_timestamp)
        finally:
            object.__setattr__(self, "_own_entry", None)  # written (or refused): a later save re-applies nothing
            loaded = getattr(self, "_loaded_history", None)
            if loaded is not None:
                self.history = loaded
                object.__setattr__(self, "_loaded_history", None)

    def _merge_row_lock(self) -> dict[str, bool] | None:
        # A turn-bound write reads the turn under the row lock, so no claim can commit between its check and its commit.
        # FOR NO KEY UPDATE: it conflicts with the claim's UPDATE, not with foreign-key checks on the row.
        return {"key_share": True} if getattr(self, "_expected_turn_id", None) is not None else None

    @staticmethod
    def next_history_index(history: Sequence[GeneratedMessage] | None) -> int:
        """The position a new exchange takes: one past the highest `history_index` held (0 for an empty chat).

        The one rule every history writer numbers a new exchange by (the assistant chat's save and the CodeMinion
        pair writer). It is not a reservation: two writers reading the same history get the same position.
        """
        indexes = [message.history_index for message in history or [] if message.history_index is not None]
        return max(indexes, default=-1) + 1

    @classmethod
    def read_llm_model(cls, id_: str) -> str | None:
        """The chat's stored model pick (its ``llm_model`` column) and nothing else; None for none or no such chat."""
        with Session(cls.get_engine()) as session:
            return session.exec(select(cls.llm_model).where(cls.id == id_)).first()

    @classmethod
    def write_llm_model(cls, id_: str, model: str) -> bool:
        """Set the chat's ``llm_model`` column alone, in one UPDATE (a concurrent history write is never overwritten,
        and ``update_date`` is not touched). False when there is no such chat."""
        with Session(cls.get_engine()) as session:
            result = session.exec(
                sa_update(cls).where(cls.id == id_).values(llm_model=model).execution_options(synchronize_session=False)
            )
            session.commit()
            return bool(result.rowcount)

    @classmethod
    def add_history_tombstones(cls, id_: str, refs: Sequence[dict[str, str]]) -> list[dict[str, str]] | None:
        """Append the references `refs` the chat's tombstones lack, in one UPDATE, and return the whole list (None:
        no such chat).

        The append is computed in SQL from the row as it stands when the UPDATE takes its lock, so a concurrent
        append or a save from an older read never drops a tombstone.
        """
        statement = cls._tombstone_statement()
        with get_session(cls.get_engine()) as session:
            row = session.execute(statement, {"refs": cls._unique_refs(refs), "id": id_}).first()
            session.commit()
        return None if row is None else list(row[0])

    @classmethod
    def add_history_tombstones_in(
        cls, db: Session, id_: str, refs: Sequence[dict[str, str]]
    ) -> list[dict[str, str]] | None:
        """``add_history_tombstones`` in the caller's transaction (no commit)."""
        row = db.execute(cls._tombstone_statement(), {"refs": cls._unique_refs(refs), "id": id_}).first()
        return None if row is None else list(row[0])

    @staticmethod
    def _unique_refs(refs: Sequence[dict[str, str]]) -> list[dict[str, str]]:
        unique: list[dict[str, str]] = []
        for ref in refs:
            if ref not in unique:
                unique.append(ref)
        return unique

    @staticmethod
    def _tombstone_statement():
        return text(
            "UPDATE conversations SET history_tombstones = conversations.history_tombstones || COALESCE("
            "(SELECT jsonb_agg(item) FROM jsonb_array_elements(:refs) AS item"
            " WHERE NOT conversations.history_tombstones @> jsonb_build_array(item)), '[]'::jsonb)"
            " WHERE id = :id RETURNING history_tombstones"
        ).bindparams(bindparam("refs", type_=JSONB))

    def get_average_user_rating(self):
        user_ratings = []
        for message in self.history:
            if isinstance(message, GeneratedMessage) and message.user_mark:
                if message.user_mark.rating:
                    user_ratings.append(message.user_mark.rating)
                elif message.user_mark.mark == MarkEnum.CORRECT:
                    user_ratings.append(100)
                elif message.user_mark.mark == MarkEnum.WRONG:
                    user_ratings.append(0)
                elif message.user_mark.mark == MarkEnum.PARTIALLY_CORRECT:
                    user_ratings.append(50)
        return sum(user_ratings) / len(user_ratings) if user_ratings else 0

    def get_average_operator_rating(self):
        operator_ratings = []
        for message in self.history:
            if isinstance(message, GeneratedMessage) and message.operator_mark:
                operator_ratings.append(message.operator_mark.rating)
        return sum(operator_ratings) / len(operator_ratings) if operator_ratings else 0

    def get_average_response_time(self):
        response_times = []
        for message in self.history:
            if isinstance(message, GeneratedMessage) and message.response_time:
                response_times.append(message.response_time)
        return sum(response_times) / len(response_times) if response_times else 0

    def get_total_input_tokens(self):
        tokens = []
        for message in self.history:
            if isinstance(message, GeneratedMessage) and message.input_tokens:
                tokens.append(message.input_tokens)
        return sum(tokens) if tokens else 0

    def get_total_output_tokens(self):
        tokens = []
        for message in self.history:
            if isinstance(message, GeneratedMessage) and message.output_tokens:
                tokens.append(message.output_tokens)
        return sum(tokens) if tokens else 0

    def get_money_spent(self) -> MoneySpentTotal:
        """The money this conversation measured, and whether that is all of it.

        Every assistant message carries its turn's settled subtotal plus the two flags that qualify
        it, so the conversation total is the sum of the subtotals and its qualification is the union
        of the flags. `SettledMoney` holds the rule that keeps a measured zero apart from a flagged
        one, so a conversation made only of flagged zeros reports `None` and not the `$0.0000` the
        usage card used to show for every streamed chat.

        A missing figure (`money_spent is None`) is skipped rather than flagged: every user message
        has one, as does every assistant message recorded before costs were tracked at all, and
        flagging those would stamp "cost unavailable" on conversations that were simply never priced
        this way.
        """
        money = SettledMoney()
        for message in self.history:
            if not isinstance(message, GeneratedMessage) or message.money_spent is None:
                continue
            money.add(
                message.money_spent,
                pending=bool(message.money_spent_pending),
                unavailable=bool(message.money_spent_unavailable),
            )
        return money.total()

    def get_total_money_spent(self) -> Optional[float]:
        """The measured total alone; `get_money_spent` also says whether it is the whole of it.

        A caller that publishes this number to a human needs the qualification too - without it a
        subtotal is indistinguishable from a final cost.
        """
        return self.get_money_spent().total

    def get_total_classifier_cost_usd(self) -> float:
        total = 0.0
        for message in self.history:
            if not isinstance(message, GeneratedMessage):
                continue
            for thought in message.thoughts or []:
                classifier_cost_usd = thought.routing.classifier_cost_usd if thought.routing else None
                if classifier_cost_usd is not None:
                    total += classifier_cost_usd
        return total

    def get_headroom_savings(self) -> HeadroomSavings | None:
        """Sum of the Headroom savings persisted on the assistant messages; None when there are none."""
        total: HeadroomSavings | None = None
        for message in self.history:
            if isinstance(message, GeneratedMessage) and message.headroom is not None:
                total = message.headroom if total is None else total.merged(message.headroom)
        return total

    @staticmethod
    def _routing_from_thoughts(thoughts: List[Thought]) -> RoutingInfo | None:
        """Derive message-level RoutingInfo from the turn's thoughts — the single source of
        truth for "which model actually answered"."""
        routed_model = next(
            (t.routing.routed_model for t in reversed(thoughts) if t.routing and t.routing.routed_model),
            None,
        )
        routed_model_label = next(
            (t.routing.routed_model_label for t in reversed(thoughts) if t.routing and t.routing.routed_model_label),
            None,
        )
        classifier_cost_usd = (
            sum(
                t.routing.classifier_cost_usd
                for t in thoughts
                if t.routing and t.routing.classifier_cost_usd is not None
            )
            or None
        )
        info = RoutingInfo(
            routed_model=routed_model,
            routed_model_label=routed_model_label,
            classifier_cost_usd=classifier_cost_usd,
        )
        return None if info.is_empty() else info

    @staticmethod
    def _build_chat_history_messages(turn: ChatTurnData) -> tuple[GeneratedMessage, GeneratedMessage]:
        assistant_responded_at = datetime.now(timezone.utc)
        user_date = turn.user_message_received_at or assistant_responded_at
        if user_date.tzinfo is None:
            user_date = user_date.replace(tzinfo=timezone.utc)
        user_message = GeneratedMessage(
            date=user_date,
            role=ChatRole.USER,
            message_raw=turn.user_query_raw,
            file_names=turn.file_names,
            history_index=turn.history_index,
            message=turn.user_query,
            a2ui_action=turn.a2ui_action,
            a2ui_data_model=turn.a2ui_data_model,
        )
        # Resolve friendly model labels for any thoughts that carry a routed model —
        # must run before deriving message-level routing below, so the derived label
        # reflects the backfilled value.
        from codemie.service.llm_service.llm_service import llm_service

        for thought in turn.thoughts:
            if thought.routing and thought.routing.routed_model and not thought.routing.routed_model_label:
                label = llm_service.get_model_label(thought.routing.routed_model)
                if label:
                    thought.routing.routed_model_label = label

        assistant_message = GeneratedMessage(
            date=assistant_responded_at,
            role=ChatRole.ASSISTANT,
            message=turn.assistant_response,
            file_names=turn.generated_file_names,
            input_tokens=turn.input_tokens,
            output_tokens=turn.output_tokens,
            cache_read_input_tokens=turn.cache_read_input_tokens,
            cache_creation_input_tokens=turn.cache_creation_input_tokens,
            money_spent=turn.money_spent,
            # A settled subtotal without its flags is indistinguishable from a final cost, and on
            # the LiteLLM path a streamed turn with no cost header is the normal case - dropping
            # them here publishes "this turn was free".
            money_spent_pending=turn.money_spent_pending,
            money_spent_unavailable=turn.money_spent_unavailable,
            request_id=turn.request_id,
            history_key=turn.history_key,
            response_time=turn.time_elapsed if not turn.in_progress else None,
            history_index=turn.history_index,
            thoughts=turn.thoughts,
            assistant_id=turn.assistant_id,
            a2ui_envelopes=turn.a2ui_envelopes,
            routing=Conversation._routing_from_thoughts(turn.thoughts),
            headroom=turn.headroom,
            in_progress=turn.in_progress,
            status=turn.status.value if turn.status else None,
        )
        return user_message, assistant_message

    @staticmethod
    def _build_retained_history(
        existing_history: list[GeneratedMessage],
        history_index: int,
        replace_latest_variant: bool,
    ) -> list[GeneratedMessage]:
        if not replace_latest_variant:
            return existing_history

        retained_history = []
        removed_user_message = False
        removed_assistant_message = False

        for message in reversed(existing_history):
            if message.history_index == history_index:
                if message.role == ChatRole.USER and not removed_user_message:
                    removed_user_message = True
                    continue
                if message.role == ChatRole.ASSISTANT and not removed_assistant_message:
                    removed_assistant_message = True
                    continue

            retained_history.append(message)

        retained_history.reverse()
        return retained_history

    def update_chat_history(self, turn: ChatTurnData, project: str, replace_latest_variant: bool = False):
        user_message, assistant_message = self._build_chat_history_messages(turn)

        retained_history = self._build_retained_history(
            existing_history=list(self.history or []),
            history_index=turn.history_index,
            replace_latest_variant=replace_latest_variant,
        )

        self.history = [*retained_history, user_message, assistant_message]
        self.project = project
        # What a turn-bound `update()` re-applies onto the row's history as read under its lock (`_own_entry_onto`).
        object.__setattr__(
            self, "_own_entry", (turn.history_index, replace_latest_variant, user_message, assistant_message)
        )

    def update_conversation_assistants(self, active_assistant_id: str = None):
        # Make active_assistant_id to be the first in the list
        if active_assistant_id:
            self.assistant_ids.insert(0, active_assistant_id)
        history_assistant_ids = [history_message.assistant_id for history_message in self.history]
        # Remove duplicates and ids that are not present in history:
        self.assistant_ids = [
            assistant_id
            for n, assistant_id in enumerate(self.assistant_ids)
            if assistant_id not in self.assistant_ids[:n] and assistant_id in history_assistant_ids
        ]
        if len(self.assistant_ids) == 0 and self.initial_assistant_id:
            self.assistant_ids = [self.initial_assistant_id]
        if len(self.assistant_ids) > 0 and not self.initial_assistant_id:
            self.initial_assistant_id = self.assistant_ids[0]

    def get_conversation_name(self):
        if not len(self.history):
            return self.conversation_name

        message = self.history[0].message
        return self.conversation_name or (message[:50] + '...' if message and len(message) > 50 else message)

    @classmethod
    def get_by_id(cls, id_: str, *, content: bool = True) -> "Conversation":
        """
        Get conversation by ID and automatically materialize workflow execution references.

        This override ensures that any workflow execution references in the conversation
        history are automatically resolved to their full content when the conversation
        is retrieved from the database.

        Args:
            id_: The conversation ID

        Returns:
            Conversation with materialized history

        Raises:
            KeyError: If conversation not found
        """
        from codemie.service.conversation.history_materializer import materialize

        conversation = super().get_by_id(id_)
        conversation.history = materialize(conversation.history, conversation, content=content)
        return conversation

    @classmethod
    def find_by_id(cls, id_: str, *, content: bool = True) -> Optional["Conversation"]:
        """
        Find conversation by ID and automatically materialize workflow execution references.

        Similar to get_by_id but returns None instead of raising KeyError if not found.

        Args:
            id_: The conversation ID
            content: False for a load that does not render the history (a turn end's bookkeeping): reference entries
                get only their cost fields, with no read of the referenced source (`history_materializer`).

        Returns:
            Conversation with materialized history, or None if not found
        """
        # One expansion: `get_by_id` expands (the base `find_by_id` would expand its result a second time).
        try:
            return cls.get_by_id(id_) if content else cls.get_by_id(id_, content=False)
        except KeyError:
            return None

    @classmethod
    def find_owner_ref(cls, id_: str) -> Conversation | None:
        """The row's id, owner and assistant binding only: no history, so nothing is expanded."""
        with Session(cls.get_engine()) as session:
            row = session.exec(
                select(cls.id, cls.user_id, cls.initial_assistant_id, cls.is_workflow_conversation).where(cls.id == id_)
            ).first()
        if row is None:
            return None
        return cls(
            id=row[0],
            conversation_id=row[0],
            user_id=row[1],
            initial_assistant_id=row[2],
            is_workflow_conversation=row[3],
        )

    @classmethod
    def exists(cls, id_: str) -> bool:
        with Session(cls.get_engine()) as session:
            statement = select(cls.id).where(cls.id == id_)
            return session.exec(statement).first() is not None

    @classmethod
    def get_existing_ids(cls, ids: list[str]) -> set[str]:
        if not ids:
            return set()
        with Session(cls.get_engine()) as session:
            statement = select(cls.id).where(cls.id.in_(ids))
            return set(session.exec(statement).all())

    @staticmethod
    def _build_filter_sql(filters: dict, allowed_columns: set) -> tuple[str, dict]:
        clauses = ""
        params: dict = {}
        for i, (key, value) in enumerate(filters.items()):
            clean_key = key.replace(".keyword", "")
            if clean_key not in allowed_columns:
                raise ValidationException(f"Unsupported filter: {clean_key}")
            if value is None:
                clauses += f" AND c.{clean_key} IS NULL"
                continue
            param_name = f"filter_{i}"
            clauses += f" AND c.{clean_key} = :{param_name}"
            params[param_name] = value
        return clauses, params

    @classmethod
    def get_user_conversations(cls, user_id: str, filters: dict = None) -> List[ConversationListItem]:
        """
        Get all user conversations (both assistant and workflow conversations).
        Uses is_workflow_conversation flag to distinguish conversation types.

        Fetches only the scalar columns needed for ConversationListItem — the history
        column is never loaded, avoiding expensive TOAST reads for large conversations.
        Timestamp bounds (very_first_msg_at / very_last_msg_at) are computed only when
        CONVERSATION_HISTORY_STATS_ENABLED is True.
        """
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

        allowed_filter_columns = {
            "initial_assistant_id",
            "is_workflow_conversation",
            "folder",
            "pinned",
            "project",
        }

        # is_finished is no longer a DB column; translate to a finished_at IS NULL/NOT NULL clause
        is_finished_filter = None
        if filters and "is_finished" in filters:
            filters = dict(filters)
            is_finished_filter = filters.pop("is_finished")

        filter_clauses, extra_params = cls._build_filter_sql(filters or {}, allowed_filter_columns)
        if is_finished_filter is True:
            filter_clauses += " AND c.finished_at IS NOT NULL"
        elif is_finished_filter is False:
            filter_clauses += " AND c.finished_at IS NULL"
        params: dict = {"uid": user_id, **extra_params}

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
                c.import_source,
                ARRAY(
                    SELECT linked_assistant.name
                    FROM jsonb_array_elements_text(COALESCE(c.assistant_ids, '[]'::jsonb))
                        AS linked_assistant_id(id)
                    JOIN assistants linked_assistant ON linked_assistant.id = linked_assistant_id.id
                    ORDER BY linked_assistant.name
                ) AS assistant_names,
                {timestamp_sql}
            FROM conversations c
            LEFT JOIN assistants a ON a.id = c.initial_assistant_id
            WHERE c.user_id = :uid{filter_clauses}
            ORDER BY COALESCE(c.update_date, c.date) DESC NULLS LAST, c.conversation_id DESC
        """).bindparams(**params)

        with get_session() as session:
            rows = list(session.exec(stmt).all())

        result = []
        for row in rows:
            is_workflow = bool(row.is_workflow_conversation)
            result.append(
                ConversationListItem(
                    id=row.conversation_id,
                    name=row.conversation_name or "",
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
    def get_all_conversations_admin(
        cls,
        is_finished: Optional[bool] = None,
        started_after: Optional[datetime] = None,
        project: Optional[str] = None,
        page: int = 0,
        per_page: int = 20,
    ) -> tuple[List["ConversationListItem"], int]:
        """
        Admin-scoped conversation list across all users, for scheduler-driven
        discovery of unfinished conversations (EPMCDME-11067). Filtering by
        is_finished=False uses the ix_conversations_unfinished partial index
        (WHERE finished_at IS NULL). Optional project scopes the scan to one
        application so callers do not paginate the full table.
        """
        statement = select(
            cls.conversation_id,
            cls.conversation_name,
            cls.folder,
            cls.pinned,
            cls.date,
            cls.update_date,
            cls.assistant_ids,
            cls.initial_assistant_id,
            cls.is_workflow_conversation,
            cls.finished_at,
        )
        if is_finished is not None:
            if is_finished:
                statement = statement.where(cls.finished_at.isnot(None))
            else:
                statement = statement.where(cls.finished_at.is_(None))
        if started_after is not None:
            statement = statement.where(cls.date >= started_after)
        if project is not None:
            statement = statement.where(cls.project == project)

        with get_session() as session:
            total = session.exec(select(func.count()).select_from(statement.subquery())).one()

            paginated_statement = statement.order_by(cls.date.asc()).offset(page * per_page).limit(per_page)
            rows = session.exec(paginated_statement).all()

            items = [
                ConversationListItem(
                    id=row.conversation_id,
                    name=row.conversation_name or "",
                    folder=row.folder,
                    pinned=row.pinned,
                    date=row.update_date or row.date,
                    update_date=row.update_date,
                    assistant_ids=row.assistant_ids,
                    initial_assistant_id=row.initial_assistant_id,
                    is_workflow=bool(row.is_workflow_conversation),
                    workflow_id=row.initial_assistant_id if row.is_workflow_conversation else None,
                    conversation_id=row.conversation_id if row.is_workflow_conversation else None,
                    finished_at=row.finished_at,
                )
                for row in rows
            ]
            return items, total

    def turn_rows(self, history_index: int) -> tuple[GeneratedMessage | None, GeneratedMessage | None]:
        """The latest user row and latest assistant row of a turn (see `turn_rows_of`)."""
        return turn_rows_of(self.history, history_index)

    def find_messages(self, history_index: int, message_index: int) -> tuple[GeneratedMessage, GeneratedMessage]:
        """Find the user and assistant rows of one response variant of a turn.

        `message_index` is the variant the UI shows: the n-th (0-based) assistant row at `history_index`,
        paired with the n-th user row there, else the latest user row (a retried answer has no user row of
        its own). A negative or too large index, or a turn with no user row, is an `IndexError` (the export route's
        422). The whole-chat export resolves a turn by `turn_rows`, latest row wins.
        """
        rows = [m for m in self.history or [] if m.history_index == history_index]
        answers = [m for m in rows if m.role == ChatRole.ASSISTANT]
        questions = [m for m in rows if m.role == ChatRole.USER]
        if not 0 <= message_index < len(answers) or not questions:
            raise IndexError(f"No response {message_index} at history index {history_index}")
        return questions[min(message_index, len(questions) - 1)], answers[message_index]

    def empty_answer_failure_indexes(self) -> set[int]:
        """History indexes whose latest assistant message is an empty-answer failure.

        Such a turn carries nothing worth replaying to the model, so history builders skip its
        user and assistant messages and a retry at the same index replaces it (EPMCDME-17344).
        """
        latest_assistant: dict[int, GeneratedMessage] = {}
        for message in self.history or []:
            if (
                isinstance(message, GeneratedMessage)
                and message.history_index is not None
                and message.role == ChatRole.ASSISTANT.value
            ):
                latest_assistant[message.history_index] = message
        return {index for index, message in latest_assistant.items() if message.is_empty_answer_failure()}

    def _dedupe_history_messages(self, failed_indexes: set[int]) -> dict[tuple, GeneratedMessage]:
        """Keep one message per (role, history_index); the last write wins, first-seen order is kept."""
        unique_messages: dict[tuple, GeneratedMessage] = {}
        for message in self.history or []:
            if not isinstance(message, GeneratedMessage):
                continue
            if message.history_index is None or message.history_index in failed_indexes:
                continue
            unique_messages[(message.role, message.history_index)] = message
        return unique_messages

    @staticmethod
    def _user_chat_message(message: GeneratedMessage) -> ChatMessage:
        user_text = message.message or ""
        if message.a2ui_action is not None:
            from codemie.service.conversation.a2ui_intake import materialize_a2ui_action_text

            user_text = materialize_a2ui_action_text(user_text, message.a2ui_action, message.a2ui_data_model)
        return ChatMessage(role=ChatRole.USER, message=user_text)

    @staticmethod
    def _assistant_chat_message(message: GeneratedMessage) -> ChatMessage:
        assistant_text = message.message or ""
        if message.a2ui_envelopes:
            from codemie.service.conversation.a2ui_intake import materialize_a2ui_request_text

            assistant_text = materialize_a2ui_request_text(assistant_text, message.a2ui_envelopes)
        return ChatMessage(role=ChatRole.ASSISTANT, message=assistant_text)

    def to_chat_history(self) -> List[ChatMessage]:
        """
        Convert conversation history to ChatMessage list.

        Returns:
            List of ChatMessage objects representing the conversation history.
            For each unique combination of role and history_index, only one message is included.
        """
        if not self.history:
            return []

        unique_messages = self._dedupe_history_messages(self.empty_answer_failure_indexes())

        chat_messages: List[ChatMessage] = []
        for (role, _), message in unique_messages.items():
            match role:
                case ChatRole.USER.value:
                    chat_messages.append(self._user_chat_message(message))
                case ChatRole.ASSISTANT.value:
                    chat_messages.append(self._assistant_chat_message(message))
                case _:
                    # Skip messages with unknown roles
                    logger.debug(f"Skipping message with unknown role: {role}")

        logger.debug(f"Converted conversation history to {len(chat_messages)} chat messages")
        return chat_messages

    def is_owned_by(self, user: User):
        return self.user_id == user.id

    def is_managed_by(self, user: User):
        return False

    def is_shared_with(self, user: User):
        return False

    @classmethod
    def search_by_name_and_user(cls, user_id: str, query: str, limit: int = 20) -> List['ConversationListItem']:
        """
        Search conversations by partial name match for a specific user.

        Special handling: When query matches "new chat" (the display name for empty conversations),
        also includes conversations with empty/null names.

        Args:
            user_id: User ID to filter by
            query: Search string (case-insensitive partial match)
            limit: Max results to return

        Returns:
            List of matching ConversationListItem objects, sorted by update_date DESC
        """
        stmt = text("""
            SELECT
                conversation_id,
                conversation_name,
                folder,
                assistant_ids,
                initial_assistant_id,
                pinned,
                date,
                update_date,
                is_workflow_conversation,
                import_source,
                finished_at
            FROM conversations
            WHERE user_id = :uid
              AND (
                LOWER(conversation_name) LIKE :pattern
                OR (
                  LOWER('new chat') LIKE :pattern
                  AND (conversation_name IS NULL OR conversation_name = '')
                )
              )
            ORDER BY COALESCE(update_date, date) DESC NULLS LAST
            LIMIT :limit
        """).bindparams(uid=user_id, pattern=f'%{escape_like_wildcards(query.lower())}%', limit=limit)

        with get_session() as session:
            rows = list(session.exec(stmt).all())

        result = []
        for row in rows:
            is_workflow = bool(row.is_workflow_conversation)
            result.append(
                ConversationListItem(
                    id=row.conversation_id,
                    name=row.conversation_name or '',
                    folder=row.folder,
                    assistant_ids=row.assistant_ids,
                    initial_assistant_id=row.initial_assistant_id,
                    pinned=row.pinned,
                    date=row.update_date or row.date,
                    is_workflow=is_workflow,
                    workflow_id=row.initial_assistant_id if is_workflow else None,
                    conversation_id=row.conversation_id if is_workflow else None,
                    import_source=row.import_source,
                    finished_at=row.finished_at,
                )
            )
        return result

    @classmethod
    def find_by_conversation_id(cls, conversation_id: str) -> Optional["Conversation"]:
        """Find a conversation by its conversation_id field.

        Args:
            conversation_id: The conversation_id to look up.

        Returns:
            The matching Conversation, or None if not found.
        """
        return cls.get_by_fields({"conversation_id": conversation_id})

    @classmethod
    def delete_by_id(cls, conversation_id: str):
        with Session(cls.get_engine()) as session:
            from codemie.core.workflow_models.workflow_execution import WorkflowExecution  # noqa: PLC0415 — deferred to break circular import (workflow_execution imports GeneratedMessage from this module)

            WorkflowExecution.delete_by_conversation_ids(session, [conversation_id])
            statement = delete(cls).where(cls.id == conversation_id)
            result = session.exec(statement)
            session.commit()
        if result.rowcount > 0:
            return {"status": "deleted"}
        else:
            return {"status": "not found"}

    @classmethod
    def delete_by_user(cls, user_id: str):
        with Session(cls.get_engine()) as session:
            # Collect conversation IDs for this user before deleting them so
            # the workflow-execution cascade can be scoped correctly.
            conv_ids = [row.id for row in session.exec(select(cls).where(cls.user_id == user_id)).all()]
            if conv_ids:
                from codemie.core.workflow_models.workflow_execution import WorkflowExecution  # noqa: PLC0415 — deferred to break circular import (workflow_execution imports GeneratedMessage from this module)

                WorkflowExecution.delete_by_conversation_ids(session, conv_ids)
            statement = delete(cls).where(cls.user_id == user_id)
            result = session.exec(statement)
            session.commit()
        return result


class ConversationListItem(BaseModel):
    id: str
    name: Optional[str] = None
    folder: Optional[str] = None
    pinned: Optional[bool] = False
    date: datetime
    update_date: Optional[datetime] = None

    assistant_ids: Optional[List[str]] = Field(default_factory=list)
    initial_assistant_id: Optional[str] = None

    very_first_msg_at: Optional[datetime] = None
    very_last_msg_at: Optional[datetime] = None

    # Workflow-specific fields
    is_workflow: Optional[bool] = False
    workflow_id: Optional[str] = None
    conversation_id: Optional[str] = None

    # Assistant display fields
    assistant_icon: Optional[str] = None
    assistant_names: Optional[List[str]] = Field(default_factory=list)
    import_source: Optional[str] = None

    finished_at: Optional[datetime] = None


class ConversationLive(BaseModel):
    """The conversation's live position, with the first history page when asked for (``include_live``): ``cursor``
    is a feed cursor valid for ``GET /conversations/{id}/events`` (``cursor`` / ``Last-Event-ID``), a stream opened
    with it sends nothing this page holds; ``state`` is what ``/state`` returns; ``decisions`` the open decision items
    (approvals, agent questions) as the stream sends them."""

    cursor: str
    state: ConversationState
    decisions: list[DecisionFeedItem] = Field(default_factory=list)


class ConversationResponse(BaseModel):
    """
    Response DTO for GET /v1/conversations/{conversation_id}.

    Standalone Pydantic model for API responses. Does not inherit from ORM.
    Used to serialize Conversation (ORM) into a validated response payload.
    """

    model_config = ConfigDict(from_attributes=True)

    id: Optional[str] = None
    conversation_id: str
    conversation_name: Optional[str] = None
    llm_model: Optional[str] = None
    # The model the next turn would use: the chat's pick, else the assistant's default. Read-only: a client
    # changes it by sending a message with ``llm_model``.
    effective_model: str | None = None
    enable_image_generation: Optional[bool] = None
    image_generation_model: Optional[str] = None
    folder: Optional[str] = None
    pinned: Optional[bool] = False
    history: Optional[List[ConversationHistoryEntry]] = Field(default_factory=list)
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    assistant_ids: Optional[List[str]] = Field(default_factory=list)
    assistant_data: Optional[List[AssistantDetails]] = Field(default_factory=list)
    initial_assistant_id: Optional[str] = None
    final_user_mark: Optional[UserMark] = None
    final_operator_mark: Optional[FinalOperatorFeedback] = None
    project: Optional[str] = None
    mcp_server_single_usage: Optional[bool] = False
    is_workflow_conversation: Optional[bool] = False
    conversation_details: Optional[LegacyChatDetails] = None
    assistant_details: Optional[AssistantDetails] = None
    user_abilities: Optional[List[Action]] = None
    is_folder_migrated: Optional[bool] = False
    category: Optional[str] = None
    import_source: Optional[str] = None
    tool_call_policy: Optional[ToolCallPolicy] = None
    date: Optional[datetime] = None
    update_date: Optional[datetime] = None
    very_first_msg_at: Optional[datetime] = None
    very_last_msg_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    attributes: dict[str, str] | None = Field(default=None, description=CONVERSATION_RUN_ATTRIBUTES_RESPONSE_DESC)

    pagination: Optional[ConversationHistoryPaginationData] = None
    live: ConversationLive | None = None

    @field_validator("history", mode="before")
    @classmethod
    def _as_entries(cls, history: Any) -> Any:
        """Stored entries become response entries with no key; the route sets the keys (`with_entry_keys`)."""
        if not isinstance(history, list):
            return history
        return [
            ConversationHistoryEntry.of(item)
            if isinstance(item, GeneratedMessage) and not isinstance(item, ConversationHistoryEntry)
            else item
            for item in history
        ]

    @model_serializer(mode="wrap")
    def _exclude_null_pagination(self, handler):
        """Supports backward compatibility with request
        without pagination
        """
        data = handler(self)
        if data.get("pagination") is None:
            data.pop("pagination", None)
        if data.get("live") is None:
            data.pop("live", None)
        if data.get("effective_model") is None:  # only a kind that reports one (a CodeMinion chat) has it
            data.pop("effective_model", None)
        return data


class ConversationFinishResponse(ConfiguredModel):
    """Result of finishing a single conversation. Already-finished conversations raise HTTP 409."""

    conversation_id: str
    finished_at: datetime


class ConversationFinishResult(ConfiguredModel):
    """Result of one finish attempt in a bulk-finish response."""

    conversation_id: str
    already_finished: bool = False
    finished_at: Optional[datetime] = None
    error: Optional[str] = None


class ConversationFinishBulkRequest(ConfiguredModel):
    conversation_ids: list[str] = Field(min_length=1, max_length=500)


class ConversationFinishBulkResponse(ConfiguredModel):
    total: int
    results: list[ConversationFinishResult]


class ConversationExportFormat(StrEnum):
    PDF = "pdf"
    DOCX = "docx"
    JSON = "json"


class ConversationHistoryPaginationData(PaginationData):
    """History pagination metadata with navigation helpers."""

    has_next: bool
    has_previous: bool


class SearchResultItem(BaseModel):
    """Single assistant, chat, or folder search result."""

    id: str
    name: str
    updated_at: Optional[datetime] = None
    type: Literal['assistant', 'chat', 'folder']
    folder: Optional[str] = None  # Parent folder (for chats only)
    icon_url: Optional[str] = None  # Assistant avatar (for assistant results only)
    finished_at: Optional[datetime] = None  # Chat only; folders leave this unset


class ConversationSearchResponse(BaseModel):
    """Response for conversation search endpoint"""

    items: List[SearchResultItem]
