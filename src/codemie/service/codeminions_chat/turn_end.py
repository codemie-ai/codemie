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

"""What a CodeMinion turn reports when it ends, as a saved assistant turn does on completion.

``TurnEndStep.handle(session_id, boundary)`` (sync; a worker thread) runs once per turn boundary (``is_boundary``):
the event repository marks the boundaries a commit inserted (a re-sent boundary is not inserted), the commit hook hands
them to the pair schedule (``history_pairs.PairScheduler``), which runs this step after the session's pair write.

A turn whose step has run to the end has a done marker (``codeminions_turn_ends``, one row per (session, turn index)),
written only after every part succeeded: the file names, the cost settlement and the metrics. A turn with no marker
(the step failed, stayed held, was given up, or its commit never reached a schedule) is re-run by the reconciler's
history pairs step (``history_repair.HistoryPairRepair``, through ``repair``). The marker is checked again under the
conversation lock every runner of the turn (the schedule, the reconciler, any process) takes, so a turn whose step ran
is never settled or reported again; a run that failed part way leaves no marker and runs whole again, which the parts
allow: the file names and the metrics row are rewritten to the same value and the settlement is keyed by the turn id
(a turn the ledger settled is no longer pending). A finished chat, one that is not the session owner's, a gone chat
or a gone owner reports nothing and is marked done: there is nothing to retry.

Under the conversation lock (held elsewhere: nothing is done, the schedule retries) the chat row is re-read raw and the
turn's id is appended to the ``turn_ids`` of the Assistant reference entry of the history entry that holds the turn's
boundary (``request_id`` keeps the entry's first turn; the entry is billed as the sum of its turns, each turn on that
entry only, whatever number of entries the turn spans), with the names of the files the
turn's tools published into the workspace (``file_names``). Then the chat is loaded without expanding its references
(``content=False``: only the cost fields), the pending turns the ledger has final figures for are settled in memory
(a reference entry's money is never stored, so the metrics row would otherwise lose a settled CodeMinion turn on every
recompute), and the conversation service sends the conversation,
routing and Headroom metrics and upserts the ``ConversationMetrics`` row, as for a saved turn. A finished chat, or one
that is not the session owner's chat of its assistant, reports nothing (``history_pairs.chat_refusal``).
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import Engine, select
from sqlmodel import Session

from codemie.configs.logger import logger
from codemie.core.constants import ChatRole
from codemie.repository.codeminions_turn_boundaries import ENTRY_OPENING_KINDS, TURN_BOUNDARY_KINDS
from codemie.repository.codeminions_turn_end_repository import CodeMinionsTurnEndRepository
from codemie.service.codeminions.sessions.session_model import session_model
from codemie.service.codeminions_chat.codeminion_turn_materializer import (
    CODEMINION_REF_KIND,
    entry_extents,
    input_ref,
    span_of,
)
from codemie.service.codeminions_chat.history_pairs import ConversationLockPort, chat_refusal
from codemie.service.codeminions_chat.history_repair import missing_turn_ids

if TYPE_CHECKING:
    from codemie.repository.codeminions_turn_boundaries import Boundary
    from codemie.rest_api.models.codeminions import CodeMinionsSession
    from codemie.rest_api.models.conversation import Conversation
    from codemie.rest_api.security.user import User


@dataclass(frozen=True)
class _Recorded:
    """What recording a turn gave: why the chat takes nothing (None: it was recorded) and the turn's model."""

    refused: TurnEndOutcome | None
    model: str | None


class TurnEndOutcome(StrEnum):
    SENT = "sent"
    ALREADY_SENT = "already_sent"
    NO_CHAT = "no_chat"  # no session, no chat id, or the chat is gone
    NO_TURN = "no_turn"  # the boundary is not among the session's finished turns
    NO_OWNER = "no_owner"  # the session's user or assistant is gone
    FINISHED = "finished"
    NOT_OWNER = "not_owner"
    HELD_ELSEWHERE = "held_elsewhere"


def _load_user(user_id: str) -> User | None:
    from codemie.clients.postgres import get_session  # noqa: PLC0415
    from codemie.service.user.user_by_id_loader import load_user_by_id  # noqa: PLC0415

    with get_session() as db:
        return load_user_by_id(db, user_id).user


def _load_assistant(assistant_id: str) -> Any | None:
    # heavy, lazy
    from codemie.rest_api.models.assistant import Assistant  # noqa: PLC0415

    return Assistant.find_by_id(assistant_id)


def _load_chat(conversation_id: str) -> Conversation | None:
    from codemie.rest_api.models.conversation import Conversation  # noqa: PLC0415 - keeps the chat models lazy

    return Conversation.find_by_id(conversation_id, content=False)


def _settle(conversation: Conversation) -> None:
    from codemie.core.event_loop import run_coroutine_blocking  # noqa: PLC0415

    # heavy, lazy
    from codemie.service.conversation_service import ConversationService  # noqa: PLC0415

    run_coroutine_blocking(
        ConversationService.settle_pending_turns(conversation), on_timeout="CodeMinion turn-end cost settlement"
    )


class TurnEndStep:
    """Reports one ended turn; ``engine`` is the events' engine (None: the application engine), which also holds the
    done markers (``markers``)."""

    # the repositories, the lock and the injectable loaders
    def __init__(  # noqa: PLR0913
        self,
        events: Any,
        sessions: Callable[[str], CodeMinionsSession | None],
        lock: ConversationLockPort,
        *,
        users: Callable[[str], User | None] = _load_user,
        assistants: Callable[[str], Any | None] = _load_assistant,
        chats: Callable[[str], Conversation | None] = _load_chat,
        settle: Callable[[Conversation], None] = _settle,
        markers: CodeMinionsTurnEndRepository | None = None,
        engine: Engine | None = None,
    ) -> None:
        self._events = events
        self._sessions = sessions
        self._lock = lock
        self._users = users
        self._assistants = assistants
        self._chats = chats
        self._settle = settle
        self._markers = markers or CodeMinionsTurnEndRepository(engine)
        self._engine = engine

    def handle(self, session_id: str, boundary: Boundary) -> TurnEndOutcome:  # noqa: PLR0911  # one early return per distinct outcome
        session = self._sessions(session_id)
        if session is None or not session.conversation_id:
            return TurnEndOutcome.NO_CHAT
        turns = self._events.finished_turns(session_id)
        turn_index = next((index for index, turn in enumerate(turns) if turn.ordinal == boundary.ordinal), None)
        if turn_index is None:
            return TurnEndOutcome.NO_TURN
        if self._markers.is_done(session_id, turn_index):
            return TurnEndOutcome.ALREADY_SENT
        user = self._users(session.user_id) if session.user_id else None
        assistant = self._assistants(session.assistant_id) if session.assistant_id else None
        if user is None or assistant is None:
            logger.info(f"CodeMinion turn end not reported, owner gone: session={session_id}")
            self._markers.mark(session_id, turn_index)
            return TurnEndOutcome.NO_OWNER
        with self._lock.acquire(session.conversation_id) as held:
            if not held:
                return TurnEndOutcome.HELD_ELSEWHERE
            # Again under the lock: another runner may have finished the turn since the first look.
            if self._markers.is_done(session_id, turn_index):
                return TurnEndOutcome.ALREADY_SENT
            outcome = self._report(session, user, assistant, boundary)
            self._markers.mark(session_id, turn_index)
        return outcome

    def repair(self, session_id: str) -> list[TurnEndOutcome | None]:
        """Run the step for every finished turn of the session that has no done marker (the reconciler); a turn whose
        step fails (None) is logged and left for the next pass without holding up the later turns."""
        done = self._markers.done_turns(session_id)
        outcomes: list[TurnEndOutcome | None] = []
        for index, turn in enumerate(self._events.finished_turns(session_id)):
            if index in done:
                continue
            try:
                outcomes.append(self.handle(session_id, turn))
            except Exception as exc:
                failure = type(exc).__name__
                logger.warning(f"CodeMinion turn end repair failed: session={session_id} turn={index} {failure}")
                outcomes.append(None)
        return outcomes

    def restore_turn_ids(self, session_id: str) -> bool:
        """Record again, on the Assistant reference entry holding its turn end, every turn id a whole-history write
        dropped (``history_repair.missing_turn_ids``), done marker or not; under the conversation lock, on a raw
        re-read under ``FOR UPDATE``. Idempotent (``_turn_ids_update``). Whether the chat changed."""
        from codemie.rest_api.models.conversation import Conversation  # noqa: PLC0415 - keeps the chat models lazy

        session = self._sessions(session_id)
        if session is None or not session.conversation_id:
            return False
        markers = self._events.markers([session_id], (*ENTRY_OPENING_KINDS, *TURN_BOUNDARY_KINDS))
        pairing = self._events.pairings([session_id])[session_id]
        with self._lock.acquire(session.conversation_id) as held, Session(Conversation.get_engine()) as db:
            if not held:
                return False
            statement = select(Conversation).where(Conversation.id == session.conversation_id).with_for_update()
            conversation = db.exec(statement).scalars().first()
            if chat_refusal(conversation, session) is not None:
                return False
            history = list(conversation.history or [])
            missing = missing_turn_ids(history, conversation.history_tombstones, session_id, markers, pairing)
            refs = {input_ref(session_id, key): turn_ids for key, turn_ids in missing.items()}
            changed = False
            for position, message in enumerate(history):
                held_ref = message.history_ref
                if not (held_ref is not None and held_ref.kind == CODEMINION_REF_KIND and held_ref.ref in refs):
                    continue
                if message.role != ChatRole.ASSISTANT:
                    continue
                restored = message
                for turn_id in refs[held_ref.ref]:
                    restored = restored.model_copy(update=_turn_ids_update(restored, turn_id))
                # A new entry, not an in-place edit: the row compares the old and new history to see a change.
                history[position] = restored
                changed = True
            if changed:
                conversation.history = history
                db.add(conversation)
                db.commit()
        return changed

    def done_counts(self, session_ids: Collection[str]) -> dict[str, int]:
        """How many turns of each session have their turn end done (absent: none)."""
        return self._markers.done_counts(session_ids)

    def _report(self, session: CodeMinionsSession, user: User, assistant: Any, boundary: Boundary) -> TurnEndOutcome:
        """Every part of the turn end, under the conversation lock; raises when one fails."""
        turn_id = boundary.turn_id
        default_model = getattr(assistant, "llm_model_type", None)
        self._mirror_files(session, user, boundary)
        recorded = self._record_turn(session, user, boundary, self._reported_model(session, boundary), default_model)
        if recorded.refused is not None:
            return recorded.refused
        conversation = self._chats(session.conversation_id)
        if conversation is None:
            return TurnEndOutcome.NO_CHAT
        self._settle(conversation)
        _send_metrics(user, assistant, conversation, turn_id, recorded.model or default_model)
        return TurnEndOutcome.SENT

    def _reported_model(self, session: CodeMinionsSession, boundary: Boundary) -> str | None:
        """The model the host reported on this turn's ``agent.turn_end`` (None: it reported none, or the boundary is
        not a turn end, or an older host did not send it)."""
        try:
            model = self._events.payload_text(session.id, boundary.ordinal, "model")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Model of the turn not read: {type(exc).__name__}")
            return None
        return model if isinstance(model, str) else None

    def _mirror_files(self, session: CodeMinionsSession, user: User, boundary: Boundary) -> None:
        """AC2, AC3d: the sandbox's file events of the turn are applied to the workspace before the turn's file cards
        are made, here under the turn end, so they are mirrored with no stream open and the cards never miss a file."""
        # heavy, lazy
        from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository  # noqa: PLC0415
        from codemie.service.codeminions_chat.workspace_sync import mirror_turn_events  # noqa: PLC0415

        try:
            workspace = AgentWorkspaceRepository().get_by_conversation_for_user(session.conversation_id, user.id)
            if workspace is None:
                return
            turns = self._events.finished_turns(session.id)
            earlier = [turn.ordinal for turn in turns if turn.ordinal < boundary.ordinal]
            mirror_turn_events(self._events, session.id, workspace.id, max(earlier, default=0), boundary.ordinal)
        except Exception as exc:  # noqa: BLE001 - the turn end is reported whatever the mirror does
            logger.warning(f"Workspace files of the turn not mirrored: {type(exc).__name__}")

    def _record_turn(  # noqa: PLR0913
        self,
        session: CodeMinionsSession,
        user: User,
        boundary: Boundary,
        reported_model: str | None = None,
        default_model: str | None = None,
    ) -> _Recorded:
        """Append the turn's id to, and put the published file names on, the Assistant
        reference entry of the history entry that holds the boundary (a raw re-read under ``FOR UPDATE``). The model
        is the one the host reported (``reported_model``), else the model of the input the turn was sent with
        (``session_model``: it stays even when the chat's pick changed while the turn ran), else ``default_model``; it
        is returned for the turn's metrics and not stored on the entry. Returns why the chat takes nothing, or None,
        and the turn's model."""
        from codemie.rest_api.models.conversation import Conversation  # noqa: PLC0415 - keeps the chat models lazy

        # heavy, lazy
        from codemie.service.conversation_service import ConversationService  # noqa: PLC0415

        markers = self._events.markers([session.id], (*ENTRY_OPENING_KINDS, *TURN_BOUNDARY_KINDS))
        pairing = self._events.pairings([session.id])[session.id]
        span = span_of(entry_extents(markers, pairing), boundary.ordinal)
        if span is None:
            return _Recorded(None, reported_model or session.model or default_model)
        ref = input_ref(session.id, span.key)
        with self._events.unit_of_work() as db:
            sent_model = session_model(db, session, span.key)
        with Session(Conversation.get_engine()) as db:
            statement = select(Conversation).where(Conversation.id == session.conversation_id).with_for_update()
            conversation = db.exec(statement).scalars().first()
            refused = chat_refusal(conversation, session)
            if refused is not None:
                return _Recorded(TurnEndOutcome(refused.value), None)
            model = reported_model or sent_model or default_model
            history = list(conversation.history or [])
            self._reference_turn_files(conversation, user.id, boundary.turn_id, _turn_started_at(history, ref))
            names = ConversationService.turn_generated_file_names(conversation.id, user.id, boundary.turn_id)
            position = _reference_entry_position(history, ref)
            if position is not None:
                message = history[position]
                update = _entry_update(message, boundary.turn_id, names)
                if not all(getattr(message, key) == value for key, value in update.items()):
                    # A new entry, not an in-place edit: the row compares the old and new history to see a change.
                    history[position] = message.model_copy(update=update)
                    conversation.history = history
                    db.add(conversation)
                    db.commit()
        return _Recorded(None, model)

    @staticmethod
    def _reference_turn_files(conversation: Conversation, user_id: str, turn_id: str | None, started_at: Any) -> None:
        """D19: the sandbox's workspace-folder files of the turn get artifact references, so the turn's file cards
        list them. Idempotent per path. A failure is logged and the turn is kept."""
        if turn_id is None or started_at is None:
            return
        # heavy, lazy
        from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository  # noqa: PLC0415
        from codemie.service.codeminions_chat.workspace_sync import create_turn_references  # noqa: PLC0415

        try:
            repository = AgentWorkspaceRepository()
            workspace = repository.get_by_conversation_for_user(conversation.id, user_id)
            if workspace is None:
                return
            create_turn_references(repository, workspace.id, turn_id, started_at)
        except Exception:
            logger.exception(f"Could not record the workspace files of turn {turn_id}")


def _to_naive_utc(started: datetime) -> datetime:
    return started.astimezone(UTC).replace(tzinfo=None) if started.tzinfo else started


def _paired_user_date(history: list[Any], position: int, ref: str, msg_index: Any) -> datetime | None:
    for earlier in reversed(history[:position]):
        if earlier.role != ChatRole.USER or earlier.date is None:
            continue
        earlier_ref = getattr(earlier, "history_ref", None)
        if earlier_ref is not None and earlier_ref.kind == CODEMINION_REF_KIND and earlier_ref.ref != ref:
            return None
        earlier_index = getattr(earlier, "history_index", None)
        if msg_index is not None and earlier_index is not None and earlier_index != msg_index:
            return None
        return _to_naive_utc(earlier.date)
    return None


def _turn_started_at(history: list[Any], ref: str) -> datetime | None:
    """When the turn began: the date of the paired user message just before the entry that holds the turn's reference,
    falling back to the Assistant entry's own date (for Assistant-only entries such as background turns), in naive
    UTC; None when no such entry exists."""
    position = _reference_entry_position(history, ref)
    if position is None:
        return None
    message = history[position]
    paired = _paired_user_date(history, position, ref, getattr(message, "history_index", None))
    if paired is not None:
        return paired
    return _to_naive_utc(message.date) if message.date is not None else None


def _reference_entry_position(history: list[Any], ref: str) -> int | None:
    """The position of the Assistant reference entry of the input ``ref`` in the history (None: there is none)."""
    for position, message in enumerate(history):
        held = message.history_ref
        if (
            held is not None
            and held.kind == CODEMINION_REF_KIND
            and held.ref == ref
            and message.role == ChatRole.ASSISTANT
        ):
            return position
    return None


def _entry_update(message: Any, turn_id: str | None, names: list[str]) -> dict[str, Any]:
    """What the turn changes on its reference entry: its id in ``turn_ids`` and the published file names."""
    update = _turn_ids_update(message, turn_id)
    if names:
        update["file_names"] = sorted({*(message.file_names or []), *names})
    return update


def _turn_ids_update(message: Any, turn_id: str | None) -> dict[str, Any]:
    """The entry's billing fields with ``turn_id`` added once to its ``turn_ids`` (an entry stored before the list
    starts it from its ``request_id``); ``request_id`` keeps the entry's first turn. A boundary stored before turn
    ids adds nothing."""
    turn_ids = list(message.turn_ids or ([message.request_id] if message.request_id else []))
    if turn_id is not None and turn_id not in turn_ids:
        turn_ids.append(turn_id)
    return {"request_id": turn_ids[0] if turn_ids else None, "turn_ids": turn_ids or None}


def _send_metrics(
    user: User, assistant: Any, conversation: Conversation, turn_id: str | None, model: str | None = None
) -> None:
    """The metrics a completed turn sends: pending money under the turn id (the ledger fills it), else the default
    usage, as the turn copier saved a turn. ``model`` is the model the turn ran with (the metrics' ``llm_model``),
    else the assistant's own."""
    from codemie.core.models import TokensUsage  # noqa: PLC0415
    from codemie.rest_api.models.base import ConversationStatus  # noqa: PLC0415

    # heavy, lazy
    from codemie.service.conversation_service import ConversationService  # noqa: PLC0415

    if turn_id is not None:
        usage = TokensUsage(input_tokens=None, output_tokens=None, money_spent=0.0, money_spent_pending=True)
    else:
        usage = TokensUsage(input_tokens=0, output_tokens=0, money_spent=0)
    ConversationService.send_turn_end_metrics(
        user=user,
        assistant=assistant,
        conversation=conversation,
        tokens_usage=usage,
        time_elapsed=0.0,
        llm_model=model or assistant.llm_model_type,
        status=ConversationStatus.SUCCESS,
        request_id=turn_id,
    )
