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

from collections.abc import Mapping, Sequence
from typing import Any

from codemie.chains.base import StreamedGenerationResult

Owned = list[tuple[Any, list[StreamedGenerationResult] | None]]


def _home_of_frame(
    event: Any,
    frame: StreamedGenerationResult,
    home_of: Mapping[int, int],
) -> int | None:
    """The entry that holds the step ``frame`` belongs to; None for a frame that carries text or a2ui content (those
    stay where they came), or has no relocated home."""
    if frame.thought is None or frame.generated_chunk or frame.a2ui:
        return None
    seq = getattr(event, "seq", None)
    if isinstance(seq, int):
        return home_of.get(seq)
    return None


def _page_kept_in(
    key: int,
    event: Any,
    page: list[StreamedGenerationResult] | None,
    owned: dict[int, Owned],
    home_of: Mapping[int, int],
) -> list[StreamedGenerationResult] | None:
    """The frames of ``page`` that stay in entry ``key``; the others go to their home entry's frames, or are dropped
    when that entry is not read."""
    kept: list[StreamedGenerationResult] = []
    for frame in page or []:
        home = _home_of_frame(event, frame, home_of)
        if home is None or home == key:
            kept.append(frame)
        elif home in owned:
            owned[home].append((event, [frame]))
    return kept if page is not None else None


def relocate_late_frames(owned: dict[int, Owned], home_of: Mapping[int, int]) -> None:
    """Move, in place, each relocated thought frame to the entry that holds its step (``home_of``: event ordinal ->
    the key of its home entry), appended to that entry's frames; a frame whose entry is not in ``owned`` is dropped
    (that entry is not read, and the step must not be repeated in this one)."""
    for key in owned:  # only the values change, never the keys
        owned[key] = [(event, _page_kept_in(key, event, page, owned, home_of)) for event, page in owned[key]]


def entry_key_of(spans: Sequence[Any], ordinal: int) -> int | None:
    """The key of the entry holding the event at ``ordinal``."""
    return next((span.key for span in spans if span.holds(ordinal)), None)
