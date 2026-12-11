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

"""Every frame of a ``turn_frames`` item gets a stable ``frame_id``: source, event seq and index in the event."""

from __future__ import annotations

import json

from codemie.chains.base import StreamedGenerationResult
from codemie.service.conversation.feed_sources import FeedFrame, TurnFramesItem, frame_id


def _item(seq: int, *chunks: str) -> TurnFramesItem:
    return TurnFramesItem(
        source="codeminion",
        history_ref={"kind": "codeminion", "ref": "s-1:0"},
        seq=seq,
        time="2026-12-01T00:00:00Z",
        kind="agent.update",
        origin="agent",
        chat=[StreamedGenerationResult(generated_chunk=chunk) for chunk in chunks],
    )


def test_each_frame_gets_source_seq_and_index():
    item = _item(7, "a", "b")

    assert [frame.frame_id for frame in item.chat] == ["codeminion:7:0", "codeminion:7:1"]
    assert all(isinstance(frame, FeedFrame) for frame in item.chat)
    assert [frame.generated_chunk for frame in item.chat] == ["a", "b"]


def test_the_same_event_read_twice_has_the_same_ids():
    assert [f.frame_id for f in _item(9, "x").chat] == [f.frame_id for f in _item(9, "y").chat]
    assert frame_id("codeminion", 9, 0) == "codeminion:9:0"


def test_the_id_survives_the_wire_round_trip():
    wire = json.loads(_item(3, "a").model_dump_json())

    assert wire["chat"][0]["frame_id"] == "codeminion:3:0"
    assert TurnFramesItem.model_validate(wire).chat[0].frame_id == "codeminion:3:0"


def test_an_identified_frame_keeps_its_id():
    kept = FeedFrame(frame_id="other:1:0", generated_chunk="a")
    item = TurnFramesItem(
        source="codeminion",
        history_ref={"kind": "codeminion", "ref": "s-1:0"},
        seq=5,
        time="t",
        kind="agent.update",
        origin="agent",
        chat=[kept],
    )

    assert item.chat[0].frame_id == "other:1:0"
