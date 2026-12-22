# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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


"""Characterization of strip_stream framing the SSE adapter relies on (EPMCDME-18266)."""

import json

from codemie.service.assistant import tool_output_visibility as tov


def _line(**kw):
    return json.dumps(kw) + "\n"


def test_strip_stream_keeps_bytes_chunks_as_bytes():
    out = list(tov.strip_stream(iter([_line(generated_chunk="a").encode()])))
    assert isinstance(out[0], bytes)
    assert json.loads(out[0])["generated_chunk"] == "a"


def test_strip_stream_multi_line_chunk_is_stripped_per_line():
    chunk = _line(thought={"id": "1"}) + _line(generated_chunk="a")
    out = list(tov.strip_stream(iter([chunk])))
    assert len(out) == 1 and out[0].count("\n") == 1


def test_strip_stream_drops_lines_split_across_chunks():
    full = _line(generated_chunk="a")
    out = list(tov.strip_stream(iter([full[:10], full[10:]])))
    assert out == []


def test_strip_stream_drops_unparseable_line_and_keeps_next():
    out = list(tov.strip_stream(iter(["garbage\n", _line(generated_chunk="b")])))
    assert len(out) == 1 and json.loads(out[0])["generated_chunk"] == "b"


def test_strip_stream_closes_source():
    closed = []

    def gen():
        try:
            yield _line(generated_chunk="a")
        finally:
            closed.append(True)

    list(tov.strip_stream(gen()))
    assert closed == [True]
