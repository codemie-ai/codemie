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


async def test_a_bare_interrupt_ends_the_running_turn_cancelled_and_keeps_the_agent_session(host, sender):
    await _hello(host)
    await sender.send("session.start", {"egress": {}})
    host.turn_active = True
    assert await sender.send("session.interrupt", {}) == 202
    ends = [e["payload"] for e in host.events if e["kind"] == "agent.turn_end"]
    assert ends == [{"stopReason": "cancelled"}]
    assert host.turn_active is False
    assert host.phase == "setup_done"  # the agent session lives on: no stop
    assert _refusals(host) == []


async def test_an_interrupt_of_an_idle_host_ends_no_turn(host, sender):
    await _hello(host)
    await sender.send("session.start", {"egress": {}})
    assert await sender.send("session.interrupt", {}) == 202
    assert [e for e in host.events if e["kind"] == "agent.turn_end"] == []


def _kinds(host: FakeHost) -> list[str]:
    return [e["kind"] for e in host.events]


async def test_a_session_agent_with_no_scripted_start_does_nothing(host, sender):
    await _hello(host)
    assert await sender.send("session.agent", {"content": [], "options": {}}) == 202
    assert host.events == []


async def test_a_scripted_failed_start_emits_the_failure_sequence_and_a_retry_starts_again(host, sender):
    await _hello(host)
    host.script_agent_start("failed", "ready")
    await sender.send("session.agent", {})
    assert _kinds(host) == ["agent.start", "session.phase", "agent.turn_end"]
    assert host.events[0]["payload"]["state"] == "failed" and host.events[0]["payload"]["mode"] == "new"
    assert host.events[2]["payload"] == {"stopReason": "error", "input_message_id": "m-1"}

    await sender.send("session.agent", {})
    assert host.events[-1]["payload"]["state"] == "ready" and host.events[-1]["payload"]["mode"] == "new"


async def test_a_failed_start_that_recorded_the_agent_session_refuses_the_retry_until_a_reset(host, sender):
    await _hello(host)
    host.script_agent_start("failed_recorded", "ready")
    await sender.send("session.agent", {})
    await sender.send("session.agent", {})
    assert [r["error"]["code"] for r in _refusals(host)] == ["already_started"]

    await sender.send("session.reset", {})
    await sender.send("session.agent", {})
    assert host.events[-1]["payload"]["state"] == "ready" and host.events[-1]["payload"]["mode"] == "new"


async def test_a_reset_during_an_outstanding_snapshot_is_refused_busy_with_cause_snapshot_until_it_finishes(
    host, sender
):
    await _hello(host)
    host.agent_recorded, host.snapshot_outstanding = True, True
    await sender.send("session.reset", {})
    [refusal] = _refusals(host)
    assert refusal["error"] == {
        "code": "busy",
        "message": "a workspace snapshot is outstanding",
        "retryable": True,
        "cause": "snapshot",
    }
    assert host.agent_recorded is True  # the refused reset changed nothing

    host.finish_snapshot()
    assert _kinds(host)[-1] == "workspace.snapshot" and host.snapshot_outstanding is False
    await sender.send("session.reset", {})
    assert host.agent_recorded is False and len(_refusals(host)) == 1
