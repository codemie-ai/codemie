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

"""The live text of the running assistant turn this process owns, for one feed stream (``/events``, ``follow_turn``).

``AssistantTextStream`` is the per-stream part of the ``assistant`` live source (its registry entry's ``open``). It
attaches only to a turn of this conversation in this process's turn registry that is ``running`` and not fenced, whose
generator (``GenerationManager.by_request``) can ``subscribe``: a foreign turn, a ``held``, ``ended`` or fenced one,
and an A2A or hedged stream handle get no stream. ``attach`` arms the local ``turn-text:<turn_id>`` wake key before it
subscribes, with a notifier that wakes that key from the agent thread (``wake_local_threadsafe``: no NOTIFY, no
database statement), so a chunk sent between the two is not lost.

``snapshot`` gives the frames sent so far as one ``turn_frames`` item; ``drain`` the chunks since, without blocking.
Every frame keeps the ``frame_id`` the turn's stamper wrote (``assistant:<turn_id>:<n>``) and the item's ``seq`` is the
first frame's ``n``; ``history_ref`` is ``assistant_ref(gen.history_key, turn_id)``, as on the send NDJSON. The
position is never advanced: each new stream (every reconnect, the automatic one every 300 s included) replays the
whole turn so far. That replay is accepted; it is stripped and validated off the loop (``snapshot`` runs inside the
scan's ``to_thread``).

Hidden tool output: the generator's ``hide_tool_output`` as the route recorded it, read again for every item (the
route records it only after the generator registered, so it may arrive mid-subscription). While it is unset, the rule
of the legacy ``/stream``, decided once per subscription in ``snapshot`` (off the loop; ``drain`` never reads the
database): a workflow conversation is not hidden; one that carries no ``assistant_ids`` (``find_owner_ref``) is hidden;
else ``is_any_hidden`` of its assistants. Before that rule is decided, and when its check fails, the output is hidden.
Hidden chunks go through ``strip_chunk`` and a dropped chunk makes no frame. Chunk content is never logged.
"""

from __future__ import annotations

import json
import queue
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any


from codemie.configs.logger import logger
from codemie.service.assistant.tool_output_visibility import is_any_hidden, strip_chunk
from codemie.service.conversation import turns
from codemie.service.conversation.feed_sources import (
    FeedConversation,
    FeedFrame,
    TurnFramesItem,
    assistant_frame_id,
    assistant_ref,
)
from codemie.service.conversation.turns import TurnState
from codemie.service.feed_wake import turn_text_key
from codemie.service.live_wake.hub import wake_local_threadsafe

if TYPE_CHECKING:
    from codemie.core.thread import ThreadedGenerator
    from codemie.service.live_wake.hub import Armed, WakeHub

ASSISTANT_SOURCE = "assistant"


class AssistantTextStream:
    """One feed stream's tap on the conversation's running assistant turn owned here. Not thread-safe: one stream's
    calls come one at a time (``snapshot`` may run in a worker thread, the others on the loop)."""

    def __init__(self) -> None:
        self._conversation: FeedConversation | None = None
        self._hub: WakeHub | None = None
        self._turn_id: str | None = None
        self._gen: ThreadedGenerator | None = None
        self._sub: queue.Queue | None = None
        self._armed: Armed | None = None
        self._history: list[Any] = []
        self._next_n = 0
        self._fallback_hidden: bool | None = None

    @property
    def turn_id(self) -> str | None:
        """The turn subscribed to; None while detached."""
        return self._turn_id

    def attach(self, conversation: FeedConversation, hub: WakeHub) -> Armed | None:
        """Arm the ``turn-text`` waiter of the conversation's running assistant turn owned here, subscribing to its
        generator on the first call for that turn; None (and the old subscription closed) when there is no such turn
        or it changed to one with no stream."""
        turn_id, gen = _running_turn(conversation.id)
        if turn_id != self._turn_id or gen is not self._gen:
            self.close()
        if turn_id is None or gen is None:
            return None
        if self._sub is not None:
            self._rearm(hub, turn_id)
            return self._armed
        armed = hub.arm(turn_text_key(turn_id))
        history, sub, closed = gen.subscribe(partial(wake_local_threadsafe, turn_text_key(turn_id)))
        if closed:
            hub.disarm(armed)
            return None
        self._conversation, self._hub, self._turn_id, self._gen = conversation, hub, turn_id, gen
        self._sub, self._armed, self._history, self._next_n, self._fallback_hidden = sub, armed, history, 0, None
        return armed

    def snapshot(self) -> TurnFramesItem | None:
        """The frames sent before the subscription, once; None when there were none or all were dropped. Blocking (it
        decides the fallback hidden rule, a database read, even with nothing sent): run it inside the scan's
        ``to_thread``."""
        if self._sub is None:
            return None
        if self._fallback_hidden is None and self._recorded_hidden() is None:
            self._fallback_hidden = _hidden_by_conversation(self._conversation)
        history, self._history = self._history, []
        return self._item(history)

    def drain(self) -> tuple[TurnFramesItem | None, bool]:
        """The chunks received since the last call (``get_nowait`` only) and whether the turn's generator closed; a
        close unsubscribes and disarms. A detached stream has nothing to drain and reports no close."""
        if self._sub is None:
            return None, False
        chunks: list[Any] = []
        closed = False
        while True:
            try:
                chunk = self._sub.get_nowait()
            except queue.Empty:
                break
            if chunk is StopIteration:
                closed = True
                break
            if isinstance(chunk, BaseException):
                continue
            chunks.append(chunk)
        item = self._item(chunks)
        if closed:
            self.close()
        return item, closed

    def close(self) -> None:
        """Unsubscribe and disarm; safe to repeat."""
        if self._gen is not None and self._sub is not None:
            self._gen.unsubscribe(self._sub)
        if self._hub is not None and self._armed is not None:
            self._hub.disarm(self._armed)
        self._turn_id = self._gen = self._sub = self._armed = None
        self._history = []

    def _rearm(self, hub: WakeHub, turn_id: str) -> None:
        if self._armed is not None and self._hub is not None:
            self._hub.disarm(self._armed)
        self._hub, self._armed = hub, hub.arm(turn_text_key(turn_id))

    def _item(self, chunks: list[Any]) -> TurnFramesItem | None:
        first = self._next_n
        self._next_n += len(chunks)
        if not chunks or self._turn_id is None or self._gen is None:
            return None
        hidden = self._is_hidden()
        frames: list[FeedFrame] = []
        seq: int | None = None
        for n, chunk in enumerate(chunks, start=first):
            for frame in self._frames(chunk, n, hidden):
                frames.append(frame)
                seq = n if seq is None else seq
        if seq is None:
            return None
        return TurnFramesItem(
            source=ASSISTANT_SOURCE,
            kind=ASSISTANT_SOURCE,
            origin=ASSISTANT_SOURCE,
            seq=seq,
            time=datetime.now(UTC).isoformat(),
            history_ref=assistant_ref(self._gen.history_key, self._turn_id),
            chat=frames,
        )

    def _frames(self, chunk: Any, n: int, hidden: bool) -> list[FeedFrame]:
        text = chunk.decode("utf-8", "replace") if isinstance(chunk, bytes | bytearray) else chunk
        if not isinstance(text, str):
            return []
        if hidden:
            stripped = strip_chunk(text)
            if stripped is None:
                return []
            text = stripped if isinstance(stripped, str) else stripped.decode("utf-8", "replace")
        frames = []
        for line in text.split("\n"):
            if not line.strip():
                continue
            try:
                data = json.loads(line)
                if not isinstance(data, dict):
                    continue
                data.setdefault("frame_id", assistant_frame_id(self._turn_id or "", n))
                frames.append(FeedFrame.model_validate(data))
            except ValueError as e:
                logger.warning(f"Assistant live text frame skipped: turn_id={self._turn_id}, error={type(e).__name__}")
        return frames

    def _recorded_hidden(self) -> bool | None:
        return getattr(self._gen, "hide_tool_output", None)

    def _is_hidden(self) -> bool:
        """No database read: the recorded decision, else the fallback ``snapshot`` decided, else hidden."""
        recorded = self._recorded_hidden()
        if recorded is not None:
            return recorded
        return self._fallback_hidden if self._fallback_hidden is not None else True


def _hidden_by_conversation(conversation: Any) -> bool:
    """The legacy ``/stream`` rule: a workflow conversation is not hidden; else hidden when any of its assistants
    hides. A conversation that carries no ``assistant_ids`` (an owner ref, which does not load them) and any failure
    count as hidden. Blocking."""
    try:
        if getattr(conversation, "is_workflow_conversation", False):
            return False
        assistant_ids = list(getattr(conversation, "assistant_ids", None) or [])
        if not assistant_ids:
            return True
        return is_any_hidden([*assistant_ids, getattr(conversation, "initial_assistant_id", None)])
    except Exception as e:
        logger.warning(f"Assistant live text hidden check failed, hiding: error={type(e).__name__}")
        return True


def _running_turn(conversation_id: str) -> tuple[str | None, ThreadedGenerator | None]:
    """The conversation's running, unfenced assistant turn owned here and its generator (with ``subscribe``)."""
    from codemie.service.generation_manager import GenerationManager  # noqa: PLC0415 - heavy, lazy

    for turn_id, owner_conversation in turns.owned_here(ASSISTANT_SOURCE).items():
        if owner_conversation != conversation_id:
            continue
        turn = turns.owned(turn_id)
        if turn is None or turn.state is not TurnState.RUNNING or turn.fenced:
            continue
        gen = GenerationManager().by_request(conversation_id, turn_id)
        if gen is not None and callable(getattr(gen, "subscribe", None)):
            return turn_id, gen
    return None, None
