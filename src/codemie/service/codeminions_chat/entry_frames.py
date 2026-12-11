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

"""Which history entry a frame belongs to when it arrives after the entry that opened its step (EPMCDME-17754).

An answer to the agent's question opens the next history entry, but the agent's turn goes on: the question's own tool
call completes after the answer, so its frame lands in the answer's entry while its step lives in the entry that asked.
``relocate_late_frames`` moves such a frame to the entry holding its step (dropping it when that entry is not part of
the read), so every step id lives in one entry, closed there."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from codemie.chains.base import StreamedGenerationResult
from codemie.service.codeminions_chat.chat_projection import is_main_text

_TOOL_STEP_PREFIX = "agent:"

Owned = list[tuple[Any, list[StreamedGenerationResult] | None]]


def is_tool_step(thought_id: Any) -> bool:
    """A tool call's step id: ``agent:<toolCallId>`` (not a main text run or a question or other ``agent:`` id)."""
    return (
        isinstance(thought_id, str)
        and thought_id.startswith(_TOOL_STEP_PREFIX)
        and ":" not in thought_id[len(_TOOL_STEP_PREFIX) :]
        and not is_main_text(thought_id)
    )


def tool_call_id_of(thought_id: str) -> str:
    return thought_id[len(_TOOL_STEP_PREFIX) :]


def tool_step_ids(owned: Mapping[int, Owned]) -> set[str]:
    """The tool-call ids of the tool steps the frames of ``owned`` carry."""
    return {
        tool_call_id_of(frame.thought.id)
        for pairs in owned.values()
        for _, page in pairs
        for frame in page or []
        if frame.thought is not None and is_tool_step(frame.thought.id)
    }


def _home_of_frame(frame: StreamedGenerationResult, home_of: Mapping[str, int]) -> int | None:
    """The entry that holds the step ``frame`` belongs to; None for a frame that is not a tool step's thought, or that
    carries text or a2ui content (those stay where they came)."""
    thought = frame.thought
    if thought is None or not is_tool_step(thought.id) or frame.generated_chunk or frame.a2ui:
        return None
    return home_of.get(tool_call_id_of(thought.id))


def _page_kept_in(
    key: int,
    event: Any,
    page: list[StreamedGenerationResult] | None,
    owned: dict[int, Owned],
    home_of: Mapping[str, int],
) -> list[StreamedGenerationResult] | None:
    """The frames of ``page`` that stay in entry ``key``; the others go to their home entry's frames, or are dropped
    when that entry is not read."""
    kept: list[StreamedGenerationResult] = []
    for frame in page or []:
        home = _home_of_frame(frame, home_of)
        if home is None or home == key:
            kept.append(frame)
        elif home in owned:
            owned[home].append((event, [frame]))
    return kept if page is not None else None


def relocate_late_frames(owned: dict[int, Owned], home_of: Mapping[str, int]) -> None:
    """Move, in place, each tool-step thought frame to the entry that holds its step (``home_of``: tool-call id -> the
    key of the entry of its ``tool_call`` event), appended to that entry's frames; a frame whose entry is not in
    ``owned`` is dropped (that entry is not read, and the step must not be repeated in this one)."""
    for key in owned:  # only the values change, never the keys
        owned[key] = [(event, _page_kept_in(key, event, page, owned, home_of)) for event, page in owned[key]]


def entry_key_of(spans: Sequence[Any], ordinal: int) -> int | None:
    """The key of the entry holding the event at ``ordinal``."""
    return next((span.key for span in spans if span.holds(ordinal)), None)


def homes(opened: Mapping[str, int], spans: Sequence[Any], wanted: Collection[str]) -> dict[str, int]:
    """Tool-call id -> key of the entry holding its ``tool_call`` event, for the ids of ``wanted`` that have one."""
    found = {tool_id: entry_key_of(spans, ordinal) for tool_id, ordinal in opened.items() if tool_id in wanted}
    return {tool_id: key for tool_id, key in found.items() if key is not None}
