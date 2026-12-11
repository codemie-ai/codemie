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

"""Registry of the conversation live feed's live sources: ``name -> LiveSource``.

The conversation side owns the registry and never imports a source; a bridge (or app start-up, for the assistant)
fills it. A source gives the state it contributes to the conversation's state (``SourceState``), may turn activity it
keeps after its own position into ``turn_frames`` items (the assistant source gives none: it reports only its turn's
state, ``running`` or ``stopping``, from the conversation's turn columns), and names the wake keys (``feed_wake``) a
waiting feed call arms on. ``page`` is one call per source per feed page, so a source resolves what it reads (a
session) once per page.

Every frame of a ``turn_frames`` item carries a ``frame_id`` (``frame_id``: the source, the item's ``seq`` and the
frame's index in it), set here whatever the source, so the same frame has the same id on every stream that carries
it: a client applies each id once.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, model_validator

from codemie.chains.base import StreamedGenerationResult

if TYPE_CHECKING:
    from codemie.service.live_wake.hub import Armed, WakeHub

_ASSISTANT_REF_KIND = "assistant"


def assistant_ref(request_id: str | None, turn_id: str) -> dict[str, str]:
    """The ``history_ref`` a turn's frames carry: the turn's request id, which its history entry's ``request_id``
    holds (the turn id when it has none)."""
    return {"kind": _ASSISTANT_REF_KIND, "ref": request_id or turn_id}


class FeedConversation(Protocol):
    id: str


class FeedReader(Protocol):
    id: str


def frame_id(source: str, seq: int, index: int) -> str:
    """The stable identity of the ``index``-th frame of the ``turn_frames`` item ``seq`` of ``source``; opaque."""
    return f"{source}:{seq}:{index}"


def assistant_frame_id(turn_id: str, n: int) -> str:
    """The identity of the ``n``-th text frame of the running assistant turn ``turn_id``; shared by the send NDJSON
    and the feed."""
    return f"assistant:{turn_id}:{n}"


def unmirrored_frame_id(turn_id: str, k: int) -> str:
    """The identity of the ``k``-th frame of ``turn_id`` that the live text does not mirror."""
    return f"assistant:{turn_id}:x{k}"


class FeedFrame(StreamedGenerationResult):
    """A frame with its stable identity: the same id on every stream that carries it."""

    frame_id: str


class TurnFramesItem(BaseModel):
    """One batch of a source's chat frames on the feed; ``origin`` is the batch's author as the source gives it, never
    agent data. Each frame gets its ``frame_id`` on construction unless it has one. ``history_ref`` (``{kind, ref}``)
    names the history entry the frames belong to: the entry whose GET ``history_ref`` key equals it (for ``kind:
    "assistant"``, a resumed turn's ``ref`` is its paused entry's key, not the turn's ``request_id``); the UI matches an
    item to the entry by that key."""

    type: Literal["turn_frames"] = "turn_frames"
    source: str
    history_ref: dict[str, str]
    seq: int
    time: str
    kind: str
    origin: str
    chat: list[FeedFrame]

    @model_validator(mode="before")
    @classmethod
    def _identify_frames(cls, data: Any) -> Any:
        if not isinstance(data, dict) or not isinstance(data.get("chat"), list):
            return data
        source, seq = data.get("source"), data.get("seq")
        if not isinstance(source, str) or not isinstance(seq, int):
            return data
        frames = [_identified(frame, frame_id(source, seq, index)) for index, frame in enumerate(data["chat"])]
        return {**data, "chat": frames}


def _identified(frame: Any, identity: str) -> Any:
    if isinstance(frame, FeedFrame):
        return frame
    if isinstance(frame, StreamedGenerationResult):
        return {**frame.model_dump(), "frame_id": identity}
    if isinstance(frame, dict) and "frame_id" not in frame:
        return {**frame, "frame_id": identity}
    return frame


Reply = Literal["running", "waiting", "idle"]
InputMode = Literal["message", "answer", "continue", "closed"]
StopPhase = Literal["after_step", "stopping"]


class SourceState(BaseModel):
    """What one source says about the conversation now. ``reply``: a turn is generating (``running``), paused on a
    person (``waiting``) or neither. ``can_stop``: a stop would stop something. ``input``: what the next message is
    (``answer`` to an open question, ``continue`` of a stopped run, ``closed`` when nothing can be sent), None for no
    opinion. ``status`` is the source's own word for its state (shown as a badge) and ``detail`` its extra fields
    (a failure, a continue deadline); both are display only. ``stop_phase``: None when no stop is pending,
    ``after_step`` when a Stop was accepted and runs when the current step ends, ``stopping`` while a stop is in
    progress; ``can_stop`` is False whenever it is set."""

    reply: Reply = "idle"
    can_stop: bool = False
    stop_phase: StopPhase | None = None
    input: InputMode | None = None
    status: str | None = None
    detail: dict[str, Any] | None = None


class ConversationState(BaseModel):
    """The conversation's state for every kind: the sources' states merged (``merge_state``), and each one."""

    reply: Reply = "idle"
    can_stop: bool = False
    stop_phase: StopPhase | None = None
    input: InputMode = "message"
    sources: dict[str, SourceState] = {}


class ConversationStateItem(BaseModel):
    """The conversation's state on the feed; sent first on a stream with no cursor and again on every change."""

    type: Literal["conversation_state"] = "conversation_state"
    state: ConversationState


_REPLY_RANK = {"running": 2, "waiting": 1, "idle": 0}
_STOP_RANK = {"stopping": 2, "after_step": 1}
_INPUT_RANK = {"closed": 3, "answer": 2, "continue": 1, "message": 0}


def merge_state(states: Mapping[str, SourceState], *, waiting: bool = False) -> ConversationState:
    """The conversation's state: ``running`` when any source runs, else ``waiting`` when any waits or an open
    decision is pending (``waiting``), else ``idle``; ``can_stop`` when any can;
    the strongest ``stop_phase`` (``stopping`` over ``after_step`` over none); the most restrictive input mode."""
    reply = max((state.reply for state in states.values()), key=_REPLY_RANK.__getitem__, default="idle")
    if reply == "idle" and waiting:
        reply = "waiting"
    modes = [state.input for state in states.values() if state.input is not None]
    return ConversationState(
        reply=reply,
        can_stop=any(state.can_stop for state in states.values()),
        stop_phase=max(
            (state.stop_phase for state in states.values()), key=lambda p: _STOP_RANK.get(p, 0), default=None
        ),
        input=max(modes, key=_INPUT_RANK.__getitem__, default="message"),
        sources=dict(states),
    )


def state_marker(state: ConversationState) -> str:
    """A short hash of a conversation state: a new one is sent only when it changes."""
    return hashlib.sha256(state.model_dump_json().encode()).hexdigest()[:16]


FeedItem = TurnFramesItem | ConversationStateItem


@dataclass
class SourcePage:
    """One source's part of a feed page: its frames after the position, the position to continue from (it may advance
    with no items), and its state (None: nothing of this source in the conversation). ``more`` is true when the scan
    stopped at its row limit, so rows may follow however few items it gave (hidden or empty rows are not items): the
    feed then scans again at once and does not wait for a wake that a quiet session never sends."""

    items: list[TurnFramesItem] = field(default_factory=list)
    position: int | None = None
    state: SourceState | None = None
    more: bool = False


class LiveSource(Protocol):
    """Both methods block on the database: call them through ``asyncio.to_thread``."""

    def page(self, conversation: FeedConversation, reader: FeedReader, position: int | None, limit: int) -> SourcePage:
        """Up to ``limit`` items after ``position`` (None: the source picks its start: the open turn) in feed order,
        the position to continue from, and the reader's state of this source."""
        ...

    def wake_keys(self, conversation: FeedConversation) -> list[str]:
        """The wake keys whose marking may bring this source new items for ``conversation``."""
        ...


class LiveTextStream(Protocol):
    """A per-stream tap on a source's live text, opened by the source's optional ``open`` (one per feed stream).
    ``attach`` arms the tap's local wake key (None: nothing to tap here), ``snapshot`` gives the frames so far once
    (blocking: call it inside the scan's ``to_thread``), ``drain`` the frames since without blocking and whether the
    tap closed (a detached tap did not), ``close`` unsubscribes and disarms."""

    def attach(self, conversation: FeedConversation, hub: WakeHub) -> Armed | None: ...

    def snapshot(self) -> TurnFramesItem | None: ...

    def drain(self) -> tuple[TurnFramesItem | None, bool]: ...

    def close(self) -> None: ...


def stream_opener(source: LiveSource) -> Callable[[], LiveTextStream] | None:
    """The source's optional ``open`` (a new ``LiveTextStream`` per call); None when it serves no live text."""
    opener = getattr(source, "open", None)
    return opener if callable(opener) else None


_SOURCES: dict[str, LiveSource] = {}


def register(name: str, source: LiveSource) -> None:
    """Register (or replace) the live source ``name``."""
    _SOURCES[name] = source


def sources() -> dict[str, LiveSource]:
    """The registered live sources by name, in registration order (a copy)."""
    return dict(_SOURCES)
