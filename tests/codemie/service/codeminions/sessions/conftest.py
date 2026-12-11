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

import itertools
from collections import defaultdict, deque
from dataclasses import replace
from uuid import UUID

import pytest
from sqlmodel import Session, select

from codemie.rest_api.models.codeminions import CodeMinionsOutboxMessage, utcnow
from codemie.service.codeminions.runtime import Availability
from codemie.service.codeminions.sandbox.capabilities import Capabilities
from codemie.service.codeminions.sessions.egress import EgressPolicy
from codemie.service.codeminions.sessions.snapshots import SnapshotEngine
from codemie.service.codeminions.sandbox.errors import AlreadyExists, NotFound
from codemie.service.codeminions.sandbox.values import (
    Actor,
    ChannelAddress,
    Diff,
    Readiness,
    SandboxState,
    Snapshot,
)

RUNNING = SandboxState.RUNNING
SUSPENDED = SandboxState.SUSPENDED
CRASHED = SandboxState.CRASHED
DEFAULT_TEMPLATE = "fake-template"


class FakeHostChannel:
    """Records every call in order: ``("send", session_id, kind, payload)``, ``("hello", session_id)``,
    ``("deliver", session_id)``, ``("send_unrecorded", session_id, kind, payload)`` and
    ``("enqueue", session_id, kind, payload)``.

    It writes no outbox row: rows the guarded updates write are read from the table (``outbox_rows``).
    """

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.raise_on: Exception | None = None  # raised by every call (after recording) while set
        self.deliver_raises: Exception | None = None  # raised by ``deliver`` only (after recording) while set

    def check(self, kind: str, payload: dict) -> None:
        """The pre-write checks; records nothing and passes (the real checks are tested on ``OutboxHostChannel``)."""

    async def send(self, session_id: UUID, kind: str, payload: dict) -> None:
        self._record("send", session_id, kind, payload)

    def enqueue_in(self, db, session_id, kind: str, payload: dict) -> str:
        """Records ``("enqueue", session_id, kind, payload)``; writes no row (the real write is ``OutboxHostChannel``)."""
        self._record("enqueue", session_id, kind, payload)
        return f"fake-{len(self.calls)}"

    async def hello(self, session_id: UUID) -> None:
        self._record("hello", session_id)

    async def deliver(self, session_id: UUID) -> None:
        self.calls.append(("deliver", session_id))
        if self.deliver_raises is not None:
            raise self.deliver_raises
        if self.raise_on is not None:
            raise self.raise_on

    async def send_unrecorded(self, session_id: UUID, kind: str, payload: dict) -> None:
        self._record("send_unrecorded", session_id, kind, payload)

    def _record(self, *call) -> None:
        self.calls.append(call)
        if self.raise_on is not None:
            raise self.raise_on

    def kinds(self) -> list[str]:
        return [c[2] for c in self.calls if c[0] == "send"]

    def sent(self, kind: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == "send" and c[2] == kind]

    def without_deliver(self) -> list[tuple]:
        """The calls other than ``deliver`` (a best-effort nudge after a guarded write)."""
        return [c for c in self.calls if c[0] != "deliver"]


def watch_policy(fake_port, fake_host) -> list[tuple[str, list[tuple]]]:
    """Wrap ``fake_port.ensure_egress_policy``: each call appends ``(actor_name, host calls so far)``, so a test can
    assert the policy step ran before any ``hello`` or ``send`` of the binding (AC7)."""
    seen: list[tuple[str, list[tuple]]] = []
    original = fake_port.ensure_egress_policy

    async def ensure(actor_name, policy):
        seen.append((actor_name, list(fake_host.calls)))
        return await original(actor_name, policy)

    fake_port.ensure_egress_policy = ensure
    return seen


def outbox_rows(engine, session_id: str, kind: str | None = None) -> list[CodeMinionsOutboxMessage]:
    """The session's outbox rows in insertion order (optionally of one kind)."""
    statement = (
        select(CodeMinionsOutboxMessage)
        .where(CodeMinionsOutboxMessage.session_id == session_id)
        .order_by(CodeMinionsOutboxMessage.ordinal)
    )
    if kind is not None:
        statement = statement.where(CodeMinionsOutboxMessage.kind == kind)
    with Session(engine) as db:
        return list(db.exec(statement).all())


class DrainingSnapshotEngine(SnapshotEngine):
    """A hook returns once its step is recorded; this one also awaits the hook's background step, so a test can
    assert on its outcome. Tests of the return-early contract itself use a plain ``SnapshotEngine``."""

    async def setup_done(self, actor_name: str, ok: bool = True, result: str | None = None) -> None:
        await super().setup_done(actor_name, ok, result)
        await self.drain()

    async def checkpoint_done(self, actor_name: str, position: tuple[int, int] | None = None) -> None:
        await super().checkpoint_done(actor_name, position)
        await self.drain()

    async def session_stopped(self, actor_name: str, position: tuple[int, int] | None = None) -> None:
        await super().session_stopped(actor_name, position)
        await self.drain()


class FakePort:
    """In-memory scripted ``SandboxPort``. ``calls`` logs ``(method, *args)`` in order, even for failing calls.

    Script with ``fail(method, exc, always=False)``, ``set_actor_status`` and ``set_snapshot_readiness``.
    A created snapshot starts PENDING; flip it with ``set_snapshot_readiness``. An actor created from a tag starts
    SUSPENDED, as on Substrate v1.0.0; ``resume`` runs it. One created without a tag starts RUNNING.
    """

    def __init__(self) -> None:
        self.actors: dict[str, Actor] = {}
        self.snapshots: dict[str, Snapshot] = {}
        self.egress_policies: dict[str, EgressPolicy] = {}
        self.calls: list[tuple[str, ...]] = []
        self._failures: dict[str, deque[Exception]] = defaultdict(deque)
        self._always: dict[str, Exception] = {}
        self._uids = itertools.count(1)

    # --- scripting ------------------------------------------------------------------------------------------------

    def fail(self, method: str, exc: Exception, *, always: bool = False) -> None:
        if always:
            self._always[method] = exc
        else:
            self._failures[method].append(exc)

    def clear_failures(self, method: str | None = None) -> None:
        for table in (self._failures, self._always):
            if method is None:
                table.clear()
            else:
                table.pop(method, None)

    def count(self, method: str) -> int:
        return sum(1 for c in self.calls if c[0] == method)

    def set_actor_status(self, name: str, state: SandboxState, provider_state: str = "") -> None:
        self.actors[name] = replace(self.actors[name], state=state, provider_state=provider_state)

    def set_snapshot_readiness(self, name: str, readiness: Readiness) -> None:
        self.snapshots[name] = replace(self.snapshots[name], readiness=readiness)

    def _enter(self, method: str, *args: str) -> None:
        self.calls.append((method, *args))
        if self._failures[method]:
            raise self._failures[method].popleft()
        if method in self._always:
            raise self._always[method]

    # --- SandboxPort ----------------------------------------------------------------------------------------------

    async def create(self, name: str, template: str | None = None, snapshot: str | None = None) -> Actor:
        self._enter("create", name)
        if name in self.actors:
            raise AlreadyExists(name)
        actor = Actor(
            name=name,
            uid=f"actor-uid-{next(self._uids)}",
            state=SUSPENDED if snapshot is not None else RUNNING,  # create-from-tag starts suspended (v1.0.0)
            create_time=utcnow(),
            template=template or DEFAULT_TEMPLATE,
            source_snapshot=snapshot,
        )
        self.actors[name] = actor
        return actor

    async def get(self, name: str) -> Actor:
        self._enter("get", name)
        return self._actor(name)

    async def list(self) -> list[Actor]:
        self._enter("list")
        return list(self.actors.values())

    async def suspend(self, name: str, durable: bool = False) -> Actor:
        self._enter("suspend", name)
        self._actor(name)
        self.set_actor_status(name, SUSPENDED)
        return self.actors[name]

    async def resume(self, name: str) -> Actor:
        self._enter("resume", name)
        self._actor(name)
        self.set_actor_status(name, RUNNING)
        return self.actors[name]

    async def snapshot(self, name: str, actor: Actor) -> Snapshot:
        self._enter("snapshot", name)
        self._actor(actor.name)
        if name in self.snapshots:
            raise AlreadyExists(name)
        snap = Snapshot(
            name=name,
            uid=f"snap-uid-{next(self._uids)}",
            readiness=Readiness.PENDING,
            template_name=actor.template,
            template_uid=f"tpl-uid-{actor.template}",
            create_time=utcnow(),
        )
        self.snapshots[name] = snap
        return snap

    async def delete(self, name: str, uid: str | None = None) -> None:
        self._enter("delete", name)
        actor = self._actor(name)
        if uid is not None and actor.uid != uid:
            raise NotFound(name)
        del self.actors[name]

    async def ensure_egress_policy(self, actor_name: str, policy: EgressPolicy) -> None:
        self._enter("ensure_egress_policy", actor_name)
        self._actor(actor_name)
        self.egress_policies[actor_name] = policy

    async def get_snapshot(self, name: str) -> Snapshot:
        self._enter("get_snapshot", name)
        return self._snapshot(name)

    async def list_snapshots(self) -> list[Snapshot]:
        self._enter("list_snapshots")
        return list(self.snapshots.values())

    async def delete_snapshot(self, name: str, uid: str | None = None) -> None:
        self._enter("delete_snapshot", name)
        snap = self._snapshot(name)
        if uid is not None and snap.uid != uid:
            raise NotFound(name)
        del self.snapshots[name]

    async def diff(self, known_actors: set[str], known_snapshots: set[str]) -> Diff:
        self._enter("diff")
        return Diff(
            orphan_actors=tuple(a for n, a in self.actors.items() if n not in known_actors),
            orphan_snapshots=tuple(s for n, s in self.snapshots.items() if n not in known_snapshots),
            missing_actors=frozenset(set(known_actors) - set(self.actors)),
            missing_snapshots=frozenset(set(known_snapshots) - set(self.snapshots)),
            crashed_actors=frozenset(
                n for n in set(known_actors) & set(self.actors) if self.actors[n].state is SandboxState.CRASHED
            ),
        )

    def channel_address(self, name: str, uid: str | None = None) -> ChannelAddress:
        return ChannelAddress(base_url=f"http://fake/{name}", authority=name)

    def _actor(self, name: str) -> Actor:
        if name not in self.actors:
            raise NotFound(name)
        return self.actors[name]

    def _snapshot(self, name: str) -> Snapshot:
        if name not in self.snapshots:
            raise NotFound(name)
        return self.snapshots[name]


class FakeRuntime:
    """Stands in for ``CodeMinionsRuntime``: ``.port``, ``capabilities`` and ``availability()``; flip ``available`` to
    toggle. ``capabilities`` is None (unknown) unless a test sets it."""

    def __init__(self, port: FakePort) -> None:
        self.port = port
        self.capabilities: Capabilities | None = None
        self.available = True
        self.reason = "fake runtime unavailable"
        self.scope: str | None = None
        self.configured = True

    def transport(self) -> None:
        """No provider transport: the wiring falls back to ``UnavailableTransport``."""
        return None

    async def availability(self) -> Availability:
        return self.availability_nowait()

    def availability_nowait(self) -> Availability:
        return Availability(True) if self.available else Availability(False, self.reason)


@pytest.fixture
def fake_port() -> FakePort:
    return FakePort()


@pytest.fixture
def fake_host() -> FakeHostChannel:
    return FakeHostChannel()


@pytest.fixture
def fake_runtime(fake_port: FakePort) -> FakeRuntime:
    return FakeRuntime(fake_port)
