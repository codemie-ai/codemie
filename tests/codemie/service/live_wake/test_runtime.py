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

"""Start and stop of the process's feed wake: the installed hub, the optional listener and the shutdown event."""

from __future__ import annotations

import asyncio

import pytest

from codemie.service.live_wake import hub as live_hub, runtime

pytestmark = pytest.mark.asyncio


class _FakeListener:
    made: list = []

    def __init__(self, hub, **kwargs) -> None:
        self.hub = hub
        self.kwargs = kwargs
        self.calls: list[str] = []
        self.down = 12.5
        self.connected = False
        _FakeListener.made.append(self)

    async def start(self) -> None:
        self.calls.append("start")

    async def stop(self) -> None:
        self.calls.append("stop")

    def down_since(self) -> float | None:
        return self.down

    def ever_connected(self) -> bool:
        return self.connected


@pytest.fixture
def fake_listener(monkeypatch):
    _FakeListener.made = []
    monkeypatch.setattr(runtime, "WakeListener", _FakeListener)
    return _FakeListener


async def test_start_without_listen_installs_the_hub_only(fake_listener):
    hub = await runtime.start(listen=False)
    try:
        assert live_hub.current() is hub
        assert live_hub._loop is asyncio.get_running_loop()
        assert fake_listener.made == []
    finally:
        await runtime.stop()
    assert live_hub.current() is None


async def test_start_with_listen_starts_a_listener_and_stop_ends_it(fake_listener):
    hub = await runtime.start(listen=True)
    listener = fake_listener.made[0]
    assert listener.hub is hub
    assert listener.calls == ["start"]

    await runtime.stop()
    await runtime.stop()  # idempotent

    assert listener.calls == ["start", "stop"]
    assert live_hub.current() is None


async def test_start_twice_keeps_one_hub(fake_listener):
    first = await runtime.start(listen=False)
    try:
        assert await runtime.start(listen=False) is first
    finally:
        await runtime.stop()


async def test_stop_ends_waiting_polls(fake_listener):
    hub = await runtime.start(listen=False)
    armed = hub.arm("conversation:c-1")
    waiting = asyncio.create_task(hub.wait(armed, 5, runtime.shutdown()))
    await asyncio.sleep(0)

    await runtime.stop()

    await asyncio.wait_for(waiting, 1)
    assert runtime.shutdown().is_set()


async def test_down_since_is_none_without_a_listener(fake_listener):
    assert runtime.down_since() is None
    await runtime.start(listen=False)
    try:
        assert runtime.down_since() is None
    finally:
        await runtime.stop()


async def test_down_since_reports_the_listener(fake_listener):
    await runtime.start(listen=True)
    try:
        listener = fake_listener.made[0]
        assert runtime.down_since() == 12.5
        listener.down = None
        assert runtime.down_since() is None
    finally:
        await runtime.stop()
    assert runtime.down_since() is None


async def test_reconnect_callbacks_reach_the_listener_and_can_be_removed(fake_listener):
    async def sweep() -> None:
        return None

    runtime.on_reconnect(sweep)
    try:
        await runtime.start(listen=True)
        callbacks = fake_listener.made[0].kwargs["on_reconnect"]
        assert sweep in callbacks
        runtime.off_reconnect(sweep)
        assert sweep not in callbacks
        runtime.off_reconnect(sweep)  # removing twice is a no-op
    finally:
        runtime.off_reconnect(sweep)
        await runtime.stop()


async def test_down_callbacks_reach_the_listener_and_can_be_removed(fake_listener):
    async def abort_turns() -> None:
        return None

    runtime.on_down(abort_turns)
    runtime.on_down(abort_turns)  # registering twice is a no-op
    try:
        await runtime.start(listen=True)
        callbacks = fake_listener.made[0].kwargs["on_down"]
        assert callbacks.count(abort_turns) == 1
        runtime.off_down(abort_turns)
        assert abort_turns not in callbacks
        runtime.off_down(abort_turns)  # removing twice is a no-op
    finally:
        runtime.off_down(abort_turns)
        await runtime.stop()


async def test_ever_connected_is_false_without_a_listener(fake_listener):
    assert runtime.ever_connected() is False
    await runtime.start(listen=False)
    try:
        assert runtime.ever_connected() is False
    finally:
        await runtime.stop()


async def test_ever_connected_reports_the_listener(fake_listener):
    await runtime.start(listen=True)
    try:
        listener = fake_listener.made[0]
        assert runtime.ever_connected() is False
        listener.connected = True
        assert runtime.ever_connected() is True
    finally:
        await runtime.stop()
    assert runtime.ever_connected() is False
