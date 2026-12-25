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

"""Pure fold of a turn's chat frames to ``(answer, thoughts, a2ui envelopes)``, the server-side inverse of the
client merge rule documented in ``chat_projection``.

Each frame comes with its origin (the stored event's ``source``, ``fold_origin_frames``); the thought it makes takes
that origin as its ``source``, children included, whatever the frame body says. Thoughts merge by id in order of
first appearance: the message is appended and every other field but ``parent_id`` is overwritten (a thought keeps
its first frame's parent, the place it first took in the tree, and keeps its ``input_text`` when the incoming one is
null); an approval frame (``metadata.kind == "codeminion_approval"``) replaces the whole card; a frame with ``last``
closes every step still ``in_progress``. A gateway thought is not changed by a frame of another origin, and a
gateway frame takes over a thought another origin claimed first, in the same place of the tree. After the fold, a
``parent_id`` naming no thought of the turn, or a gateway thought while the child is not one, is set to ``None``:
the child is kept, top level; and where parents form a loop, the thought whose parent closes it is set top level,
so the saved tree is acyclic. ``nest_thoughts`` then puts each thought under its parent's ``children``, the tree
the client merge builds. The answer is the ``generated_chunk`` text only (``generated`` is set on the final frame
alone and would double it). The test fixture ``fixtures/live_page_frames.json`` is the single source of the rule
for server and client.

Background task steps share one consolidated merge/closure rule (``apply_background_update``,
``close_background_thought_as_stopped``) across live frame folding and post-window history materialization, aligned
with the chat UI's ``mergeThought``: newline-delimited bounded tail accumulation (64 KiB UTF-8 cap), monotonic
terminal guard (finished steps never revert to running), and ``aborted: True`` on ``stopped`` closure.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from codemie.chains.base import StreamedGenerationResult, Thought
from codemie.service.codeminions_chat.background_projection import BG_GENERIC_AUTHORS
from codemie.service.codeminions_chat.chat_projection import is_main_text

_APPROVAL_KIND = "codeminion_approval"
_GATEWAY_ORIGIN = "gateway"
BG_MESSAGE_MAX_BYTES = 64 * 1024  # 64 KiB tail cap, matching UI mergeThought


def _is_approval(thought: dict[str, Any]) -> bool:
    metadata = thought.get("metadata")
    return isinstance(metadata, dict) and metadata.get("kind") == _APPROVAL_KIND


def _stamp_source(thought: dict[str, Any], origin: str | None) -> None:
    """The thought's provenance is the frame's origin, never the frame body's: stamped on it and every child."""
    thought["source"] = origin
    for child in thought.get("children") or []:
        if isinstance(child, dict):
            _stamp_source(child, origin)


def _is_protected_from(thought: dict[str, Any], origin: str | None) -> bool:
    """A gateway thought is not changed by a frame of another origin."""
    return thought.get("source") == _GATEWAY_ORIGIN and origin != _GATEWAY_ORIGIN


def _bg_task_meta(thought: dict[str, Any]) -> dict[str, Any] | None:
    metadata = thought.get("metadata")
    if not isinstance(metadata, dict):
        return None
    bg = metadata.get("background_task")
    return bg if isinstance(bg, dict) else None


def is_background_thought(thought: dict[str, Any]) -> bool:
    """Whether ``thought`` carries ``metadata.background_task``."""
    return _bg_task_meta(thought) is not None


def is_running_background(thought: dict[str, Any]) -> bool:
    """Whether ``thought`` represents a background task still in state ``running``."""
    bg = _bg_task_meta(thought)
    return bg is not None and bg.get("state") == "running"


_is_running_background = is_running_background


def is_terminal_background(thought: dict[str, Any]) -> bool:
    """Whether ``thought`` represents a background task already in a terminal state (not ``running``)."""
    bg = _bg_task_meta(thought)
    return bg is not None and bg.get("state") != "running"


def append_background_message(
    existing: str | None, incoming: str | None, *, max_bytes: int = BG_MESSAGE_MAX_BYTES
) -> str:
    """Join non-empty ``existing`` and ``incoming`` with ``"\\n"`` and cap at the last ``max_bytes`` UTF-8 bytes
    (matching the chat UI's ``mergeThought`` bounded tail rule)."""
    prev = existing or ""
    nxt = incoming or ""
    combined = f"{prev}\n{nxt}" if prev and nxt else prev or nxt
    raw = combined.encode("utf-8")
    if len(raw) <= max_bytes:
        return combined
    # Slice the tail and drop any leading UTF-8 continuation bytes so the result is valid UTF-8.
    tail = raw[-max_bytes:]
    start = 0
    while start < len(tail) and (tail[start] & 0xC0) == 0x80:
        start += 1
    return tail[start:].decode("utf-8", errors="ignore")


def close_background_thought_as_stopped(thought: dict[str, Any]) -> None:
    """Close a still-running background task thought as ``stopped`` with ``aborted: True``."""
    if not is_running_background(thought):
        return
    thought["in_progress"] = False
    thought["aborted"] = True
    metadata = thought.get("metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("background_task"), dict):
        thought["metadata"] = {
            **metadata,
            "background_task": {**metadata["background_task"], "state": "stopped"},
        }


def apply_background_update(current: dict[str, Any], incoming: dict[str, Any]) -> None:
    """Merge ``incoming`` into ``current`` when either carries ``background_task`` metadata.

    Enforces monotonic terminal state (finished steps never revert to running), newline-delimited bounded tail
    message accumulation, preservation of specific author names and ``parent_id``, and ``aborted: True`` on
    ``stopped`` state."""
    if is_terminal_background(current):
        return  # monotonic terminal guard: never revert or mutate a finished background step
    thought_id = current.get("id")
    parent_id = current.get("parent_id")
    input_text = current.get("input_text")
    current_author = current.get("author_name")
    running_bg = is_running_background(current)
    incoming_bg = _bg_task_meta(incoming)
    preserved_bg = _bg_task_meta(current) if running_bg and incoming_bg is None else None
    message = append_background_message(current.get("message"), incoming.get("message"))
    current.update(incoming)
    if thought_id is not None:
        current["id"] = thought_id
    current["message"] = message
    current["parent_id"] = parent_id
    if incoming.get("input_text") is None:
        current["input_text"] = input_text
    if (
        running_bg
        and current_author
        and (preserved_bg is not None or incoming.get("author_name") in BG_GENERIC_AUTHORS)
    ):
        current["author_name"] = current_author
    if preserved_bg is not None:
        current["in_progress"] = True
        current["metadata"] = {**(current.get("metadata") or {}), "background_task": preserved_bg}
    elif incoming_bg is not None and incoming_bg.get("state") == "stopped":
        current["aborted"] = True


def _merge(thoughts: dict[str, dict[str, Any]], incoming: dict[str, Any], origin: str | None) -> None:
    _stamp_source(incoming, origin)
    current = thoughts.get(incoming["id"])
    if current is None:
        thoughts[incoming["id"]] = incoming
    elif _is_protected_from(current, origin):
        return
    elif origin == _GATEWAY_ORIGIN and current.get("source") != _GATEWAY_ORIGIN:
        # the dict key keeps the thought's place in the order; its parent is the place it took
        incoming["parent_id"] = current.get("parent_id")
        thoughts[incoming["id"]] = incoming
    elif _is_approval(incoming):
        thoughts[incoming["id"]] = incoming
    else:
        _update(current, incoming)


def _is_session_terminal(thought: dict[str, Any], origin: str | None) -> bool:
    """Whether a gateway-origin thought signals terminal session closure across all entries."""
    if origin != _GATEWAY_ORIGIN:
        return False
    metadata = thought.get("metadata")
    return isinstance(metadata, dict) and metadata.get("session_terminal") is True


def _close_running_background_tasks(thoughts: dict[str, dict[str, Any]]) -> None:
    """Close every still-running background task thought as stopped and aborted."""
    for thought in thoughts.values():
        close_background_thought_as_stopped(thought)


def _update(current: dict[str, Any], incoming: dict[str, Any]) -> None:
    if is_background_thought(current) or is_background_thought(incoming):
        apply_background_update(current, incoming)
        return
    message = (current.get("message") or "") + (incoming.get("message") or "")
    parent_id = current.get("parent_id")
    input_text = current.get("input_text")
    current.update(incoming)
    current["message"] = message
    current["parent_id"] = parent_id
    if incoming.get("input_text") is None:
        current["input_text"] = input_text


def _drop_dangling_parents(thoughts: dict[str, dict[str, Any]]) -> None:
    """A parent naming no thought of the turn, or a gateway thought while the child is not one (a gateway thought
    is never the parent of another origin's), is dropped: the child is top level."""
    for thought in thoughts.values():
        parent = thoughts.get(thought.get("parent_id"))
        if parent is None or (parent.get("source") == _GATEWAY_ORIGIN and thought.get("source") != _GATEWAY_ORIGIN):
            thought["parent_id"] = None


def _break_cycles(thoughts: dict[str, dict[str, Any]]) -> None:
    """Walk each parent chain in order of first appearance; the thought whose parent closes a loop goes top level."""
    settled: set[str] = set()
    for start in thoughts:
        path: list[str] = []
        current = start
        while current is not None and current not in settled:
            if current in path:
                thoughts[path[-1]]["parent_id"] = None
                break
            path.append(current)
            current = thoughts[current].get("parent_id")
        settled.update(path)


def fold_frames(frames: Iterable[StreamedGenerationResult]) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Fold a turn's frames, in stream order, to ``(answer, thoughts as dicts, a2ui envelopes)``; the thoughts have
    no origin (a send stream's frames carry none)."""
    return fold_origin_frames((frame, None) for frame in frames)


def _fold_thought(thoughts: dict[str, dict[str, Any]], thought: Thought, origin: str | None) -> None:
    dumped = thought.model_dump()
    _merge(thoughts, dumped, origin)
    if _is_session_terminal(dumped, origin):
        _close_running_background_tasks(thoughts)


def _close_thought(thought: dict[str, Any]) -> None:
    if not is_running_background(thought):
        thought["in_progress"] = False
    for child in thought.get("children") or []:
        if isinstance(child, dict):
            _close_thought(child)


def _close_turn_thoughts(thoughts: dict[str, dict[str, Any]]) -> None:
    for thought in thoughts.values():
        _close_thought(thought)


def fold_origin_frames(
    items: Iterable[tuple[StreamedGenerationResult, str | None]],
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Fold a turn's ``(frame, origin)`` pairs, in stream order, to ``(answer, thoughts as dicts, a2ui envelopes)``;
    each thought's ``source`` is the origin of its frame."""
    chunks: list[str] = []
    thoughts: dict[str, dict[str, Any]] = {}
    envelopes: list[dict[str, Any]] = []
    closed = False
    for frame, origin in items:
        if frame.generated_chunk:
            chunks.append(frame.generated_chunk)
        if frame.thought is not None:
            _fold_thought(thoughts, frame.thought, origin)
        if frame.a2ui is not None:
            envelopes.append(frame.a2ui)
        if frame.last:
            closed = True
            _close_turn_thoughts(thoughts)
    if closed:
        _close_turn_thoughts(thoughts)
    _drop_dangling_parents(thoughts)
    _break_cycles(thoughts)
    return "".join(chunks), list(thoughts.values()), envelopes


def turn_answer(chunks: str, thoughts: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """The answer of a folded turn and its thoughts as saved. A turn with ``generated_chunk`` text has that text as its
    answer. A CodeMinion turn has none: its text runs are text thoughts, and the answer is the main agent's last run
    (the thought with the highest ``agent:text:<seq>`` id), which is then left out of the thoughts so it is shown once.
    The live merge applies the same rule when a closing frame carries ``generated``."""
    if chunks:
        return chunks, thoughts
    text = next((thought for thought in reversed(thoughts) if is_main_text(thought.get("id"))), None)
    if text is None:
        return "", thoughts
    return text.get("message") or "", [thought for thought in thoughts if thought is not text]


def nest_thoughts(thoughts: Sequence[Thought]) -> list[Thought]:
    """The top-level thoughts of a saved list, each holding its children (those of the list naming it as parent, in
    order, after any it already holds): the tree the client merge builds. A thought whose parent is not in the list
    is top level with no parent. The thoughts are changed in place."""
    by_id = {thought.id: thought for thought in thoughts}
    top: list[Thought] = []
    for thought in thoughts:
        parent = by_id.get(thought.parent_id) if thought.parent_id is not None else None
        if parent is None or parent is thought:
            thought.parent_id = None
            top.append(thought)
        else:
            parent.children.append(thought)
    return top
