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

"""Protocol client: request shapes, clamping, local refusals and the answer pipeline (spec Components 4, AC4)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from dataclasses import FrozenInstanceError, dataclass, field
from typing import Any

import httpx
import pytest

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.service.codeminions.channel import fence
from codemie.service.codeminions.channel.answers import contract_for
from codemie.service.codeminions.channel.client import (
    DEFAULT_TIMING,
    ChannelClient,
    ChannelTiming,
    HelloAnswer,
    UnavailableTransport,
)
from codemie.service.codeminions.channel.errors import (
    ChannelError,
    ChannelProtocolError,
    ContractUnsupported,
    Fenced,
    HostUnavailable,
    InvalidRequest,
    MessageTooLarge,
    StaleLease,
    StateNotSaved,
)
from codemie.service.codeminions.sandbox.values import ChannelAddress

TOKEN = "tok-secret-1"
SESSION = "sess-1"
STREAM = "stream-a"
ADDRESS = ChannelAddress(base_url="https://router", authority="actor.example", headers=(("X-Route", "r1"),))
TIMING = ChannelTiming(wait_margin_s=7, request_timeout_s=11, pool_timeout_s=1, pool_size=1)
EPOCH = 3
VERSION = contract_module.current()


@dataclass
class Call:
    address: ChannelAddress
    method: str
    path: str
    headers: dict
    json: Any
    params: Any
    read_timeout: float


@dataclass
class FakeTransport:
    answers: list[httpx.Response] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)
    timing: ChannelTiming = TIMING

    async def request(self, address, method, path, *, headers, json=None, params=None, read_timeout):  # noqa: PLR0913
        self.calls.append(Call(address, method, path, dict(headers), json, params, read_timeout))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _answer(status: int, body: Any = None) -> httpx.Response:
    return httpx.Response(status, content=b"" if body is None else json.dumps(body).encode())


def _hello_body(stream: str = STREAM, latest: int = 10) -> dict:
    return {
        "version": VERSION,
        "accepts": ["session.start"],
        "epoch": 3,
        "latest_seq": latest,
        "oldest_seq": 1,
        "stream": stream,
        "acp": None,
        "event_max_bytes": 1048576,
    }


def _client(*answers: httpx.Response) -> tuple[ChannelClient, FakeTransport]:
    transport = FakeTransport(list(answers))
    return ChannelClient(transport), transport


@pytest.mark.asyncio
async def test_events_clamps_wait_and_max():
    client, transport = _client(_answer(200, {"events": [], "latest_seq": 5, "stream": STREAM}))
    await client.events(ADDRESS, TOKEN, SESSION, STREAM, after=5, wait=99, max=10**6, version=VERSION)
    call = transport.calls[0]
    assert (call.method, call.path) == ("GET", "/v1/events")
    assert call.params == {"after": 5, "wait": 25, "max": 1000}
    assert call.read_timeout == 25 + TIMING.wait_margin_s
    assert call.headers["Codeminions-Channel"] == TOKEN
    assert call.headers["Codeminions-Contract"] == str(VERSION)


@pytest.mark.asyncio
async def test_events_poll_timeout_comes_from_the_transports_timing():
    transport = FakeTransport(
        [_answer(200, {"events": [], "latest_seq": 5, "stream": STREAM})],
        timing=dataclasses.replace(TIMING, wait_margin_s=3),
    )
    client = ChannelClient(transport)

    await client.events(ADDRESS, TOKEN, SESSION, STREAM, after=5, wait=20, max=10, version=VERSION)

    assert transport.calls[0].read_timeout == 20 + 3


@pytest.mark.asyncio
async def test_bodies_pass_e2_schemas():
    contract = contract_for(VERSION)
    client, transport = _client(
        _answer(200, _hello_body()),
        _answer(200, _hello_body()),
        _answer(202, {"received": "m1"}),
        _answer(204),
    )
    await client.hello(ADDRESS, TOKEN, SESSION, STREAM, after_seq=0, lease_epoch=EPOCH, version=VERSION)
    await client.hello(
        ADDRESS,
        TOKEN,
        SESSION,
        STREAM,
        after_seq=4,
        reclaim={"current": "old", "new": TOKEN},
        lease_epoch=EPOCH,
        version=VERSION,
    )
    await client.send(ADDRESS, TOKEN, SESSION, STREAM, "m1", "session.stop", {}, lease_epoch=EPOCH, version=VERSION)
    await client.ack(ADDRESS, TOKEN, SESSION, STREAM, 7, version=VERSION)
    plain, reclaimed, sent, acked = transport.calls
    for call, name in ((plain, "hello"), (reclaimed, "hello"), (sent, "message"), (acked, "ack")):
        assert call.method == "POST"
        contract.check_envelope(name, call.json)
    assert "reclaim" not in plain.json
    assert reclaimed.json["reclaim"] == {"current": "old", "new": TOKEN}
    assert plain.json["token"] == TOKEN
    assert plain.json["contract"] == VERSION
    assert sent.json["stream"] == acked.json["stream"] == STREAM
    assert (plain.path, sent.path, acked.path) == ("/v1/hello", "/v1/messages", "/v1/ack")
    assert all(c.read_timeout == TIMING.request_timeout_s for c in transport.calls)


@pytest.mark.asyncio
async def test_hello_returns_frozen_answer():
    client, _ = _client(_answer(200, _hello_body(latest=12)))
    answer = await client.hello(ADDRESS, TOKEN, SESSION, None, after_seq=0, lease_epoch=EPOCH, version=VERSION)
    assert answer == HelloAnswer(
        version=VERSION, epoch=3, latest_seq=12, oldest_seq=1, stream=STREAM, event_max_bytes=1048576
    )
    with pytest.raises(FrozenInstanceError):
        answer.epoch = 9


@pytest.mark.asyncio
async def test_hello_reads_the_start_id_when_the_host_sends_one():
    client, _ = _client(_answer(200, {**_hello_body(), "start_id": "run-9"}))

    answer = await client.hello(ADDRESS, TOKEN, SESSION, None, after_seq=0, lease_epoch=EPOCH, version=VERSION)

    assert answer.start_id == "run-9"


@pytest.mark.asyncio
async def test_hello_without_a_start_id_is_unknown_not_a_restart():
    client, _ = _client(_answer(200, _hello_body()))

    answer = await client.hello(ADDRESS, TOKEN, SESSION, None, after_seq=0, lease_epoch=EPOCH, version=VERSION)

    assert answer.start_id is None


@pytest.mark.asyncio
async def test_send_returns_whether_received_matches():
    client, _ = _client(_answer(202, {"received": "m1"}), _answer(202, {"received": "other"}))
    assert (
        await client.send(ADDRESS, TOKEN, SESSION, STREAM, "m1", "session.stop", {}, lease_epoch=EPOCH, version=VERSION)
        is True
    )
    assert (
        await client.send(ADDRESS, TOKEN, SESSION, STREAM, "m1", "session.stop", {}, lease_epoch=EPOCH, version=VERSION)
        is False
    )


@pytest.mark.asyncio
async def test_send_refuses_invalid_payload_before_io():
    client, transport = _client()
    with pytest.raises(InvalidRequest) as info:
        await client.send(
            ADDRESS,
            TOKEN,
            SESSION,
            STREAM,
            "m1",
            "session.start",
            {"egress": "SECRET-PAYLOAD"},
            lease_epoch=EPOCH,
            version=VERSION,
        )
    assert transport.calls == []
    assert "SECRET-PAYLOAD" not in str(info.value)


@pytest.mark.asyncio
async def test_send_refuses_invalid_envelope_before_io():
    client, transport = _client()
    with pytest.raises(InvalidRequest):
        await client.send(ADDRESS, TOKEN, SESSION, STREAM, "", "session.stop", {}, lease_epoch=EPOCH, version=VERSION)
    assert transport.calls == []


@pytest.mark.asyncio
async def test_send_over_message_max_bytes_refused_locally():
    client, transport = _client()
    big = {"text": "x" * contract_for(VERSION).limits["message_max_bytes"]}
    with pytest.raises(MessageTooLarge):
        await client.send(
            ADDRESS, TOKEN, SESSION, STREAM, "m1", "unknown.kind", big, lease_epoch=EPOCH, version=VERSION
        )
    assert transport.calls == []


@pytest.mark.asyncio
async def test_failure_answer_raises_typed_error():
    client, _ = _client(_answer(409, {"code": "fenced"}))
    with pytest.raises(Fenced):
        await client.send(ADDRESS, TOKEN, SESSION, STREAM, "m1", "session.stop", {}, lease_epoch=EPOCH, version=VERSION)


@pytest.mark.asyncio
async def test_health_uses_request_timeout():
    client, transport = _client(_answer(200, {"state": "ready", "version": VERSION, "image_version": "i1"}))
    await client.health(ADDRESS, TOKEN, SESSION, STREAM, version=VERSION)
    call = transport.calls[0]
    assert (call.method, call.path, call.read_timeout) == ("GET", "/v1/health", TIMING.request_timeout_s)


@pytest.mark.asyncio
async def test_hello_with_another_version_is_contract_unsupported():
    client, _ = _client(_answer(200, {**_hello_body(), "version": VERSION + 1}))
    with pytest.raises(ContractUnsupported) as info:
        await client.hello(ADDRESS, TOKEN, SESSION, None, after_seq=0, lease_epoch=EPOCH, version=VERSION)
    assert info.value.versions == [VERSION + 1]


@pytest.mark.asyncio
async def test_send_measures_size_as_the_wire_does():
    limit = contract_for(VERSION).limits["message_max_bytes"]
    client, transport = _client(_answer(202, {"received": "m1"}))
    text = "\u00e9" * (limit // 3)  # 2 UTF-8 bytes each, 6 bytes each when ASCII-escaped
    assert (
        await client.send(
            ADDRESS, TOKEN, SESSION, STREAM, "m1", "unknown.kind", {"text": text}, lease_epoch=EPOCH, version=VERSION
        )
        is True
    )
    assert len(transport.calls) == 1


@pytest.mark.asyncio
async def test_send_refuses_non_strict_json_before_io():
    client, transport = _client()
    for value in (float("nan"), float("inf")):
        with pytest.raises(InvalidRequest):
            await client.send(
                ADDRESS, TOKEN, SESSION, STREAM, "m1", "unknown.kind", {"x": value}, lease_epoch=EPOCH, version=VERSION
            )
    assert transport.calls == []


@pytest.mark.asyncio
async def test_untyped_failure_is_wrapped_and_logged_with_session(codemie_logs):
    client, _ = _client(RuntimeError("boom"))
    with pytest.raises(ChannelProtocolError):
        await client.health(ADDRESS, TOKEN, SESSION, STREAM, version=VERSION)
    assert SESSION in codemie_logs.text()
    assert TOKEN not in codemie_logs.text()


class _Trickle(httpx.AsyncByteStream):
    async def __aiter__(self):
        while True:
            yield b" "
            await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_slow_drip_answer_hits_the_call_deadline():
    transport = FakeTransport([httpx.Response(200, stream=_Trickle())])
    transport.timing = dataclasses.replace(TIMING, request_timeout_s=0.1)
    client = ChannelClient(transport)
    with pytest.raises(HostUnavailable):
        await client.health(ADDRESS, TOKEN, SESSION, STREAM, version=VERSION)


def test_check_message_refuses_without_any_transport_call():
    client, transport = _client()
    limit = contract_for(VERSION).limits["message_max_bytes"]
    client.check_message("m1", "unknown.kind", {"text": "ok"}, version=VERSION)  # stream defaults to the placeholder
    with pytest.raises(MessageTooLarge):
        client.check_message("m1", "unknown.kind", {"text": "x" * limit}, version=VERSION)
    with pytest.raises(InvalidRequest):
        client.check_message("m1", "unknown.kind", {"x": float("nan")}, version=VERSION)
    with pytest.raises(InvalidRequest):
        client.check_message("", "session.stop", {}, version=VERSION)
    with pytest.raises(InvalidRequest):
        client.check_message("m1", "session.start", {"egress": "SECRET-PAYLOAD"}, version=VERSION)
    assert transport.calls == []


@pytest.mark.asyncio
async def test_lapsed_fence_stops_the_call_before_the_transport():
    client, transport = _client(_answer(200, {"state": "ready", "version": VERSION, "image_version": "i1"}))
    with fence.fenced(lambda: False):
        with pytest.raises(fence.OwnershipLapsed) as raised:
            await client.health(ADDRESS, TOKEN, SESSION, STREAM, version=VERSION)
    assert not isinstance(raised.value, (ChannelError, ChannelProtocolError))
    assert transport.calls == []


@pytest.mark.asyncio
async def test_open_fence_and_unset_fence_allow_calls():
    body = {"state": "ready", "version": VERSION, "image_version": "i1"}
    client, transport = _client(_answer(200, body), _answer(200, body))
    await client.health(ADDRESS, TOKEN, SESSION, STREAM, version=VERSION)
    with fence.fenced(lambda: True):
        await client.health(ADDRESS, TOKEN, SESSION, STREAM, version=VERSION)
    assert len(transport.calls) == 2


@pytest.mark.asyncio
async def test_a_call_speaks_the_version_it_is_given_and_clamps_with_its_limits(synthetic_contract):
    limits = contract_module._index()["versions"][str(synthetic_contract)]["limits"]
    limits.update(wait_max_s=5, max_events=7)
    client, transport = _client(
        _answer(200, {"events": [], "latest_seq": 5, "stream": STREAM}),
        _answer(200, {"events": [], "latest_seq": 5, "stream": STREAM}),
    )
    await client.events(ADDRESS, TOKEN, SESSION, STREAM, after=5, wait=99, max=10**6, version=synthetic_contract)
    await client.events(ADDRESS, TOKEN, SESSION, STREAM, after=5, wait=99, max=10**6, version=synthetic_contract - 1)
    at_n, below = transport.calls
    assert at_n.headers["Codeminions-Contract"] == str(synthetic_contract)
    assert at_n.params == {"after": 5, "wait": 5, "max": 7}
    assert below.headers["Codeminions-Contract"] == str(synthetic_contract - 1)
    assert below.params == {"after": 5, "wait": 25, "max": 1000}


@pytest.mark.asyncio
async def test_hello_offers_the_given_version_and_refuses_another_answer(synthetic_contract):
    older = synthetic_contract - 1
    client, transport = _client(
        _answer(200, {**_hello_body(), "version": older}),
        _answer(200, {**_hello_body(), "version": synthetic_contract}),
    )
    answer = await client.hello(ADDRESS, TOKEN, SESSION, None, after_seq=0, lease_epoch=EPOCH, version=older)
    assert answer.version == older
    with pytest.raises(ContractUnsupported) as info:
        await client.hello(ADDRESS, TOKEN, SESSION, None, after_seq=0, lease_epoch=EPOCH, version=older)
    assert info.value.versions == [synthetic_contract]
    assert [c.json["contract"] for c in transport.calls] == [older, older]
    assert [c.headers["Codeminions-Contract"] for c in transport.calls] == [str(older), str(older)]


@pytest.mark.asyncio
async def test_unavailable_transport_refuses_every_request_with_default_timing():
    transport = UnavailableTransport()

    with pytest.raises(HostUnavailable):
        await ChannelClient(transport).health(ADDRESS, TOKEN, SESSION, STREAM, version=VERSION)
    await transport.close()
    assert (
        transport.timing
        == DEFAULT_TIMING
        == ChannelTiming(wait_margin_s=10, request_timeout_s=10, pool_timeout_s=5, pool_size=200)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 413, 503])
async def test_a_bodyless_status_with_a_platform_text_body_keeps_its_typed_error(status):
    """Stand fix 2: the contract's 401, 413 and 503 carry no body ("A platform ``503`` (for example at suspend) is
    retried"), but the sandbox platform's router answers them with its own text body. The ack sent while the
    phase-switch snapshot suspends the actor got such a 503 and was turned into ChannelProtocolError by decoding the
    text; the status alone decides the error."""
    expected = {401: "HostMoved", 413: "MessageTooLarge", 503: "HostUnavailable"}[status]
    client, _ = _client(httpx.Response(status, content=b"upstream connect error or disconnect/reset before headers"))

    with pytest.raises(ChannelError) as raised:
        await client.ack(ADDRESS, TOKEN, SESSION, STREAM, 3, version=VERSION)

    assert type(raised.value).__name__ == expected


@pytest.mark.asyncio
async def test_a_success_or_failure_answer_that_is_not_json_is_still_a_protocol_error():
    client, _ = _client(httpx.Response(204, content=b"not json"), httpx.Response(409, content=b"not json"))

    with pytest.raises(ChannelProtocolError):
        await client.ack(ADDRESS, TOKEN, SESSION, STREAM, 3, version=VERSION)
    with pytest.raises(ChannelProtocolError):
        await client.ack(ADDRESS, TOKEN, SESSION, STREAM, 3, version=VERSION)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (httpx.Response(200, content=b"<html>not json</html>"), "answer is not decodable JSON (JSONDecodeError)"),
        (httpx.Response(502, content=b"bad gateway"), "events answer 502: unexpected status"),
    ],
)
async def test_an_events_protocol_error_is_logged_with_its_reason_not_its_body(answer, reason, codemie_logs):
    """Stand fix 6: the line of a failed call names the reason (status and rule), never the body or the token."""
    client, _ = _client(answer)

    with pytest.raises(ChannelProtocolError):
        await client.events(ADDRESS, TOKEN, SESSION, STREAM, after=0, wait=1, max=10, version=VERSION)

    text = codemie_logs.text()
    assert f"CodeMinions channel events for session {SESSION} raised ChannelProtocolError: {reason}" in text
    assert "not json" not in text and "bad gateway" not in text and TOKEN not in text


@pytest.mark.asyncio
async def test_hello_and_messages_carry_the_lease_epoch_and_ack_does_not():
    client, transport = _client(_answer(200, _hello_body()), _answer(202, {"received": "m1"}), _answer(204))
    await client.hello(ADDRESS, TOKEN, SESSION, STREAM, after_seq=0, lease_epoch=7, version=VERSION)
    await client.send(ADDRESS, TOKEN, SESSION, STREAM, "m1", "session.stop", {}, lease_epoch=7, version=VERSION)
    await client.ack(ADDRESS, TOKEN, SESSION, STREAM, 1, version=VERSION)
    hello, sent, acked = transport.calls
    assert hello.json["lease_epoch"] == sent.json["lease_epoch"] == 7
    assert "lease_epoch" not in acked.json


def test_a_message_without_a_lease_epoch_breaks_the_envelope():
    contract = contract_for(VERSION)
    body = ChannelClient(FakeTransport()).check_message("m1", "session.stop", {}, STREAM, version=VERSION)
    del body["lease_epoch"]
    with pytest.raises(Exception, match="lease_epoch"):
        contract.check_envelope("message", body)


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["hello", "send"])
async def test_stale_lease_is_typed_with_both_epochs_and_never_host_moved(call):
    client, _ = _client(_answer(409, {"code": "stale_lease", "lease_epoch": 9}))
    with pytest.raises(StaleLease) as raised:
        if call == "hello":
            await client.hello(ADDRESS, TOKEN, SESSION, STREAM, after_seq=0, lease_epoch=4, version=VERSION)
        else:
            await client.send(ADDRESS, TOKEN, SESSION, STREAM, "m1", "session.stop", {}, lease_epoch=4, version=VERSION)
    assert (raised.value.lease_epoch, raised.value.sent_epoch) == (9, 4)
    assert not raised.value.retryable


@pytest.mark.asyncio
async def test_state_not_saved_sends_the_same_request_again_once():
    client, transport = _client(
        _answer(500, {"code": "state_not_saved", "detail": "disk full"}), _answer(202, {"received": "m1"})
    )
    assert await client.send(ADDRESS, TOKEN, SESSION, STREAM, "m1", "session.stop", {}, lease_epoch=2, version=VERSION)
    first, second = transport.calls
    assert first.json == second.json
    assert second.json["message_id"] == "m1"


@pytest.mark.asyncio
async def test_state_not_saved_twice_reaches_the_caller_retryable():
    body = {"code": "state_not_saved", "detail": "disk full"}
    client, transport = _client(_answer(500, body), _answer(500, body))
    with pytest.raises(StateNotSaved) as raised:
        await client.hello(ADDRESS, TOKEN, SESSION, STREAM, after_seq=0, lease_epoch=2, version=VERSION)
    assert raised.value.retryable
    assert len(transport.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, {"code": "other"}, "not json"])
async def test_any_other_500_stays_a_protocol_error_and_is_not_resent(body):
    answer = httpx.Response(500, content=body.encode()) if isinstance(body, str) else _answer(500, body)
    client, transport = _client(answer)
    with pytest.raises(ChannelProtocolError):
        await client.send(ADDRESS, TOKEN, SESSION, STREAM, "m1", "session.stop", {}, lease_epoch=2, version=VERSION)
    assert len(transport.calls) == 1
