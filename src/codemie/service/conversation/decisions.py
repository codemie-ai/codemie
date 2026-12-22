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

"""The pending decisions of a conversation, one shape and one path for every kind.

A decision is a ``conversation_decisions`` row (``ConversationDecisionRepository``): an assistant tool call waiting for
allow/deny or a CodeMinion approval. ``PendingDecision`` is the one shape a UI sees for both, and ``DecisionService``
reads, resolves and decides them without branching on the kind. The only per-kind behaviour is ``SourceHooks``:
whether the kind is switched on, and ``on_group_complete``, run in the deciding transaction when a decision leaves its
group with nothing pending (work that belongs in that transaction; it returns nothing). A group continues through one
path only: ``DecideOutcome.group_complete`` is true for the decision that completed its group and for a same-action
repeat on a complete group not yet used, and the route then calls the turn sender's ``continue_after`` (a resume that
failed or was lost is retried by approving again; the use is single, so two continuations cannot both run). No hook
returns a follow-up. The conversation side never imports a kind:
the assistant hooks are registered from app start-up, the CodeMinion ones from the bridge. Item ids are the row ids;
they grant nothing, a decision's conversation comes from its stored row.

An assistant item is decided only while it belongs to the conversation's current new-form pause
(``ConversationPauseRepository.get_pending(...).group``, which ``new_form_group`` decides): with no pause, under a
legacy pause (one a pod of the previous release wrote, resumed only by the legacy resume route) or in another group it
is ``DecisionNotPending``. Nothing adopts a legacy pause. TO-DO-DROP-ITEMS: with ``items`` gone no pod leaves such
items, and the check can go.

Expiry is judged on the database clock: the open set and the closed items at the database time their read returned,
a decided item at the time its decision was judged (``decision_expiry``); the pod clock is never consulted.

Every method blocks on the database: call them through ``asyncio.to_thread``.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from sqlmodel import Session

from codemie.configs import logger
from codemie.core.text_redaction import redact_values
from codemie.core.tool_call_pending import ToolCallPendingEvent
from codemie.repository.conversation_decision_repository import (
    ConversationDecisionRepository,
    OpenFlags,
    is_open,
)
from codemie.repository.conversation_pause_repository import ConversationPauseRepository
from codemie.repository.decision_expiry import AtDbTime, lapsed
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource, DecisionState

# The decision item types live with the models (``ConversationLive`` uses them) and are re-exported here.
from codemie.rest_api.models.conversation_feed import (  # noqa: F401  # re-exported under their old names
    DecisionFeedItem,
    PathStep,
    PendingDecision,
    RequestedBy,
    State,
)
from codemie.service.conversation.feed_sources import FeedConversation, FeedReader

_ACTION_STATES: dict[str, str] = {"allow": DecisionState.APPROVED, "deny": DecisionState.DENIED}
_UNKNOWN_KIND = "unknown"


class DecisionNotPending(Exception):
    """The item is no longer pending (decided, lapsed or closed), so it takes no decision (409)."""


class DecisionItemNotFound(Exception):
    """The item was gone by the time ``decide`` ran: 404."""


@dataclass(frozen=True)
class DecisionContext:
    """Who decided, for the continuation of the turn on the server: the decider, the decide request and the
    conversation the turn continues in."""

    user: Any
    request: Any
    conversation_id: str


@dataclass(frozen=True)
class DecideOutcome:
    """The item after the decision; ``group_complete`` when its group has nothing pending and is not yet used, so the
    caller continues the turn (``continue_after``)."""

    item: PendingDecision
    group_complete: bool = False


@dataclass(frozen=True)
class OpenItems:
    """The open items and when they were read: ``db_now`` the database time they were judged at (naive UTC; None
    when nothing was read), ``read_at`` the reader's monotonic clock at that read (the feed's lapse timer counts from
    it)."""

    items: list[PendingDecision]
    db_now: datetime | None
    read_at: float


class DecisionReader(Protocol):
    """What the conversation stream reads decisions with (``DecisionService``); blocking methods."""

    def open_items(self, conversation: FeedConversation, reader: FeedReader) -> OpenItems: ...

    def _open_read(
        self, repository: ConversationDecisionRepository, conversation_id: str
    ) -> AtDbTime[list[ConversationDecision]]:
        """``open_for``, then the one step its flags ask for and a second read: a legacy pause with calls is promoted
        first (orphans wait for a later read, so promoted rows are never closed), else orphans are closed. A failed
        step is logged and the first read, which already leaves the orphans out, is the answer."""
        read = repository.open_for(conversation_id)
        flags: OpenFlags | None = read.extra
        if flags is None:
            return read
        if flags.legacy_pause_with_calls:
            step, failure = self._promote_legacy, "Promoting a legacy pause"
        elif flags.orphans:
            step, failure = self._end_orphans, "Closing orphaned decisions"
        else:
            return read
        try:
            step(conversation_id)
            return repository.open_for(conversation_id)
        except Exception as e:  # a read never fails on a side effect: it answers with what the first read saw
            logger.warning(f"{failure} failed, reading it as it is. Error: {type(e).__name__}")
            return read

    def closed_since(
        self, conversation: FeedConversation, reader: FeedReader, seen_ids: set[str], db_now: datetime | None = None
    ) -> list[PendingDecision]: ...


class SourceHooks(Protocol):
    display_name: str
    """The requester's shown name when its assistant has none (e.g. ``Assistant``)."""

    def enabled(self) -> bool:
        """Whether the kind is on now; the rows of a kind that is off are neither shown nor decided."""
        ...

    def on_group_complete(self, db: Session, group: list[ConversationDecision]) -> None:
        """Run in the deciding transaction once the group has nothing pending; what it raises rolls the decision back
        (``DecisionNotPending`` for a decision the kind refuses)."""
        ...

    def not_pending_reason(self, row: ConversationDecision) -> str | None:
        """Optional. The reason the row is no longer pending, for the 409 of a decision made on it (e.g. a Clear
        closed it); None for no reason."""
        ...


_HOOKS: dict[str, SourceHooks] = {}


def register(source: str, hooks: SourceHooks) -> None:
    """Register (or replace) the hooks of a kind (``conversation_decisions.source``)."""
    _HOOKS[source] = hooks


def hooks_of(source: str) -> SourceHooks | None:
    return _HOOKS.get(source)


def _enabled(source: str) -> bool:
    hooks = _HOOKS.get(source)
    return hooks is not None and hooks.enabled()


def item_state(row: ConversationDecision, now: datetime | None) -> State:
    """The state a row is shown in at ``now`` (database time, naive UTC): an approved row past its expiry is
    ``expired`` (computed, never written), a used one ``approved``, a cancelled one ``closed``. ``ValueError`` when an
    approved row with an expiry is judged with no time."""
    if lapsed(row, now):
        return "expired"
    if row.state in (DecisionState.APPROVED, DecisionState.CONSUMED):
        return "approved"
    if row.state == DecisionState.CANCELLED:
        return "closed"
    return row.state  # type: ignore[return-value]


@dataclass(frozen=True)
class ResolvedItem:
    """A stored item found by id: its conversation, its kind, the assistant that asked (whose READ the decider
    needs; None when the row names none) and its group."""

    conversation_id: str
    decision_id: str
    source: str
    assistant_id: str | None = None
    group_id: str | None = None


def _owner_of(conversation_id: str) -> str | None:
    from codemie.rest_api.models.conversation import Conversation  # noqa: PLC0415

    found = Conversation.find_owner_ref(conversation_id)
    return found.user_id if found is not None else None


def _assistant_name(assistant_id: str | None) -> str | None:
    from codemie.rest_api.models.assistant import Assistant  # noqa: PLC0415

    assistant = Assistant.find_by_id(assistant_id) if assistant_id else None
    return assistant.name if assistant is not None else None


def _pause_group(conversation_id: str) -> str | None:
    """The group of the conversation's current new-form pause; None with no pause or a legacy one."""
    read = ConversationPauseRepository().get_pending(conversation_id)
    return read.group if read is not None else None


def _promote_legacy(conversation_id: str) -> None:
    """Promote the conversation's legacy pause to the new form (TO-DO-DROP-ITEMS: goes with ``items``)."""
    from codemie.service.conversation_checkpoint_service import ConversationCheckpointService  # noqa: PLC0415

    ConversationCheckpointService().promote_legacy(conversation_id)


def _end_orphans(conversation_id: str) -> None:
    """Cancel the conversation's orphaned assistant decisions (TO-DO-DROP-ITEMS: goes with ``items``)."""
    ConversationPauseRepository().end_orphans(conversation_id)


def _iso(moment: datetime) -> str:
    return (moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)).isoformat()


class DecisionService:
    """Reads and decides a conversation's decisions; every collaborator is injectable. Blocking methods.

    Items are the conversation owner's only; any other reader gets none. Expiry is judged at the database time the
    reads return; an injected ``now`` (tests) overrides it.
    """

    def __init__(  # noqa: PLR0913 - every collaborator is injectable
        self,
        repository: Callable[[], ConversationDecisionRepository] = ConversationDecisionRepository,
        owner_of: Callable[[str], str | None] = _owner_of,
        assistant_name: Callable[[str | None], str | None] = _assistant_name,
        now: Callable[[], datetime] | None = None,
        pause_group: Callable[[str], str | None] = _pause_group,
        promote_legacy: Callable[[str], Any] = _promote_legacy,
        end_orphans: Callable[[str], Any] = _end_orphans,
    ) -> None:
        self._repository = repository
        self._owner_of = owner_of
        self._assistant_name = assistant_name
        self._now = now
        self._pause_group = pause_group
        self._promote_legacy = promote_legacy
        self._end_orphans = end_orphans

    def open_items(self, conversation: FeedConversation, reader: FeedReader) -> OpenItems:
        """What the conversation waits on: its pending rows and its approved ones not used and before their expiry,
        judged at the database time of the read, which the result carries. An assistant row counts only under the
        conversation's current new-form pause; orphans the read reports are closed here (``_open_read``)."""
        if not self._is_owner(conversation, reader):
            return OpenItems([], db_now=None, read_at=time.monotonic())
        read = self._open_read(self._repository(), conversation.id)
        read_at = time.monotonic()
        now = self._at(read.db_now)
        rows = [row for row in read.rows if _enabled(row.source)]
        return OpenItems(self._items(rows, now), db_now=now, read_at=read_at)

    def _open_read(
        self, repository: ConversationDecisionRepository, conversation_id: str
    ) -> AtDbTime[list[ConversationDecision]]:
        """``open_for``, then the one step its flags ask for and a second read: a legacy pause with calls is promoted
        first (orphans wait for a later read, so promoted rows are never closed), else orphans are closed. A failed
        step is logged and the first read, which already leaves the orphans out, is the answer."""
        read = repository.open_for(conversation_id)
        flags: OpenFlags | None = read.extra
        if flags is None:
            return read
        if flags.legacy_pause_with_calls:
            step, failure = self._promote_legacy, "Promoting a legacy pause"
        elif flags.orphans:
            step, failure = self._end_orphans, "Closing orphaned decisions"
        else:
            return read
        try:
            step(conversation_id)
            return repository.open_for(conversation_id)
        except Exception as e:  # a read never fails on a side effect: it answers with what the first read saw
            logger.warning(f"{failure} failed, reading it as it is. Error: {type(e).__name__}")
            return read

    def closed_since(
        self, conversation: FeedConversation, reader: FeedReader, seen_ids: set[str], db_now: datetime | None = None
    ) -> list[PendingDecision]:
        """The items among ``seen_ids`` that left the open set, each with its final state judged at the database time
        of this read; an id with no row of this conversation is ``closed`` at ``db_now`` (the open read's time, else
        this read's)."""
        if not seen_ids or not self._is_owner(conversation, reader):
            return []
        read = self._repository().by_ids(sorted(seen_ids), conversation.id)
        now = self._at(read.db_now)
        found = read.rows
        rows = sorted(
            (row for row in found.values() if not is_open(row, now) and _enabled(row.source)),
            key=lambda row: (row.created_at, row.id),
        )
        gone_at = db_now or now
        gone = [self._gone_item(item_id, gone_at) for item_id in sorted(seen_ids) if item_id not in found]
        return [*self._items(rows, now), *gone]

    def resolve(self, item_id: str) -> ResolvedItem | None:
        """The stored item of ``item_id`` with its conversation; None when unknown, of no conversation or of a kind
        that is off."""
        row = self._repository().get(item_id) if isinstance(item_id, str) and item_id else None
        if row is None or not row.conversation_id or not _enabled(row.source):
            return None
        return ResolvedItem(row.conversation_id, row.id, row.source, row.assistant_id, row.group_id)

    def not_pending_reason(self, item: ResolvedItem) -> str | None:
        """Why the item is no longer pending, when its kind says (``SourceHooks.not_pending_reason`` of its row);
        None when the kind has no hook, the row is gone or the hook gives none."""
        hooks = hooks_of(item.source)
        reason = getattr(hooks, "not_pending_reason", None)
        if reason is None:
            return None
        row = self._repository().get(item.decision_id)
        return reason(row) if row is not None else None

    def decide(self, resolved: ResolvedItem, action: Literal["allow", "deny"], decided_by: str) -> DecideOutcome:
        """Record the decision; ``DecisionNotPending`` when the row is past pending (a same-action repeat on a row not
        yet used answers as the first did, ``group_complete`` when its group is complete) or is an assistant item
        outside the conversation's current new-form pause group, ``DecisionItemNotFound`` when it is gone.

        The pause is read before the decision is recorded: a pause replaced, consumed or ended in between ends or uses
        the item's group, so the record then finds it past pending."""
        to_state = _ACTION_STATES.get(action)
        if to_state is None:
            raise ValueError(f"Unknown decision action: {action}")
        hooks = hooks_of(resolved.source)
        if hooks is None:
            raise DecisionItemNotFound("The decision item is gone")
        if resolved.source == DecisionSource.ASSISTANT and (
            resolved.group_id is None or self._pause_group(resolved.conversation_id) != resolved.group_id
        ):
            raise DecisionNotPending("The decision is not of the conversation's current pause")
        decided = self._repository().decide(
            resolved.decision_id, to_state, decided_by, on_group_complete=hooks.on_group_complete
        )
        if decided.status == "not_found" or decided.row is None:
            raise DecisionItemNotFound("The decision item is gone")
        if decided.status == "conflict":
            raise DecisionNotPending("The decision is no longer pending")
        [item] = self._items([decided.row], self._at(decided.db_now))
        return DecideOutcome(item=item, group_complete=decided.group_complete)

    # --- building ---------------------------------------------------------------------------------------------------

    def _is_owner(self, conversation: FeedConversation, reader: FeedReader) -> bool:
        owner = getattr(conversation, "user_id", None) or self._owner_of(conversation.id)
        return owner is not None and owner == reader.id

    def _at(self, db_now: datetime | None) -> datetime | None:
        """The time to judge at: the injected clock when there is one, else the database time read."""
        return self._now() if self._now is not None else db_now

    def _items(self, rows: Sequence[ConversationDecision], now: datetime | None) -> list[PendingDecision]:
        names: dict[str | None, str | None] = {}
        items: list[PendingDecision] = []
        for row in rows:
            if row.assistant_id not in names:
                names[row.assistant_id] = self._assistant_name(row.assistant_id)
            items.append(to_item(row, now, names[row.assistant_id]))
        return items

    @staticmethod
    def _gone_item(item_id: str, now: datetime) -> PendingDecision:
        return PendingDecision(
            item_id=item_id,
            requested_by=RequestedBy(kind=_UNKNOWN_KIND, id="", name=""),
            card=ToolCallPendingEvent(pending_tool_call_id=item_id, tool_name="", tool_args={}),
            state="closed",
            updated_at=_iso(now),
        )


def to_item(row: ConversationDecision, now: datetime | None, assistant_name: str | None = None) -> PendingDecision:
    """The item of a row at ``now``. The card is the row's stored one, else built from the row (id, action, subject);
    the preview is redacted (every string masked) and dropped when too deep to redact."""
    state = item_state(row, now)
    stored = row.ref("card")
    card = (
        ToolCallPendingEvent.model_validate(stored)
        if isinstance(stored, dict)
        else ToolCallPendingEvent(pending_tool_call_id=row.id, tool_name=row.action, tool_args=row.subject or {})
    )
    hooks = hooks_of(row.source)
    return PendingDecision(
        item_id=row.id,
        requested_by=RequestedBy(
            kind=row.source,
            id=row.assistant_id or row.session_id or "",
            name=assistant_name or getattr(hooks, "display_name", None) or row.source,
        ),
        card=card,
        access=row.access if row.access in ("read", "write") else "unknown",  # type: ignore[arg-type]
        preview=_preview(row.preview),
        state=state,
        turn_index=row.turn_index,
        updated_at=_iso(_updated_at(row, state)),
        expires_at=_iso(row.expires_at) if row.expires_at is not None and state in ("pending", "approved") else None,
    )


def _updated_at(row: ConversationDecision, state: str) -> datetime:
    """When the item last changed: the lapse for a lapsed approval, else the decision, else the request."""
    if state == "expired" and row.state == DecisionState.APPROVED and row.expires_at is not None:
        return row.expires_at
    return row.decided_at or row.created_at


def _preview(preview: Any) -> str | None:
    if not isinstance(preview, dict):
        return None
    try:
        masked = redact_values(preview)
    except RecursionError:
        return None
    return json.dumps(masked, separators=(",", ":"), sort_keys=True)
