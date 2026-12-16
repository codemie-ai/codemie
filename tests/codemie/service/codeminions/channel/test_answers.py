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

"""Answer pipeline: read cap, decode, schema check, typed failures and the Host-moved rule (spec AC5/AC6)."""

from __future__ import annotations

import ssl

import httpx
import pytest

from codemie.service.codeminions.channel.answers import (
    SMALL_ANSWER_CAP,
    answer_cap,
    classify,
    contract_for,
    decode,
    read_capped,
)
from codemie.service.codeminions.channel.errors import (
    ChannelProtocolError,
    ChannelUnauthorized,
    ContractUnsupported,
    Fenced,
    HostMoved,
    HostRefused,
    HostUnavailable,
    InvalidRequest,
    MessageTooLarge,
    SeqAhead,
    SeqGap,
    StreamMismatch,
)

STREAM = "stream-a"
OTHER = "stream-b"


@pytest.fixture(scope="module")
def contract():
    return contract_for(1)


def _hello_answer(stream: str = STREAM, latest: int = 10) -> dict:
    return {
        "version": 1,
        "accepts": ["prompt"],
        "epoch": 3,
        "latest_seq": latest,
        "oldest_seq": 1,
        "stream": stream,
        "acp": None,
        "event_max_bytes": 1048576,
    }


# Rows of the contract failure table (README:182-191), with no caller stream or position so no Host-moved check fires.
FAILURE_ROWS = [
    ("messages", 409, {"code": "fenced"}, Fenced, {}),
    ("hello", 409, {"code": "seq_gap", "oldest_seq": 5, "latest_seq": 9}, SeqGap, {"oldest_seq": 5, "latest_seq": 9}),
    (
        "ack",
        409,
        {"code": "seq_ahead", "latest_seq": 4, "stream": STREAM, "epoch": 2},
        SeqAhead,
        {"latest_seq": 4, "stream": STREAM, "epoch": 2},
    ),
    (
        "messages",
        409,
        {"code": "stream_mismatch", "stream": OTHER, "latest_seq": 7},
        StreamMismatch,
        {"stream": OTHER, "latest_seq": 7},
    ),
    ("messages", 413, None, MessageTooLarge, {}),
    ("hello", 401, None, ChannelUnauthorized, {}),
    ("ack", 400, {"code": "invalid_request", "detail": "no stream"}, InvalidRequest, {"detail": "no stream"}),
    ("hello", 400, {"code": "contract_unsupported", "versions": [2, 3]}, ContractUnsupported, {"versions": [2, 3]}),
    ("events", 503, None, HostUnavailable, {}),
]

# Rows of the Components 5 table that name HostMoved: (call, status, body, stream, position, cause type).
HOST_MOVED_ROWS = [
    *[(call, 401, None, STREAM, 3, ChannelUnauthorized) for call in ("messages", "events", "ack", "health")],
    *[
        (call, 409, {"code": "stream_mismatch", "stream": OTHER, "latest_seq": 7}, STREAM, None, StreamMismatch)
        for call in ("messages", "ack")
    ],
    *[
        (call, 409, {"code": "seq_ahead", "latest_seq": 4, "stream": STREAM}, STREAM, 9, SeqAhead)
        for call in ("ack", "hello")
    ],
]


@pytest.mark.parametrize(("call", "status", "body", "error", "fields"), FAILURE_ROWS)
def test_failure_rows_map_to_typed_errors(contract, call, status, body, error, fields):
    with pytest.raises(error) as info:
        classify(call, status, body, contract, stream=None, position=None)
    assert type(info.value) is error
    for name, value in fields.items():
        assert getattr(info.value, name) == value


@pytest.mark.parametrize(("call", "status", "body", "stream", "position", "cause"), HOST_MOVED_ROWS)
def test_host_moved_rows_carry_their_cause(contract, call, status, body, stream, position, cause):
    with pytest.raises(HostMoved) as info:
        classify(call, status, body, contract, stream=stream, position=position)
    assert type(info.value.cause) is cause
    if body is not None:
        assert info.value.stream == body["stream"]
        assert info.value.latest_seq == body["latest_seq"]
    assert info.value.answer is None


def test_hello_401_is_unauthorized_not_host_moved(contract):
    with pytest.raises(ChannelUnauthorized) as info:
        classify("hello", 401, None, contract, stream=STREAM, position=99)
    assert type(info.value) is ChannelUnauthorized


def test_events_empty_below_after_is_host_moved(contract):
    body = {"events": [], "latest_seq": 2, "stream": STREAM}
    with pytest.raises(HostMoved) as info:
        classify("events", 200, body, contract, stream=STREAM, position=5)
    assert info.value.cause is None
    assert (info.value.stream, info.value.latest_seq) == (STREAM, 2)


def test_none_stream_skips_comparison(contract):
    body = _hello_answer(stream=OTHER, latest=10)
    assert classify("hello", 200, body, contract, stream=None, position=0) == body
    events = {"events": [], "latest_seq": 5, "stream": OTHER}
    assert classify("events", 200, events, contract, stream=None, position=5) == events


def test_success_answers_pass_through(contract):
    assert classify("messages", 202, {"received": "m-1"}, contract, stream=STREAM, position=None) == {"received": "m-1"}
    health = {"state": "ready", "version": 1, "image_version": "1.0"}
    assert classify("health", 200, health, contract, stream=STREAM, position=None) == health
    assert classify("ack", 204, None, contract, stream=STREAM, position=3) is None


def test_hello_200_host_moved_carries_answer(contract):
    body = _hello_answer(stream=OTHER, latest=10)
    with pytest.raises(HostMoved) as info:
        classify("hello", 200, body, contract, stream=STREAM, position=4)
    assert info.value.answer == body
    assert info.value.cause is None
    assert (info.value.stream, info.value.latest_seq) == (OTHER, 10)


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]):
        self.chunks = chunks
        self.served = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.served += 1
            yield chunk


@pytest.mark.asyncio
async def test_read_capped_returns_body_and_closes():
    response = httpx.Response(200, stream=httpx.ByteStream(b'{"a": 1}'))
    assert await read_capped(response, 64) == b'{"a": 1}'
    assert response.is_closed


@pytest.mark.asyncio
async def test_oversize_body_deep_nesting_and_bad_json_are_protocol_errors():
    stream = _Chunks([b"x" * 10] * 100)
    response = httpx.Response(200, stream=stream)
    with pytest.raises(ChannelProtocolError):
        await read_capped(response, 25)
    assert response.is_closed
    assert stream.served == 3

    with pytest.raises(ChannelProtocolError):
        decode(b"[" * 100_000 + b"]" * 100_000)
    with pytest.raises(ChannelProtocolError):
        decode(b"\x80\x81 not utf-8")
    with pytest.raises(ChannelProtocolError):
        decode(b"{not json")
    assert decode(b"") is None
    assert decode(b'{"a": [1]}') == {"a": [1]}


def test_409_body_breaking_schema_is_protocol_error(contract):
    for body in (
        {"code": "seq_gap", "oldest_seq": 1},
        {"code": "no_such_code"},
        None,
        ["fenced"],
        {"code": "stream_mismatch", "stream": "", "latest_seq": 1},
        {"code": "seq_ahead", "latest_seq": -1, "stream": STREAM},
    ):
        with pytest.raises(ChannelProtocolError):
            classify("hello", 409, body, contract, stream=STREAM, position=0)


def test_bad_success_and_unexpected_status_are_protocol_errors(contract):
    with pytest.raises(ChannelProtocolError):
        classify("events", 200, {"events": []}, contract, stream=STREAM, position=0)
    with pytest.raises(ChannelProtocolError):
        classify("ack", 200, {"seq": 1}, contract, stream=STREAM, position=0)
    with pytest.raises(ChannelProtocolError):
        classify("events", 500, None, contract, stream=STREAM, position=0)
    with pytest.raises(ChannelProtocolError):
        classify("messages", 400, {"code": "fenced"}, contract, stream=STREAM, position=None)


@pytest.mark.parametrize("status", [403, 404, 405, 422])
def test_other_4xx_is_a_host_refusal_carrying_its_status(contract, status):
    with pytest.raises(HostRefused) as refused:
        classify("messages", status, None, contract, stream=STREAM, position=None)
    assert refused.value.status == status
    assert not refused.value.retryable


@pytest.mark.parametrize("status", [408, 429])
def test_timeout_and_rate_limit_4xx_are_transient(contract, status):
    with pytest.raises(HostUnavailable):
        classify("messages", status, None, contract, stream=STREAM, position=None)


def test_answer_cap_by_call_and_status(contract):
    assert answer_cap("events", 200, contract) == contract.limits["answer_max_bytes"]
    assert answer_cap("events", 409, contract) == SMALL_ANSWER_CAP
    for call in ("hello", "ack", "health", "messages"):
        assert answer_cap(call, 200, contract) == SMALL_ANSWER_CAP
    assert SMALL_ANSWER_CAP == 64 * 1024
    assert contract_for(1) is contract


@pytest.mark.asyncio
async def test_encoded_answer_refused_before_any_byte_is_read():
    stream = _Chunks([b"x" * 10])
    response = httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=stream)
    with pytest.raises(ChannelProtocolError):
        await read_capped(response, 1024)
    assert stream.served == 0
    assert response.is_closed

    plain = httpx.Response(200, headers={"Content-Encoding": "identity"}, stream=httpx.ByteStream(b"{}"))
    assert await read_capped(plain, 64) == b"{}"


class _Failing(httpx.AsyncByteStream):
    def __init__(self, error: BaseException):
        self.error = error

    async def __aiter__(self):
        yield b"{"
        raise self.error


@pytest.mark.asyncio
async def test_decoding_and_tls_read_errors_are_typed():
    response = httpx.Response(200, stream=_Failing(httpx.DecodingError("bad gzip")))
    with pytest.raises(ChannelProtocolError):
        await read_capped(response, 1024)
    assert response.is_closed

    # A raw TLS read error is a host that did not answer; the router transport maps its own (test_transport.py).
    response = httpx.Response(200, stream=_Failing(ssl.SSLError(1, "tlsv1 alert")))
    with pytest.raises(HostUnavailable):
        await read_capped(response, 1024)
    assert response.is_closed


def test_put_failed_refusal_is_a_per_file_refusal_naming_its_file_id(contract):
    from codemie.service.codeminions.channel.delivery import is_refusal
    from codemie.service.codeminions.channel.errors import FilePutRefused

    with pytest.raises(FilePutRefused) as refused:
        classify("messages", 409, {"code": "put_failed", "file_id": "f-1"}, contract, stream=STREAM, position=None)
    assert refused.value.file_id == "f-1"
    assert is_refusal(refused.value)


def test_put_failed_without_a_file_id_refuses_the_message_that_was_answered(contract):
    from codemie.service.codeminions.channel.delivery import is_refusal
    from codemie.service.codeminions.channel.errors import FilePutRefused

    with pytest.raises(FilePutRefused) as refused:
        classify("messages", 409, {"code": "put_failed"}, contract, stream=STREAM, position=None)
    assert refused.value.file_id is None
    assert is_refusal(refused.value)
