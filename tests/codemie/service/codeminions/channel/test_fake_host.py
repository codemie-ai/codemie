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

"""The fake host follows the host lifecycle: first-hello session binding, one ``session.start`` and the stop
refusals."""

from __future__ import annotations


import pytest

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.service.codeminions.channel.client import CHANNEL_HEADER
from tests.codemie.service.codeminions.channel.fake_host import FakeHost

pytestmark = pytest.mark.asyncio

TOKEN = "t" * 32
SID = "session-1"


def _hello_body(session_id: str = SID) -> dict:
    return {
        "contract": contract_module.current(),
        "session_id": session_id,
        "token": TOKEN,
        "after_seq": 0,
        "lease_epoch": 1,
    }


async def _hello(host: FakeHost, session_id: str = SID) -> int:
    status, _ = await host.handle("hello", {CHANNEL_HEADER: TOKEN}, _hello_body(session_id), None)
    return status


class Sender:
    def __init__(self, host: FakeHost) -> None:
        self.host, self.n = host, 0

    async def send(self, kind: str, payload: dict) -> int:
        self.n += 1
        body = {
            "message_id": f"m-{self.n}",
            "kind": kind,
            "payload": payload,
            "stream": self.host.stream,
            "lease_epoch": 1,
        }
        status, _ = await self.host.handle("messages", {CHANNEL_HEADER: TOKEN}, body, None)
        return status


def _refusals(host: FakeHost) -> list[dict]:
    return [e["payload"] for e in host.events if e["kind"] == "message.refused"]


@pytest.fixture
def host() -> FakeHost:
    h = FakeHost(session_id=None, fence_on_checkpoint=False)
    h.claim(TOKEN)
    return h


@pytest.fixture
def sender(host: FakeHost) -> Sender:
    return Sender(host)


async def test_first_hello_binds_the_session_and_a_foreign_id_is_401(host):
    assert await _hello(host, "session-1") == 200
    assert host.session_id == "session-1"
    assert await _hello(host, "session-1") == 200
    assert await _hello(host, "session-2") == 401


async def test_second_session_start_is_refused_already_started(host, sender):
    await _hello(host)
    assert await sender.send("session.start", {"egress": {}}) == 202
    assert await sender.send("session.start", {"egress": {}}) == 202
    refusals = _refusals(host)
    assert [r["error"]["code"] for r in refusals] == ["already_started"]
    assert refusals[0]["message_id"] == "m-2"
    assert refusals[0]["error"]["retryable"] is False


async def test_messages_before_start_are_not_refused(host, sender):
    await _hello(host)
    assert await sender.send("session.message", {"content": [{"type": "text", "text": "hi"}], "options": {}}) == 202
    assert _refusals(host) == []


async def test_after_stop_everything_but_the_probe_is_refused(host, sender):
    await _hello(host)
    await sender.send("session.start", {"egress": {}})
    await sender.send("session.stop", {})
    await sender.send("session.message", {"content": [{"type": "text", "text": "late"}], "options": {}})
    await sender.send("session.start", {"egress": {}})
    await sender.send("sandbox.probe.run", {"probe_id": "p"})
    refused = [r["message_id"] for r in _refusals(host)]
    assert refused == ["m-3", "m-4"]
    assert {r["error"]["code"] for r in _refusals(host)} == {"session.unavailable"}


async def test_a_lower_lease_epoch_than_accepted_is_stale_and_changes_nothing(host, sender):
    body = {**_hello_body(), "lease_epoch": 5}
    assert (await host.handle("hello", {CHANNEL_HEADER: TOKEN}, body, None))[0] == 200
    assert await sender.send("session.stop", {}) == 409  # lease_epoch 1 < 5
    assert host.received == [] and host.lease_epoch == 5
