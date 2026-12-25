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

"""The history reference pairs of a CodeMinion session, written after the commit of an input event.

``HistoryPairWriter.write(session_id)`` (sync; one worker thread) makes the session's chat hold a User and an
Assistant reference entry for every user input of the session (``codeminion_turn_materializer``: the first message,
each ``user.message`` and each ``user.answer``; a session with no input event has one entry on the virtual input 0,
written once an event of an opening kind exists). Both entries carry ``history_ref`` ``{kind: codeminion, ref:
"<session>:<input ordinal>"}`` and a ``date`` (the input event's store time); the User entry carries the input text
(the materializer replaces it on read). No turn content is written: the materializer expands the pair on read.

Position. The pair takes the chat's next ``history_index`` (``Conversation.next_history_index``, the rule the
conversation service numbers a saved turn by), under the row lock (the session row is read FOR SHARE just
before it, so a Clear is seen or waited for); the input's identity lives only in the reference.
A pair whose one role is held gets the other role at the held entry's index.

Deletes. A deleted reference entry leaves its reference in ``conversations.history_tombstones``; the writer never
puts a tombstoned input back, so a deleted exchange stays deleted.

Under the conversation lock (``ConversationLockPort``; held elsewhere: nothing is done, the schedule retries) the
chat row is re-read raw (``SELECT … FOR UPDATE``, never through the expanding loader) and only the missing references
are appended, so a re-run adds nothing. The same write names an unnamed chat from the first input's text, puts the
session's assistant first in ``assistant_ids`` and skips a finished chat (as the copier treats that 409 as permanent)
or a chat that is not the session owner's chat of its assistant.

``PairScheduler`` is what the commit hook (``wake.install_pairs``) calls on the loop with the committed session ids
(and the turn boundaries the commit inserted): one task per session at a time, a commit during a write runs it once
more, a lock held elsewhere is retried a few times. After the session's pair write it runs the turn-end step
(``turn_end.TurnEndStep``) once per inserted boundary; a boundary whose step failed or stayed held is queued again and
retried after ``defer_delay``, up to ``deferrals`` times, then given up (logged). Nothing raises into the committing
path; failures log ids and the exception type only. The reconcile repair re-adds a pair this misses and re-runs a turn
end that has no done marker (given up here, or never scheduled: a restart, no schedule installed).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy import Engine, select
from sqlmodel import Session

from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.core.constants import ChatRole
from codemie.repository.codeminions_turn_boundaries import ENTRY_OPENING_KINDS, TURN_END, expected_roles
from codemie.rest_api.models.codeminions import CodeMinionsSession, CodeMinionsSessionEvent
from codemie.service.codeminions.event_kinds import AGENT_UPDATE, APPROVAL_REQUESTED, BACKGROUND_TURN_STARTED
from codemie.service.codeminions.sessions.session_model import is_after_clear
from codemie.service.codeminions.sessions.user_kinds import AGENT_QUESTION, USER_ANSWER, USER_MESSAGE
from codemie.service.codeminions_chat.codeminion_turn_materializer import (
    CODEMINION_REF_KIND,
    entry_keys,
    input_ref,
    input_text,
)

if TYPE_CHECKING:
    from codemie.repository.codeminions_turn_boundaries import Boundary
    from codemie.rest_api.models.conversation import Conversation, GeneratedMessage

# The kinds that show a session with no input event has started its virtual entry.
OPENING_KINDS: tuple[str, ...] = (
    USER_MESSAGE,
    USER_ANSWER,
    BACKGROUND_TURN_STARTED,
    AGENT_UPDATE,
    AGENT_QUESTION,
    APPROVAL_REQUESTED,
    TURN_END,
)
_ROLES = (ChatRole.USER, ChatRole.ASSISTANT)
# Sessions whose present input count is remembered; past it the memo starts over (a miss costs one history read).
_MEMO_MAX = 10_000

_E = CodeMinionsSessionEvent


class ConversationLockPort(Protocol):
    def acquire(self, conversation_id: str) -> AbstractContextManager[bool]: ...


class PairOutcome(StrEnum):
    WRITTEN = "written"
    ALREADY_WRITTEN = "already_written"  # the history holds (or tombstones) every present input's pair
    UNCHANGED = "unchanged"  # no new input since this writer's last write
    NO_TURN = "no_turn"
    NO_CHAT = "no_chat"  # no session, no chat id, or the chat is gone
    FINISHED = "finished"
    NOT_OWNER = "not_owner"
    HELD_ELSEWHERE = "held_elsewhere"


class HistoryPairWriter:
    """Writes missing reference pairs; ``engine`` is the events' engine (None: the application engine)."""

    def __init__(
        self,
        events: Any,
        sessions: Callable[[str], CodeMinionsSession | None],
        lock: ConversationLockPort,
        *,
        engine: Engine | None = None,
    ) -> None:
        self._events = events
        self._sessions = sessions
        self._lock = lock
        self._engine = engine
        self._seen: dict[str, int] = {}

    def write(self, session_id: str, *, force: bool = False) -> PairOutcome:
        """Append the pairs the session's chat misses; ``force`` ignores what this writer already wrote."""
        inputs, kinds = self._present_inputs_with_kinds(session_id)
        if not inputs:
            return PairOutcome.NO_TURN
        if not force and self._seen.get(session_id, 0) >= len(inputs):
            return PairOutcome.UNCHANGED
        session = self._sessions(session_id)
        if session is None or not session.conversation_id:
            return PairOutcome.NO_CHAT
        with self._lock.acquire(session.conversation_id) as held:
            if not held:
                return PairOutcome.HELD_ELSEWHERE
            outcome = self._append(session, inputs, kinds)
        if outcome in (PairOutcome.WRITTEN, PairOutcome.ALREADY_WRITTEN, PairOutcome.FINISHED, PairOutcome.NOT_OWNER):
            self._remember(session_id, len(inputs))
        return outcome

    def present_inputs(self, session_id: str) -> list[int]:
        """The ordinals of the session's inputs that have an entry: its input events, or the virtual input 0 once a
        session with none has an opening event; empty when nothing has started."""
        return self._present_inputs_with_kinds(session_id)[0]

    def _present_inputs_with_kinds(self, session_id: str) -> tuple[list[int], dict[int, str]]:
        markers = self._events.markers([session_id], ENTRY_OPENING_KINDS)
        inputs = entry_keys(markers)
        kinds = {marker.ordinal: marker.kind for marker in markers if marker.kind in ENTRY_OPENING_KINDS}
        if inputs[0] != 0:
            return inputs, kinds
        with get_session(self._engine) as db:
            started = _opening_event(db, session_id, 0) is not None
        return (inputs if started else inputs[1:]), kinds

    def _remember(self, session_id: str, present: int) -> None:
        if len(self._seen) >= _MEMO_MAX:
            self._seen.clear()
        self._seen[session_id] = present

    def _append(
        self, session: CodeMinionsSession, inputs: Sequence[int], kinds: Mapping[int, str] | None = None
    ) -> PairOutcome:
        from codemie.rest_api.models.conversation import Conversation  # noqa: PLC0415 - keeps the chat models lazy

        with Session(Conversation.get_engine()) as db:
            # A Clear locks the session row before the chat row: read the session row FOR SHARE first (a Clear in
            # flight is waited for, one done is seen), then lock the chat row; judge every input by that session row.
            statement = select(CodeMinionsSession).where(CodeMinionsSession.id == session.id).with_for_update(read=True)
            session = db.exec(statement).scalars().first()
            if session is None or not session.conversation_id:
                return PairOutcome.NO_CHAT
            statement = select(Conversation).where(Conversation.id == session.conversation_id).with_for_update()
            conversation = db.exec(statement).scalars().first()
            refused = chat_refusal(conversation, session)
            if refused is not None:
                return refused
            history = list(conversation.history or [])
            held = held_refs(history)
            gone = tombstoned_refs(conversation.history_tombstones)
            missing = [
                ordinal
                for ordinal in inputs
                if _is_missing(session, ordinal, held, gone, expected_roles(kinds.get(ordinal) if kinds else None))
            ]
            if not missing:
                return PairOutcome.ALREADY_WRITTEN
            added = _pairs(db, session, missing, held, Conversation.next_history_index(history))
            conversation.history = [*history, *added]
            _name_unnamed(conversation, added)
            _list_assistant(conversation, session.assistant_id)
            conversation.update_date = datetime.now()
            db.add(conversation)
            db.commit()
        return PairOutcome.WRITTEN


def _is_missing(
    session: CodeMinionsSession,
    ordinal: int,
    held: Mapping[tuple[str, ChatRole], int | None],
    gone: Collection[str],
    roles: Sequence[ChatRole] = _ROLES,
) -> bool:
    """Whether the input at ``ordinal`` still needs its expected roles: after the last Clear, not tombstoned, a role
    not held."""
    ref = input_ref(session.id, ordinal)  # an input before the last Clear is not written back
    return is_after_clear(session, ordinal) and ref not in gone and any((ref, role) not in held for role in roles)


def _conversation_row(session: CodeMinionsSession) -> Conversation | None:
    """The session's chat row, read raw (no lock, never through the expanding loader)."""
    from codemie.rest_api.models.conversation import Conversation  # noqa: PLC0415 - keeps the chat models lazy

    with Session(Conversation.get_engine()) as db:
        statement = select(Conversation).where(Conversation.id == session.conversation_id)
        return db.exec(statement).scalars().first()


def awaits_ref(session: CodeMinionsSession, ordinal: int, kind: str | None = None) -> bool:
    """Whether the pair writer will still write the input at ``ordinal`` into the session's chat: the chat takes the
    session's entries (``chat_refusal``) and the input's expected roles are missing (the rule of ``_append``)."""
    conversation = _conversation_row(session)
    if chat_refusal(conversation, session) is not None:
        return False
    return _is_missing(
        session,
        ordinal,
        held_refs(conversation.history or []),
        tombstoned_refs(conversation.history_tombstones),
        expected_roles(kind),
    )


def held_refs(history: Sequence[GeneratedMessage]) -> dict[tuple[str, ChatRole], int | None]:
    """``(ref, role) -> history_index`` of the ``codeminion`` reference entries in ``history``."""
    held: dict[tuple[str, ChatRole], int | None] = {}
    for message in history:
        ref = message.history_ref
        if ref is not None and ref.kind == CODEMINION_REF_KIND:
            held[(ref.ref, ChatRole(message.role))] = message.history_index
    return held


def tombstoned_refs(tombstones: Sequence[Any] | None) -> set[str]:
    """The ``codeminion`` refs among a chat's tombstones (``{kind, ref}`` dumps)."""
    return {
        item.get("ref")
        for item in tombstones or []
        if isinstance(item, dict) and item.get("kind") == CODEMINION_REF_KIND and isinstance(item.get("ref"), str)
    }


def chat_refusal(conversation: Conversation | None, session: CodeMinionsSession) -> PairOutcome | None:
    """Why the session's entries are not written into ``conversation`` (gone, finished, or not the session owner's
    chat of its assistant), or None when they are."""
    if conversation is None:
        return PairOutcome.NO_CHAT
    if conversation.finished_at:
        return PairOutcome.FINISHED
    if conversation.user_id != session.user_id or conversation.initial_assistant_id != session.assistant_id:
        return PairOutcome.NOT_OWNER
    return None


def _opening_event(db: Session, session_id: str, after: int) -> CodeMinionsSessionEvent | None:
    """The first event of an opening kind after ordinal ``after``. The events live in the chat's database, so the
    chat transaction may read them (one connection, no second transaction)."""
    statement = (
        select(_E)
        .where(_E.session_id == session_id, _E.ordinal > after, _E.kind.in_(OPENING_KINDS))
        .order_by(_E.ordinal)
        .limit(1)
    )
    return db.exec(statement).scalars().first()


def _pairs(
    db: Session,
    session: CodeMinionsSession,
    ordinals: Sequence[int],
    held: Mapping[tuple[str, ChatRole], int | None],
    index: int,
) -> list[GeneratedMessage]:
    """The missing roles of each input's entry, in input order, each new entry at the next position, dated by its
    input event (the virtual input: by the session's first opening event)."""
    rows = {row.ordinal: row for row in _input_events(db, session.id, ordinals)}
    entries: list[GeneratedMessage] = []
    for ordinal in ordinals:
        ref = input_ref(session.id, ordinal)
        row = rows.get(ordinal) or (_opening_event(db, session.id, 0) if ordinal == 0 else None)
        roles = expected_roles(row.kind if ordinal > 0 and row is not None else None)
        date, text = _pair_date_and_text(session, row)
        names = _attachment_names(row)
        held_index = next((held[(ref, role)] for role in roles if (ref, role) in held), None)
        position = held_index if held_index is not None else index
        if held_index is None:
            index += 1
        entries.extend(_missing_roles(ref, held, _PairEntry(text, position, date, names), roles))
    return entries


def _pair_date_and_text(session: CodeMinionsSession, row: CodeMinionsSessionEvent | None) -> tuple[datetime, str]:
    """The date and user text of one input's pair, from its event ``row`` (None: now, and the session's task)."""
    # Stored naive UTC; history dates are aware UTC.
    date = row.stored_at.replace(tzinfo=UTC) if row is not None else datetime.now(UTC)
    is_input = row is not None and row.kind in ENTRY_OPENING_KINDS
    text = input_text(row.kind, row.payload) if is_input else session.task or ""
    return date, text


def _attachment_names(row: CodeMinionsSessionEvent | None) -> list[str]:
    """The attachments the user sent with an input, kept on its stored event; none for any other event."""
    payload = row.payload if row is not None and row.kind in ENTRY_OPENING_KINDS else None
    names = payload.get("file_names") if isinstance(payload, dict) else None
    return [name for name in names if isinstance(name, str)] if isinstance(names, list) else []


@dataclass(frozen=True)
class _PairEntry:
    """What one input's pair is made of: the user's text, its position and date, and the attachments it shows."""

    text: str
    position: int
    date: datetime
    file_names: list[str] = field(default_factory=list)


def _missing_roles(
    ref: str,
    held: Mapping[tuple[str, ChatRole], int | None],
    entry: _PairEntry,
    roles: Sequence[ChatRole] = _ROLES,
) -> list[GeneratedMessage]:
    """The roles of ``ref``'s entry that ``held`` lacks, at the entry's position; the user's entry shows its files."""
    from codemie.rest_api.models.conversation import GeneratedMessage, HistoryRef  # noqa: PLC0415

    history_ref = HistoryRef(kind=CODEMINION_REF_KIND, ref=ref)
    return [
        GeneratedMessage(
            role=role,
            message=entry.text if role == ChatRole.USER else None,
            file_names=entry.file_names if role == ChatRole.USER and entry.file_names else None,
            history_index=entry.position,
            date=entry.date,
            history_ref=history_ref,
        )
        for role in roles
        if (ref, role) not in held
    ]


def _input_events(db: Session, session_id: str, ordinals: Collection[int]) -> list[CodeMinionsSessionEvent]:
    real = [ordinal for ordinal in ordinals if ordinal > 0]
    if not real:
        return []
    statement = select(_E).where(_E.session_id == session_id, _E.ordinal.in_(real))
    return list(db.exec(statement).scalars().all())


def _name_unnamed(conversation: Conversation, added: Sequence[GeneratedMessage]) -> None:
    """An unnamed chat takes its first input's text, truncated as the conversation service names a chat."""
    if conversation.conversation_name:
        return
    first = next((m for m in added if m.role == ChatRole.USER and m.message), None)
    if first is not None:
        # heavy, lazy
        from codemie.service.conversation_service import ConversationService  # noqa: PLC0415

        conversation.conversation_name = ConversationService._truncate_name(first.message)


def _list_assistant(conversation: Conversation, assistant_id: str | None) -> None:
    """The session's assistant first in ``assistant_ids``, as a saved turn puts the active assistant."""
    if not assistant_id:
        return
    conversation.assistant_ids = [assistant_id, *(a for a in conversation.assistant_ids or [] if a != assistant_id)]


class _Writer(Protocol):
    def write(self, session_id: str) -> PairOutcome: ...


class _TurnEnd(Protocol):
    def handle(self, session_id: str, boundary: Boundary) -> StrEnum: ...


class PairScheduler:
    """Runs the writer for committed session ids on the loop it is called on, then the turn-end step (``turn_end``)
    for each turn boundary a commit inserted; never raises to the caller."""

    # the writer, the turn-end step and their retry and deferral settings
    def __init__(  # noqa: PLR0913
        self,
        writer: _Writer,
        *,
        turn_end: _TurnEnd | None = None,
        retries: int = 5,
        retry_delay: float = 0.2,
        deferrals: int = 3,
        defer_delay: float = 30.0,
    ) -> None:
        self._writer = writer
        self._turn_end = turn_end
        self._retries = retries
        self._retry_delay = retry_delay
        self._deferrals = deferrals
        self._defer_delay = defer_delay
        self._running: dict[str, asyncio.Task[None]] = {}
        self._again: set[str] = set()
        self._ends: dict[str, list[Boundary]] = {}
        self._deferred: dict[tuple[str, int], int] = {}

    def __call__(self, session_ids: Collection[str], turn_ends: Mapping[str, Sequence[Boundary]] | None = None) -> None:
        if self._turn_end is not None:
            for session_id, ended in (turn_ends or {}).items():
                self._ends.setdefault(session_id, []).extend(ended)
        for session_id in session_ids:
            if session_id in self._running:
                self._again.add(session_id)
                continue
            self._running[session_id] = asyncio.get_running_loop().create_task(self._run(session_id))

    async def idle(self) -> None:
        """Wait until no write is running or queued (tests, shutdown)."""
        while self._running:
            await asyncio.gather(*list(self._running.values()), return_exceptions=True)

    async def _run(self, session_id: str) -> None:
        try:
            while True:
                self._again.discard(session_id)
                await self._retrying("history pair write", session_id, self._writer.write)
                for boundary in self._ends.pop(session_id, []):
                    done = await self._retrying("turn-end step", session_id, self._turn_end.handle, boundary)
                    self._settle_boundary(session_id, boundary, done)
                if session_id not in self._again:
                    return
        finally:
            self._running.pop(session_id, None)

    def _settle_boundary(self, session_id: str, boundary: Boundary, done: bool) -> None:
        """Forget a boundary whose step ran; queue a failed one again after ``defer_delay``, or give it up once its
        deferrals are spent."""
        key = (session_id, boundary.ordinal)
        if done:
            self._deferred.pop(key, None)
            return
        tries = self._deferred.get(key, 0) + 1
        if tries > self._deferrals:
            self._deferred.pop(key, None)
            logger.warning(f"CodeMinions turn-end step given up: session={session_id} ordinal={boundary.ordinal}")
            return
        self._deferred[key] = tries
        asyncio.get_running_loop().call_later(self._defer_delay, self, [session_id], {session_id: [boundary]})

    async def _retrying(self, what: str, session_id: str, step: Callable[..., StrEnum], *args: Any) -> bool:
        """Run ``step`` in a worker thread, again while the chat is held elsewhere (a few times); whether it ran."""
        for attempt in range(self._retries + 1):
            try:
                outcome = await asyncio.to_thread(step, session_id, *args)
            except Exception as exc:
                logger.warning(f"CodeMinions {what} failed: session={session_id} {type(exc).__name__}")
                return False
            if outcome != PairOutcome.HELD_ELSEWHERE:
                return True
            if attempt < self._retries:
                await asyncio.sleep(self._retry_delay)
        logger.info(f"CodeMinions {what} skipped, chat held elsewhere: session={session_id}")
        return False
