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

"""The bridge's side of the reconciler's history pairs step: which sessions' chats miss a reference pair, and the
write that puts it back.

A whole-history write (a chat save that sends the full list) can drop a ``codeminion`` pair the writer added.
``missing`` reads, for one page of ``sweep_candidates``, only the ``id``, the raw ``history`` and the
``history_tombstones`` of the page's chats (one query, never the expanding loader) and the input markers of the page's
sessions (one query), and names each session one of whose inputs has neither both entries nor a tombstone (a deleted
entry is not a dropped one). A session with no input event is left to the pair writer. A chat the pair writer refuses
(finished, or not the session owner's chat of its assistant: ``history_pairs.chat_refusal``) is never named, so it is
not re-read under ``FOR UPDATE`` on every pass for nothing. ``repair_one`` runs the pair writer with ``force`` (its
in-process memo would call the pair written).

With a turn-end step (``turn_end``), ``missing`` also names a session with fewer turn-end done markers than finished
turns (one more query per page), and ``repair_one`` then runs the step for each such turn after the pair write, so a
turn end that failed, stayed held or never reached the schedule is sent once.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy import select
from sqlmodel import Session

from codemie.core.constants import ChatRole
from codemie.repository.codeminions_turn_boundaries import (
    ENTRY_OPENING_KINDS,
    TURN_BOUNDARY_KINDS,
    TURN_END,
    expected_roles,
)
from codemie.service.codeminions.event_kinds import BACKGROUND_TURN_ENDED
from codemie.service.codeminions_chat.codeminion_turn_materializer import (
    CODEMINION_REF_KIND,
    entry_extents,
    entry_keys,
    input_ref,
    span_of,
)
from codemie.service.codeminions_chat.history_pairs import HistoryPairWriter, tombstoned_refs

if TYPE_CHECKING:
    from codemie.repository.codeminions_session_repository import SweepCandidate
    from codemie.repository.codeminions_turn_boundaries import Pairing


class TurnEndRepair(Protocol):
    def done_counts(self, session_ids: Collection[str]) -> dict[str, int]: ...

    def repair(self, session_id: str) -> object: ...

    def restore_turn_ids(self, session_id: str) -> object: ...


class HistoryPairRepair:
    """``HistoryRepairs`` (core ``reconcile``) over the pair writer and, when given, the turn-end step."""

    def __init__(self, writer: HistoryPairWriter, *, events: Any, turn_end: TurnEndRepair | None = None) -> None:
        self._writer = writer
        self._events = events
        self._turn_end = turn_end

    def missing(self, candidates: Sequence[SweepCandidate]) -> list[str]:
        """The sessions of ``candidates`` whose chat lacks the pair of an input it has not tombstoned, or whose
        finished turn has no turn-end done marker or a dropped turn id (``_dropping_turn_ids``). A chat that is gone is
        not one (nothing to repair); a page costs two queries (three with a turn-end step, and one pairing read per
        session that may have dropped a turn id)."""
        if not candidates:
            return []
        from codemie.rest_api.models.conversation import Conversation  # noqa: PLC0415 - keeps the chat models lazy

        ids = list({c.conversation_id for c in candidates})
        columns = (
            Conversation.id,
            Conversation.history,
            Conversation.finished_at,
            Conversation.user_id,
            Conversation.initial_assistant_id,
            Conversation.history_tombstones,
        )
        with Session(Conversation.get_engine()) as db:
            rows = db.exec(select(*columns).where(Conversation.id.in_(ids))).all()
        chats = {row[0]: row for row in rows}
        taking = [c for c in candidates if _takes_pairs(chats.get(c.conversation_id), c)]
        markers: dict[str, list[Any]] = {}
        kinds = (*ENTRY_OPENING_KINDS, *TURN_BOUNDARY_KINDS)
        for marker in self._events.markers([c.session_id for c in taking], kinds) if taking else []:
            markers.setdefault(marker.session_id, []).append(marker)
        # A session with no input event is the pair writer's alone (it knows whether its virtual entry started).
        inputs = {session_id: entry_keys(found) for session_id, found in markers.items()}
        input_kinds = {
            session_id: {m.ordinal: m.kind for m in found if m.kind in ENTRY_OPENING_KINDS}
            for session_id, found in markers.items()
        }
        done = self._turn_end.done_counts([c.session_id for c in taking]) if self._turn_end is not None else None
        dropping = self._dropping_turn_ids(taking, chats, markers) if self._turn_end is not None else set()
        return [
            c.session_id
            for c in taking
            if not _holds_inputs(
                chats[c.conversation_id],
                c.session_id,
                inputs.get(c.session_id, []),
                input_kinds.get(c.session_id),
            )
            or (done is not None and done.get(c.session_id, 0) < c.turn_count)
            or c.session_id in dropping
        ]

    def _dropping_turn_ids(
        self, taking: Sequence[SweepCandidate], chats: dict[str, Any], markers: dict[str, list[Any]]
    ) -> set[str]:
        """The sessions of ``taking`` with a turn id to record again (``missing_turn_ids``). Only a session one of
        whose turn ends names its input with an id no live entry holds reads its pairing (one read each)."""
        suspects = [
            c for c in taking if _unheld_turn_ends(_history(chats[c.conversation_id]), markers.get(c.session_id, []))
        ]
        if not suspects:
            return set()
        pairings = self._events.pairings([c.session_id for c in suspects])
        return {
            c.session_id
            for c in suspects
            if missing_turn_ids(
                _history(chats[c.conversation_id]),
                chats[c.conversation_id][5],
                c.session_id,
                markers[c.session_id],
                pairings[c.session_id],
            )
        }

    def repair_one(self, session_id: str) -> object:
        """Write the session's missing pairs, ignoring what the writer remembers having written, then run the turn-end
        step of every finished turn that has no done marker and record again every dropped turn id."""
        outcome = self._writer.write(session_id, force=True)
        if self._turn_end is not None:
            self._turn_end.repair(session_id)
            self._turn_end.restore_turn_ids(session_id)
        return outcome


def missing_turn_ids(
    history: Sequence[Any], tombstones: Sequence[Any] | None, session_id: str, markers: Sequence[Any], pairing: Pairing
) -> dict[int, list[str]]:
    """Entry key -> the turn ids to record again on that entry: of each turn end that names its input
    (``input_message_id``) whose id no live ``codeminion`` entry of ``history`` holds, keyed by the entry holding the
    turn end (``entry_extents``/``span_of``) when that entry is in ``history`` and not tombstoned. ``markers`` are the
    session's ``ENTRY_OPENING_KINDS`` and ``TURN_BOUNDARY_KINDS`` markers in ordinal order. Pure.

    Plan B of the dropped-turn-id repair: the whole repair lives here and in ``TurnEndStep.restore_turn_ids``."""
    unheld = _unheld_turn_ends(history, markers)
    if not unheld:
        return {}
    spans = entry_extents(markers, pairing)
    gone = tombstoned_refs(tombstones)
    present = {ref for ref, role in _entry_ids(history) if role == ChatRole.ASSISTANT}
    found: dict[int, list[str]] = {}
    for marker in unheld:
        span = span_of(spans, marker.ordinal)
        if span is None:
            continue
        ref = input_ref(session_id, span.key)
        if ref in gone or ref not in present:
            continue
        found.setdefault(span.key, []).append(marker.turn_id)
    return found


def _unheld_turn_ends(history: Sequence[Any], markers: Sequence[Any]) -> list[Any]:
    """The turn-end markers that name their input and carry a turn id no ``codeminion`` entry of ``history`` holds."""
    held: set[str] = set()
    for message in history:
        ref = _get(message, "history_ref")
        if ref is None or _get(ref, "kind") != CODEMINION_REF_KIND:
            continue
        request_id = _get(message, "request_id")
        held.update(_get(message, "turn_ids") or ([request_id] if request_id else []))
    return [
        marker
        for marker in markers
        if ((marker.kind == TURN_END and marker.input_message_id) or marker.kind == BACKGROUND_TURN_ENDED)
        and marker.turn_id
        and marker.turn_id not in held
    ]


def _entry_ids(history: Sequence[Any]) -> set[tuple[str, ChatRole]]:
    """``(ref, role)`` of the ``codeminion`` reference entries of ``history``."""
    found: set[tuple[str, ChatRole]] = set()
    for message in history:
        ref = _get(message, "history_ref")
        if ref is not None and _get(ref, "kind") == CODEMINION_REF_KIND:
            found.add((_get(ref, "ref"), ChatRole(_get(message, "role"))))
    return found


def _history(chat: Any) -> Sequence[Any]:
    return chat[1] or []


def _takes_pairs(chat: Any, candidate: SweepCandidate) -> bool:
    """Whether the pair writer would write into ``chat`` for ``candidate``: the rule of
    ``history_pairs.chat_refusal``. A gone chat takes none."""
    if chat is None:
        return False
    _, _, finished_at, user_id, assistant_id, _ = chat
    return not finished_at and user_id == candidate.user_id and assistant_id == candidate.assistant_id


def _holds_inputs(
    chat: Any,
    session_id: str,
    inputs: Sequence[int],
    kinds: Mapping[int, str] | None = None,
) -> bool:
    """Whether the chat holds the expected roles of, or a tombstone for, every input of the session."""
    held = _entry_ids(_history(chat))
    gone = tombstoned_refs(chat[5])
    for ordinal in inputs:
        ref = input_ref(session_id, ordinal)
        roles = expected_roles(kinds.get(ordinal) if kinds else None)
        if ref not in gone and not all((ref, role) in held for role in roles):
            return False
    return True


def _get(item: Any, name: str) -> Any:
    return item.get(name) if isinstance(item, dict) else getattr(item, name, None)
