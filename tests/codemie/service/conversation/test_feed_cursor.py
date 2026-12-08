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

"""The feed cursor codec (v2): one position per live source, the seen decision ids, the state and decision
markers, and the conversation binding."""

import base64
import json

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.service.conversation.feed_cursor import (
    CURSOR_VERSION,
    MAX_SOURCES,
    FeedCursor,
    decode_cursor,
    encode_cursor,
)


def _raw(version: int, payload: object) -> str:
    body = bytes([version]) + json.dumps(payload).encode()
    return base64.urlsafe_b64encode(body).rstrip(b"=").decode()


def test_round_trip():
    cursor = FeedCursor(positions={"codeminion": 42, "assistant": 3}, seen_decision_ids=("b", "a"), state_marker="s1")
    decoded = decode_cursor(encode_cursor(cursor))
    assert decoded.positions == {"codeminion": 42, "assistant": 3}
    assert decoded.seen_decision_ids == ("a", "b")
    assert decoded.state_marker == "s1"


def test_round_trip_empty_position():
    decoded = decode_cursor(encode_cursor(FeedCursor()))
    assert decoded == FeedCursor(positions={}, seen_decision_ids=())


def test_encoding_is_padding_free_urlsafe_and_stable():
    first = encode_cursor(FeedCursor(positions={"b": 1, "a": 7}, seen_decision_ids=("y", "x")))
    second = encode_cursor(FeedCursor(positions={"a": 7, "b": 1}, seen_decision_ids=("x", "y")))
    assert first == second
    assert "=" not in first and "+" not in first and "/" not in first


def test_version_byte_is_first():
    raw = base64.urlsafe_b64decode(encode_cursor(FeedCursor(positions={"a": 1})) + "==")
    assert raw[0] == CURSOR_VERSION == 2


def test_accepts_padded_input():
    token = encode_cursor(FeedCursor(positions={"a": 3}, seen_decision_ids=("a",)))
    padded = token + "=" * (-len(token) % 4)
    assert decode_cursor(padded).positions == {"a": 3}


def test_unknown_optional_fields_are_ignored():
    token = _raw(CURSOR_VERSION, {"p": {"a": 5}, "d": [], "future": "x"})
    assert decode_cursor(token).positions == {"a": 5}


def test_a_missing_positions_key_is_no_position():
    assert decode_cursor(_raw(CURSOR_VERSION, {"d": []})).positions == {}


@pytest.mark.parametrize(
    "token",
    [
        "",
        "!!!not-base64!!!",
        base64.urlsafe_b64encode(bytes([CURSOR_VERSION]) + b"not json").decode(),
        _raw(CURSOR_VERSION, [1, 2]),
        _raw(CURSOR_VERSION, {"p": 5, "d": []}),
        _raw(CURSOR_VERSION, {"p": {"a": "5"}, "d": []}),
        _raw(CURSOR_VERSION, {"p": {"a": True}, "d": []}),
        _raw(CURSOR_VERSION, {"p": {"a": -1}, "d": []}),
        _raw(CURSOR_VERSION, {"p": {f"s{n}": 1 for n in range(MAX_SOURCES + 1)}, "d": []}),
        _raw(CURSOR_VERSION, {"p": {"a": 1}, "d": "abc"}),
        _raw(CURSOR_VERSION, {"p": {"a": 1}, "d": [1]}),
        _raw(CURSOR_VERSION, {"p": {"a": 1}, "d": [], "s": 5}),
        _raw(CURSOR_VERSION + 1, {"p": {"a": 1}, "d": []}),
        _raw(1, {"o": 1, "d": []}),
        _raw(0, {"p": {"a": 1}, "d": []}),
        base64.urlsafe_b64encode(b"\xff\xfe\xfd").decode(),
    ],
)
def test_malformed_cursor_is_422(token):
    with pytest.raises(ExtendedHTTPException) as exc:
        decode_cursor(token)
    assert exc.value.code == 422


def test_up_to_max_sources_positions_are_accepted():
    token = _raw(CURSOR_VERSION, {"p": {f"s{n}": n for n in range(MAX_SOURCES)}, "d": []})
    assert len(decode_cursor(token).positions) == MAX_SOURCES


def test_round_trip_keeps_the_open_decisions_marker():
    decoded = decode_cursor(encode_cursor(FeedCursor(seen_decision_ids=("a",), decision_marker="h1")))
    assert decoded.decision_marker == "h1"
    assert decode_cursor(encode_cursor(FeedCursor())).decision_marker is None


def test_non_string_decisions_marker_is_422():
    with pytest.raises(ExtendedHTTPException):
        decode_cursor(_raw(CURSOR_VERSION, {"p": {}, "d": [], "h": 5}))


def test_a_cursor_is_bound_to_the_conversation_it_was_issued_for():
    token = encode_cursor(FeedCursor(positions={"a": 4}), "conv-a")

    assert decode_cursor(token, "conv-a").positions == {"a": 4}
    with pytest.raises(ExtendedHTTPException) as exc:
        decode_cursor(token, "conv-b")
    assert exc.value.code == 422


def test_an_unbound_cursor_is_refused_for_a_conversation():
    with pytest.raises(ExtendedHTTPException) as exc:
        decode_cursor(encode_cursor(FeedCursor(positions={"a": 4})), "conv-a")
    assert exc.value.code == 422


def test_too_many_seen_decision_ids_is_422():
    with pytest.raises(ExtendedHTTPException) as exc:
        decode_cursor(_raw(CURSOR_VERSION, {"p": {}, "d": [f"i{n}" for n in range(5000)]}))
    assert exc.value.code == 422
    assert (
        len(decode_cursor(_raw(CURSOR_VERSION, {"p": {}, "d": [f"i{n}" for n in range(100)]})).seen_decision_ids) == 100
    )
