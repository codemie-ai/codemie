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

from __future__ import annotations

import pytest

from codemie.service.codeminions.sandbox.errors import NotFound
from codemie.service.codeminions.sandbox.values import Readiness, SandboxState
from tests.codemie.service.codeminions.sessions.conftest import FakeHostChannel, FakePort

pytestmark = pytest.mark.asyncio


async def test_fake_port_actor_lifecycle_and_log():
    port = FakePort()
    actor = await port.create("a1", template="tpl")
    assert actor.uid and actor.template == "tpl" and actor.state == SandboxState.RUNNING
    assert (await port.suspend("a1", durable=True)).state == SandboxState.SUSPENDED
    snap = await port.snapshot("s1", await port.get("a1"))
    assert snap.template_name == "tpl" and snap.readiness is Readiness.PENDING
    port.set_snapshot_readiness("s1", Readiness.READY)
    assert (await port.get_snapshot("s1")).readiness is Readiness.READY
    assert (await port.resume("a1")).state == SandboxState.RUNNING
    await port.delete("a1", uid=actor.uid)
    with pytest.raises(NotFound):
        await port.get("a1")
    assert port.count("create") == 1 and port.count("delete") == 1
    assert [c[0] for c in port.calls][:3] == ["create", "suspend", "get"]


async def test_fake_port_create_from_tag_starts_suspended_until_resumed():
    """Substrate v1.0.0 (requirement 15): an actor created from a tag starts suspended; resume runs it."""
    port = FakePort()
    actor = await port.create("a1", template="tpl", snapshot="tag-1")
    assert actor.state == SandboxState.SUSPENDED and actor.source_snapshot == "tag-1"
    assert (await port.resume("a1")).state == SandboxState.RUNNING
    assert (await port.create("a2", template="tpl")).state == SandboxState.RUNNING


async def test_fake_port_scripted_failures_once_and_always():
    port = FakePort()
    port.fail("create", RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        await port.create("a1")
    await port.create("a1")
    port.fail("get", RuntimeError("always"), always=True)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await port.get("a1")
    assert port.count("get") == 2


async def test_fake_port_unknown_names_raise_not_found():
    port = FakePort()
    for call in (port.get("x"), port.suspend("x"), port.resume("x"), port.delete("x"), port.get_snapshot("x")):
        with pytest.raises(NotFound):
            await call


async def test_fake_host_records_calls_in_order():
    host = FakeHostChannel()
    sid = object()
    await host.hello(sid)
    await host.send(sid, "session.start", {"a": 1})
    assert host.calls == [("hello", sid), ("send", sid, "session.start", {"a": 1})]
    assert host.kinds() == ["session.start"]
    await host.deliver(sid)
    await host.send_unrecorded(sid, "session.stop", {})
    assert host.calls[2:] == [("deliver", sid), ("send_unrecorded", sid, "session.stop", {})]
    assert host.kinds() == ["session.start"]
    host.deliver_raises = RuntimeError("killed")
    with pytest.raises(RuntimeError):
        await host.deliver(sid)
    host.raise_on = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await host.send(sid, "session.stop", {})


async def test_fake_runtime_availability_toggle(fake_runtime):
    assert (await fake_runtime.availability()).available
    fake_runtime.available = False
    verdict = await fake_runtime.availability()
    assert not verdict.available and verdict.reason
    assert fake_runtime.port is not None
