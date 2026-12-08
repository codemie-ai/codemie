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

"""The ``frame_id`` and ``history_ref`` stamping of an assistant turn's frames, shared by the send NDJSON and the feed.

``frame_stamper`` is the turn generator's stamper: every chunk it sends that is a JSON object gets
``assistant:<turn_id>:<n>``, the id the feed's live-text tap serves it under. ``LineStamper`` stamps the turn's NDJSON
lines: an id for the lines the generator never sent, and ``history_ref`` on the first line.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from codemie.service.conversation import feed_sources


def frame_stamper(turn_id: str) -> Callable[[str, int], str]:
    """The generator's stamper for ``turn_id``: a chunk that is a JSON object gets ``frame_id``
    ``assistant:<turn_id>:<n>`` (``n`` its history index) unless it has one; any other chunk passes unchanged."""

    def stamp(chunk: str, n: int) -> str:
        frame = json_object(chunk)
        if frame is None or "frame_id" in frame:
            return chunk
        frame["frame_id"] = feed_sources.assistant_frame_id(turn_id, n)
        return json.dumps(frame)

    return stamp


class LineStamper:
    """Stamps the turn's NDJSON lines: a line with no ``frame_id`` (one the generator never sent: a plain body, a
    timeout-style line, a stream handle's stream) gets ``assistant:<turn_id>:x<k>``; the first line carries
    ``history_ref``, keyed by the generator's ``history_key`` (a resumed turn's paused entry), else the turn id. A
    line that is not a JSON object passes unchanged. Without a turn id (no claim) every line passes unchanged."""

    def __init__(self, turn_id: str, history_key: str | None) -> None:
        self._turn_id = turn_id
        self._history_ref = feed_sources.assistant_ref(history_key, turn_id) if turn_id else None
        self._unmirrored = 0

    def __call__(self, line: str) -> str:
        if not self._turn_id:
            return line
        frame = json_object(line)
        if frame is None:
            return line
        if "frame_id" not in frame:
            frame["frame_id"] = feed_sources.unmirrored_frame_id(self._turn_id, self._unmirrored)
            self._unmirrored += 1
        if self._history_ref is not None:
            frame["history_ref"], self._history_ref = self._history_ref, None
        return json.dumps(frame) + "\n"


def json_object(text: str) -> dict[str, Any] | None:
    """``text`` parsed when it is one JSON object, else None."""
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None
