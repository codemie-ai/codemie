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

"""End-to-end scenarios through the production wiring against the fake host (spec AC1, AC2, AC6, AC7, AC9, AC12).

Each pod is one ``CodeMinionsWiring`` (its own channel client, outbox channel, snapshot engine and services) over a
shared file sqlite and one ``FakeRouter``, driven by its own ``OwnerSupervisor``. The sandbox port is ``FakePort``
wired to the router: creating an actor starts a ``FakeHost`` for it, tagging an actor keeps an image of its host
(claimed token, stream, events), and creating from a tag starts a fenced copy of that image, as a restored sandbox
holds the snapshot's claim.

A pod is killed by stopping its owner with lease release disabled (``Leases.crashed``), so the next owner takes over
only once the lease expires. Lease timing is tight (TTL 1 s) and sleeps are real but short.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
from dataclasses import replace
from types import SimpleNamespace
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, event
from sqlmodel import Session, SQLModel, select

import tests.codemie.sqlite_harness  # noqa: F401  # registers the JSONB/ARRAY sqlite compilation
from codemie.service.codeminions.channel.content import MessageContent
from codemie.repository.codeminions_lease_repository import CodeMinionsLeaseRepository
from codemie.rest_api.models.codeminions_quota import CodeMinionsPendingAnswer
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsOutboxMessage,
    CodeMinionsOwnerLease,
    CodeMinionsSession,
    CodeMinionsEventCounter,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    OutboxState,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.channel import tokens
from codemie.service.codeminions.channel.client import ChannelClient
from codemie.service.codeminions.channel.errors import HostUnavailable
from codemie.service.codeminions.channel.host_channel import port_address
from codemie.service.codeminions.channel.outbox import (
    agent_message_id,
    control_message_id,
    interrupt_message_id,
    stop_step_message_id,
)
from codemie.service.codeminions.channel.owner import OwnerParams, OwnerSupervisor
from codemie.service.codeminions_chat.clear_participant import CodeMinionClear
from codemie.service.codeminions.sessions.reconcile_channel import ChannelSteps
from codemie.service.codeminions.sessions.service import StartRequest
from codemie.service.codeminions.sandbox.capabilities import Capabilities
from codemie.service.codeminions.sandbox.values import Readiness, SandboxState
from codemie.service.codeminions.wiring import CodeMinionsWiring
from codemie.service.encryption.encryption_factory import EncryptionFactory
from tests.codemie.service.codeminions.channel.fake_host import FakeRouter, HostCall
from tests.codemie.service.codeminions.conftest import GATEWAY_BASE
from tests.codemie.service.codeminions.sessions.conftest import FakePort, FakeRuntime
from tests.codemie.codeminions_approval_rows import DECISION_TABLES

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    *DECISION_TABLES,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsOwnerLease.__table__,
    CodeMinionsPendingAnswer.__table__,
]
PARAMS = OwnerParams(ttl_s=1.0, renew_s=0.2, period_s=0.05, max_sessions=40, router_pool_size=200)
POLLER = {"wait_s": 1, "idle_s": 0.01, "backoff_s": 0.01, "backoff_max_s": 0.05}
USER = User(id="admin-1", username="admin")
DEADLINE_S = 8.0
AGENT = "session.agent"
START = "session.start"
RESUME = "session.resume"


class FakeKms:
    def encrypt(self, data):
        return "kms:" + base64.b64encode(data[::-1].encode()).decode()

    def decrypt(self, data):
        return base64.b64decode(data.removeprefix("kms:").encode()).decode()[::-1]


@pytest.fixture(autouse=True)
def kms(monkeypatch):
    service = FakeKms()
    monkeypatch.setattr(EncryptionFactory, "get_current_encryption_service", classmethod(lambda cls: service))
    tokens.clear_cache()
    yield service
    tokens.clear_cache()


def _sqlite_datetime(value: str, *modifiers: str) -> str:
    """``datetime('now', '+N seconds')`` with microseconds, in the form SQLAlchemy stores datetimes in."""
    moment = datetime.now(UTC).replace(tzinfo=None) if value == "now" else datetime.fromisoformat(value)
    for modifier in modifiers:
        amount, unit = modifier.split()
        assert unit.startswith("second"), modifier
        moment += timedelta(seconds=float(amount))
    return moment.strftime("%Y-%m-%d %H:%M:%S.%f")


@pytest.fixture
def engine(tmp_path):
    """A file sqlite shared by the pods' worker threads; every transaction ``BEGIN IMMEDIATE``."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'scenarios.db'}", connect_args={"check_same_thread": False, "timeout": 10}
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _connection_record):
        dbapi_connection.isolation_level = None
        dbapi_connection.create_function("datetime", -1, _sqlite_datetime)
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    @event.listens_for(engine, "begin")
    def _on_begin(connection):
        connection.exec_driver_sql("BEGIN IMMEDIATE")

    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


class Leases(CodeMinionsLeaseRepository):
    """The lease repository with a crash switch: a killed pod releases nothing."""

    def __init__(self, engine) -> None:
        super().__init__(engine=engine)
        self.crashed = False

    def release(self, owner, session_id):
        if not self.crashed:
            super().release(owner, session_id)


class SandboxPort(FakePort):
    """``FakePort`` whose actors run a ``FakeHost`` on the router; a tag keeps an image of the actor's host.

    An actor created from a tag starts suspended (Substrate v1.0.0) and serves no host until its first ``resume``;
    ``resumed`` records, per such actor, its binding's uid at that resume (None: not bound yet).

    ``memory`` False models a provider without memory suspend: resuming a suspended actor restarts its host (Host
    moved: a new stream, an empty event log, no fence; the claim kept on disk); ``restarts`` records, per actor,
    ``(old stream, host calls so far)`` at each restart. ``tag_readiness`` is the readiness a new tag reads."""

    def __init__(self, router: FakeRouter, engine) -> None:
        super().__init__()
        self.router = router
        self._engine = engine
        self.images: dict[str, dict] = {}
        self._restored: dict[str, dict] = {}
        self.resumed: dict[str, str | None] = {}
        self.memory = True
        self.tag_readiness = Readiness.READY
        self.restarts: dict[str, list[tuple[str, int]]] = {}

    async def create(self, name, template=None, snapshot=None):
        actor = await super().create(name, template=template, snapshot=snapshot)
        if snapshot is None:
            self.router.add(name, self._bound_id(name))
        else:
            self._restored[name] = self.images[snapshot]
        return actor

    async def resume(self, name):
        was_suspended = name in self.actors and self.actors[name].state == SandboxState.SUSPENDED
        actor = await super().resume(name)
        host = self.router.hosts.get(name)
        if not self.memory and was_suspended and host is not None:
            self.restarts.setdefault(name, []).append((host.stream, len(host.calls)))
            host.restart()
        image = self._restored.pop(name, None)
        if image is not None:  # a fresh host on the new actor (D4): new stream, empty log, seq and epoch 0; the claim
            # and fence kept
            self.resumed[name] = self._binding(name).actor_uid
            self.router.add(name, image["session_id"], token=image["token"], fenced=image["fenced"])
        return actor

    async def snapshot(self, name, actor):
        taken = await super().snapshot(name, actor)
        host = self.router.hosts[actor.name]
        self.images[name] = {
            "session_id": host.session_id,
            "stream": host.stream,
            "token": host.token,
            "epoch": host.epoch,
            "fenced": True,  # a restored host holds the fence of the checkpoint it was taken at
            "events": [dict(e) for e in host.events],
        }
        ready = replace(taken, readiness=self.tag_readiness)
        self.snapshots[name] = ready
        return ready

    async def delete(self, name, uid=None):
        await super().delete(name, uid=uid)
        self.router.hosts.pop(name, None)
        self._restored.pop(name, None)

    def lose(self, name: str) -> None:
        """The actor disappears (``NotFound`` on the next read) with its host."""
        self.actors.pop(name, None)
        self.router.hosts.pop(name, None)

    def _bound_id(self, name: str) -> str:
        binding = self._binding(name)
        return binding.bound_session_id or binding.session_id

    def _binding(self, name: str) -> CodeMinionsBinding:
        with Session(self._engine) as db:
            return db.exec(select(CodeMinionsBinding).where(CodeMinionsBinding.actor_name == name)).one()


class Gate:
    """The pod's transport in front of the router: holds forever every message of a kind in ``held`` (the pod dies
    before the host gets it) and fails every message of a kind in ``unreachable`` as a host that did not answer (the
    row stays ``pending`` for another sender)."""

    def __init__(self, router: FakeRouter) -> None:
        self.router = router
        self.timing = router.timing
        self.held: set[str] = set()
        self.unreachable: set[str] = set()
        self.holding = False

    async def request(self, address, method, path, **kwargs):
        body = kwargs.get("json") or {}
        if path == "/v1/messages" and body.get("kind") in self.unreachable:
            raise HostUnavailable("unreachable from this pod")
        if path == "/v1/messages" and body.get("kind") in self.held:
            self.holding = True
            await asyncio.Event().wait()
        return await self.router.request(address, method, path, **kwargs)


class StallingRouter:
    """The pod's event router; once ``stalled``, routing a window that holds stored rows never returns (the pod dies
    between ingest and routing)."""

    def __init__(self, inner, events) -> None:
        self.inner = inner
        self.events = events
        self.stalled = False
        self.stalling = False

    async def route_window(self, session_id: str):
        if self.stalled:
            position = await asyncio.to_thread(self.events.position, session_id)
            if position is not None and position.stored_seq > position.acked_seq:
                self.stalling = True
                await asyncio.Event().wait()
        return await self.inner.route_window(session_id)


class Pod:
    """One backend process: its own wiring over the shared database, router and sandbox port, and its owner."""

    def __init__(  # noqa: PLR0913  # the stand's shared world
        self, engine, router: FakeRouter, port: SandboxPort, name: str, capabilities: Capabilities | None = None
    ) -> None:
        self.name = name
        self.leases = Leases(engine)
        self.gate = Gate(router)
        client = ChannelClient(self.gate)
        runtime = FakeRuntime(port)
        runtime.capabilities = capabilities
        self.wiring = CodeMinionsWiring(runtime, client, port_address(port), engine=engine)
        deps = self.wiring.poller_deps()
        self.routing = StallingRouter(deps.router, deps.events)
        self.owner = OwnerSupervisor(
            replace(deps, router=self.routing),
            lease_repo=self.leases,
            renew_lease_repo=self.leases,
            params=PARAMS,
            poller_options=POLLER,
            host_name=name,
        )

    async def start(self) -> Pod:
        await self.owner.start()
        return self

    async def kill(self) -> None:
        """Stop the pod the way a crash does: no lease is released."""
        self.leases.crashed = True
        await self.owner.stop()

    async def shutdown(self) -> None:
        await self.owner.stop()
        await self.wiring.snapshots.drain()


class Stand:
    """The shared world of a scenario: database, router, sandbox port and the pods started on it."""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.router = FakeRouter()
        self.port = SandboxPort(self.router, engine)
        self.pods: list[Pod] = []
        self.capabilities: Capabilities | None = None

    def without_memory_suspend(self) -> None:
        """A provider without memory suspend, for the pods started after this: a resume restarts the host."""
        self.capabilities = Capabilities(suspend_with_memory=False, snapshot_kind="tag")
        self.port.memory = False

    def pod(self, name: str = "pod-a") -> Pod:
        pod = Pod(self.engine, self.router, self.port, name, self.capabilities)
        self.pods.append(pod)
        return pod

    async def close(self) -> None:
        for pod in self.pods:
            await pod.shutdown()

    def session(self, sid: str) -> CodeMinionsSession:
        with Session(self.engine) as db:
            return db.get(CodeMinionsSession, sid)

    def bindings(self, sid: str) -> list[CodeMinionsBinding]:
        with Session(self.engine) as db:
            statement = select(CodeMinionsBinding).where(CodeMinionsBinding.session_id == sid)
            return list(db.exec(statement.order_by(CodeMinionsBinding.created_at)).all())

    def actor(self, sid: str) -> str:
        return self.bindings(sid)[-1].actor_name

    def host(self, sid: str):
        return self.router.hosts[self.actor(sid)]

    def rows(self, sid: str, kind: str | None = None) -> list[CodeMinionsOutboxMessage]:
        statement = select(CodeMinionsOutboxMessage).where(CodeMinionsOutboxMessage.session_id == sid)
        if kind is not None:
            statement = statement.where(CodeMinionsOutboxMessage.kind == kind)
        with Session(self.engine) as db:
            return list(db.exec(statement.order_by(CodeMinionsOutboxMessage.ordinal)).all())

    def stored(self, sid: str) -> list[tuple[int, int, str]]:
        statement = select(CodeMinionsSessionEvent).where(CodeMinionsSessionEvent.session_id == sid)
        with Session(self.engine) as db:
            rows = db.exec(statement.order_by(CodeMinionsSessionEvent.generation, CodeMinionsSessionEvent.seq))
            return [(r.generation, r.seq, r.kind) for r in rows]

    def position(self, sid: str) -> CodeMinionsChannelPosition:
        with Session(self.engine) as db:
            return db.get(CodeMinionsChannelPosition, sid)

    def snapshots(self, sid: str) -> list[CodeMinionsSessionSnapshot]:
        with Session(self.engine) as db:
            statement = select(CodeMinionsSessionSnapshot).where(CodeMinionsSessionSnapshot.session_id == sid)
            return list(db.exec(statement.order_by(CodeMinionsSessionSnapshot.taken_at)).all())


@pytest_asyncio.fixture
async def stand(engine):
    world = Stand(engine)
    yield world
    await world.close()


async def until(predicate, deadline: float = DEADLINE_S) -> None:
    async with asyncio.timeout(deadline):
        while not predicate():
            await asyncio.sleep(0.01)


def received(host, kind: str) -> list[dict]:
    return [m for m in host.received if m["kind"] == kind]


def accepted(stand: Stand, sid: str, kind: str) -> bool:
    rows = stand.rows(sid, kind)
    return bool(rows) and all(r.state == OutboxState.ACCEPTED for r in rows)


async def start_session(pod: Pod) -> str:
    view = await pod.wiring.session_service().start(USER, StartRequest("fix the build", {}))
    return view.id


def in_long_poll(host) -> bool:
    return bool(host.calls) and host.calls[-1].call == "events" and host.calls[-1].status is None


def first_after(host, since: int, call: str) -> HostCall:
    return next(c for c in host.calls[since:] if c.call == call)


def stored_once(stand: Stand, sid: str) -> list[str]:
    """The kinds stored for the session, after checking each (generation, seq) is stored once and seqs run on."""
    rows = stand.stored(sid)
    assert len({(g, q) for g, q, _ in rows}) == len(rows)
    return [kind for _, _, kind in rows]


def agent_row(stand: Stand, sid: str) -> CodeMinionsOutboxMessage:
    """The open binding's one ``session.agent`` row (its message id is derived from the binding)."""
    message_id = agent_message_id(stand.bindings(sid)[-1].id)
    return next(r for r in stand.rows(sid, AGENT) if r.message_id == message_id)


QUESTION = {"question_id": "q-1", "questions": []}


async def drive_to_work(stand: Stand, sid: str) -> None:
    """From a claimed ``starting`` session: ``setup.done``, the phase switch and its one ``session.agent``."""
    await until(lambda: stand.bindings(sid)[-1].claimed_at is not None)
    stand.host(sid).emit("setup.done")
    await until(lambda: accepted(stand, sid, AGENT))
    await until(lambda: stand.session(sid).snapshot_in_progress is None)


# --- AC1: a started session reaches session.agent ---------------------------------------------------------------


async def test_started_session_reaches_session_agent(stand):
    pod = await stand.pod().start()
    sid = await start_session(pod)

    host = stand.host(sid)
    await until(lambda: stand.bindings(sid)[0].claimed_at is not None)
    assert host.token == tokens.open_token(stand.bindings(sid)[0].token_enc)  # the start claimed its token

    await until(lambda: accepted(stand, sid, START))  # written at start, delivered by the owner after its hello
    [start] = received(host, START)
    assert start["payload"]["egress"]["gateway_base"] == GATEWAY_BASE

    host.emit("setup.done")
    await until(lambda: accepted(stand, sid, AGENT))

    session = stand.session(sid)
    assert (session.state, session.phase) == (SessionState.WORK, "work")
    [phase_switch] = stand.snapshots(sid)
    assert phase_switch.reason == "phase_switch"
    assert host.received_kinds() == [START, "session.checkpoint", AGENT]
    assert len(stand.rows(sid, AGENT)) == 1
    # The gateway's own events (generation 0: the phase switch's session.status) sort before the host's.
    assert [kind for _, _, kind in stand.stored(sid)] == ["session.status", "setup.done", "checkpoint.done"]


# --- AR-1: the first agent start after a Clear fails, the next message starts it again -----------------------------


async def wait_for_failed_start(stand: Stand, sid: str) -> None:
    # Ingest stores the whole window before routing it. The reset already owes a start at that
    # point, so wait for the owner to finish handling the failure before sending the retry.
    await until(lambda: "agent.turn_end" in [kind for _, _, kind in stand.stored(sid)])
    end_seq = next(seq for _, seq, kind in stand.stored(sid) if kind == "agent.turn_end")
    await until(lambda: stand.position(sid).acked_seq >= end_seq)
    [failed] = stand.rows(sid, "session.message")
    assert failed.state == OutboxState.LOST
    assert stand.session(sid).reset_owed == "start"


async def test_a_failed_first_agent_start_after_a_clear_is_retried_by_the_next_message_without_a_second_reset(stand):
    api = stand.pod("api")
    await stand.pod("pod-a").start()
    sid = await start_session(api)
    await drive_to_work(stand, sid)
    host, messages = stand.host(sid), api.wiring.session_messages()
    host.answers_reset = True
    host.script_agent_start("failed", "ready")
    with Session(stand.engine) as db:  # the chat was cleared: the host owes its reset
        row = db.get(CodeMinionsSession, sid)
        row.reset_epoch, row.reset_owed = 1, "reset"
        db.add(row)
        db.commit()

    await messages.send_message(sid, MessageContent.of_text("first after the clear"))
    await wait_for_failed_start(stand, sid)
    assert [m["kind"] for m in host.received][-2:] == ["session.reset", "session.agent"]

    await messages.send_message(sid, MessageContent.of_text("second"))
    await until(lambda: len(received(host, "session.agent")) == 3)  # the first start, the failed one, the retry
    await until(lambda: stand.session(sid).reset_owed is None)

    first, second = received(host, "session.agent")[1:]
    assert first["message_id"] != second["message_id"]
    assert len(received(host, "session.reset")) == 1  # no second reset
    assert received(host, "session.message") == []  # nothing went as a message before the agent was ready


# --- S1 (AC3): a Clear and a send while the host runs a requested snapshot ---------------------------------------


AGENT_WORKING = {"state": "work", "turn": "idle", "open_question_ids": []}


async def clear_chat(stand: Stand, sid: str) -> None:
    """The chat's Clear, as the clear participant does it in the caller's transaction."""
    with Session(stand.engine) as db:
        row = db.get(CodeMinionsSession, sid)
        row.conversation_id = "conv-" + sid
        db.add(row)
        db.commit()
    with Session(stand.engine) as db:
        CodeMinionClear().clear_in(db, SimpleNamespace(id="conv-" + sid))
        db.commit()


async def work_host_with_agent(stand: Stand, api: Pod, sid: str):
    await drive_to_work(stand, sid)
    host = stand.host(sid)
    host.answers_reset = True
    host.agent_recorded = True  # the host holds the agent the first start made
    host.emit("agent.state", AGENT_WORKING)
    await until(lambda: "agent.state" in [k for _, _, k in stand.stored(sid)])
    return host


async def test_a_clear_then_a_send_during_a_requested_snapshot_ends_with_the_agent_started(stand):
    api = stand.pod("api")
    await stand.pod("pod-a").start()
    sid = await start_session(api)
    host = await work_host_with_agent(stand, api, sid)
    host.script_agent_start("ready")
    host.snapshot_outstanding = True  # a requested workspace snapshot is running

    await clear_chat(stand, sid)
    await api.wiring.session_messages().send_message(sid, MessageContent.of_text("first after the clear"))
    await until(
        lambda: "message.refused" in [k for _, _, k in stand.stored(sid)]
    )  # the reset was refused: busy, snapshot

    assert len(received(host, "session.agent")) == 1  # only the session's first start: nothing went after the refusal
    assert stand.session(sid).reset_owed == "reset"
    host.finish_snapshot()  # the snapshot's own events arrive: row n + 1 goes
    await until(lambda: len(received(host, "session.agent")) == 2)
    await until(lambda: stand.session(sid).reset_owed is None)

    resets = received(host, "session.reset")
    assert len(resets) == 2 and resets[0]["message_id"] != resets[1]["message_id"]  # row n + 1, not the refused id
    assert received(host, "session.message") == []
    assert [m["kind"] for m in host.received][-2:] == ["session.reset", "session.agent"]


async def test_a_clear_of_a_sleeping_chat_then_a_send_starts_the_agent(stand):
    api = stand.pod("api")
    await stand.pod("pod-a").start()
    sid = await start_session(api)
    await drive_to_work(stand, sid)
    host = stand.host(sid)
    host.answers_reset = True
    host.script_agent_start("ready")
    # the host reports no ``work`` agent (asleep or woken): the Clear writes no reset row for it
    await clear_chat(stand, sid)
    assert received(host, "session.reset") == []

    await api.wiring.session_messages().send_message(sid, MessageContent.of_text("first after the clear"))
    await until(lambda: len(received(host, "session.agent")) == 2)
    await until(lambda: stand.session(sid).reset_owed is None)

    assert len(received(host, "session.reset")) == 1
    assert [m["kind"] for m in host.received][-2:] == ["session.reset", "session.agent"]


async def test_a_failed_first_start_after_a_clear_during_a_snapshot_recovers_with_the_next_message(stand):
    api = stand.pod("api")
    await stand.pod("pod-a").start()
    sid = await start_session(api)
    host = await work_host_with_agent(stand, api, sid)
    host.script_agent_start("failed", "ready")
    host.snapshot_outstanding = True
    messages = api.wiring.session_messages()

    await clear_chat(stand, sid)
    await messages.send_message(sid, MessageContent.of_text("first after the clear"))
    await until(lambda: "message.refused" in [k for _, _, k in stand.stored(sid)])
    host.finish_snapshot()
    await wait_for_failed_start(stand, sid)

    await messages.send_message(sid, MessageContent.of_text("second"))
    await until(lambda: len(received(host, "session.agent")) == 3)  # the first start, the failed one, the retry
    await until(lambda: stand.session(sid).reset_owed is None)
    assert len({m["message_id"] for m in received(host, "session.reset")}) == 2  # the refused row and row n + 1


# --- AC2: an owner killed mid-poll or between ingest and routing (A4) -------------------------------------------


async def test_owner_killed_mid_poll_hands_over_from_stored_seq(stand):
    api, pod_a = stand.pod("api"), await stand.pod("pod-a").start()
    sid = await start_session(api)
    await drive_to_work(stand, sid)
    host, messages = stand.host(sid), api.wiring.session_messages()
    await messages.send_message(sid, MessageContent.of_text("look at the failing test"))
    host.long_poll_s = 5
    await until(lambda: in_long_poll(host))
    stored_before = stand.position(sid).stored_seq

    await pod_a.kill()
    since = len(host.calls)
    host.emit("agent.question", QUESTION)
    await stand.pod("pod-b").start()
    await until(lambda: stand.position(sid).acked_seq == host.latest_seq)
    await messages.send_answer(sid, "q-1", "yes")

    assert first_after(host, since, "hello").body["after_seq"] == stored_before
    assert first_after(host, since, "events").body["after"] == stored_before
    assert stored_once(stand, sid) == ["session.status", "setup.done", "checkpoint.done", "agent.question"]
    for kind in ("session.message", "session.answer"):
        assert len(received(host, kind)) == 1
        assert accepted(stand, sid, kind) and len(stand.rows(sid, kind)) == 1


async def test_owner_killed_between_ingest_and_routing_routes_the_stored_window_once(stand):
    api, pod_a = stand.pod("api"), await stand.pod("pod-a").start()
    sid = await start_session(api)
    await drive_to_work(stand, sid)
    host, messages = stand.host(sid), api.wiring.session_messages()
    await messages.send_message(sid, MessageContent.of_text("look at the failing test"))

    pod_a.routing.stalled = True
    host.emit("agent.question", QUESTION)
    host.emit("agent.turn_end", {})
    await until(lambda: pod_a.routing.stalling and stand.position(sid).stored_seq == host.latest_seq)
    assert stand.position(sid).acked_seq < host.latest_seq
    await pod_a.kill()

    await stand.pod("pod-b").start()
    await until(lambda: stand.position(sid).acked_seq == host.latest_seq)
    await messages.send_answer(sid, "q-1", "yes")
    await until(lambda: accepted(stand, sid, "session.answer"))

    assert [row.reason for row in stand.snapshots(sid)] == ["phase_switch"]  # agent.turn_end begins no snapshot
    assert len(received(host, "session.checkpoint")) == 1
    assert stored_once(stand, sid) == [
        "session.status",
        "setup.done",
        "checkpoint.done",
        "agent.question",
        "agent.turn_end",
    ]
    position = stand.position(sid)
    assert position.acked_seq == position.stored_seq == host.latest_seq
    assert len(received(host, "session.message")) == len(received(host, "session.answer")) == 1


# --- AC11: a session restored onto a new actor works with its fresh host (D4) -------------------------------------


async def test_restore_onto_fresh_host_loses_no_event(stand):
    api = stand.pod("api")
    await stand.pod("pod-a").start()
    sid = await start_session(api)
    await drive_to_work(stand, sid)
    old_host = stand.host(sid)
    old_host.emit("agent.message", {"text": "before"})
    await until(lambda: stand.position(sid).acked_seq == old_host.latest_seq)
    before, retired = stored_once(stand, sid), stand.position(sid).generation
    stand.port.lose(stand.actor(sid))

    await api.wiring.session_service().restore(sid)
    await until(lambda: stand.bindings(sid)[-1].claimed_at is not None)
    host = stand.host(sid)
    assert host is not old_host and host.stream != old_host.stream and host.events == []
    hello = host.calls_of("hello")[0]
    assert (hello.body.get("stream"), hello.body["after_seq"]) == (None, 0)
    position = stand.position(sid)
    assert (position.generation, position.stream) == (retired + 1, host.stream)

    host.emit("agent.message", {"text": "after"})
    await until(lambda: stand.position(sid).acked_seq == host.latest_seq == 1)
    # The restore's two status events (-> resuming, -> work) join the gateway's generation 0, ahead of host rows.
    assert stored_once(stand, sid) == ["session.status", "session.status", *before, "agent.message"]
    assert (retired + 1, 1, "agent.message") in stand.stored(sid)
    await api.wiring.session_messages().send_message(sid, MessageContent.of_text("carry on"))
    await until(lambda: accepted(stand, sid, "session.message"))
    assert len(received(host, "session.message")) == 1


# --- AC6: the setup_done -> session.agent kill window -----------------------------------------------------------


async def test_pod_killed_between_setup_done_and_the_agent_send_delivers_session_agent_once(stand):
    api, pod_a = stand.pod("api"), stand.pod("pod-a")
    pod_a.gate.held.add(AGENT)
    await pod_a.start()
    sid = await start_session(api)
    await until(lambda: stand.bindings(sid)[0].claimed_at is not None)
    host = stand.host(sid)
    host.emit("setup.done")
    await until(lambda: pod_a.gate.holding)
    assert stand.session(sid).state == SessionState.WORK
    assert received(host, AGENT) == []

    await pod_a.kill()
    await stand.pod("pod-b").start()
    await until(lambda: accepted(stand, sid, AGENT))

    assert len(received(host, AGENT)) == 1
    assert len(stand.rows(sid, AGENT)) == 1


def _transcript_parts(parts: int) -> list[str]:
    """The base64 of a gzip transcript, cut into ``parts`` chunks (what a host sends as ``session.transcript``)."""
    data = base64.b64encode(gzip.compress(b'{"turns": ["fix the build"]}' * 8)).decode()
    size = -(-len(data) // parts)
    return [data[i * size : (i + 1) * size] for i in range(parts)]


async def _stopped_with_transcript(stand: Stand, api: Pod, parts: int) -> CodeMinionsSessionSnapshot:
    source = await start_session(api)
    await drive_to_work(stand, source)
    await api.wiring.session_service().stop(source)
    host = stand.host(source)
    await until(lambda: received(host, "session.stop"))
    for part, data in enumerate(_transcript_parts(parts)):
        host.emit("session.transcript", {"agent_session_id": "agent-src", "part": part, "parts": parts, "data": data})
    host.emit("session.stopped")
    await until(lambda: stand.session(source).state == SessionState.STOPPED)
    return stop_row_of(stand, source)


def stop_row_of(stand: Stand, sid: str) -> CodeMinionsSessionSnapshot:
    """The newest ``stop`` row of the session: the one holding the stop tag."""
    return [r for r in stand.snapshots(sid) if r.reason == SnapshotReason.STOP][-1]


async def test_work_stop_then_continue_admitted(stand):
    api = stand.pod("api")
    await stand.pod("pod-a").start()
    sid = await start_session(api)
    await drive_to_work(stand, sid)
    host = stand.host(sid)
    sessions = api.wiring.session_service()

    await sessions.stop(sid)
    await until(lambda: received(host, "session.stop"))

    # The pre-stop snapshot came first: session.checkpoint, then a hello lifted its fence, then session.stop.
    kinds = host.received_kinds()
    assert kinds.index("session.checkpoint") < kinds.index("session.stop")
    # AC1: the stop of a work session interrupts its turn right before the pre-stop checkpoint (the phase switch's
    # checkpoint came earlier, with no interrupt).
    assert kinds[-3:] == ["session.interrupt", "session.checkpoint", "session.stop"]
    [interrupt] = received(host, "session.interrupt")
    checkpoint = received(host, "session.checkpoint")[-1]
    assert interrupt["payload"] == {"stop_background": True, "stop_reason": "session_stopped"}
    assert interrupt["message_id"] == interrupt_message_id(checkpoint["message_id"])
    assert checkpoint["message_id"] == control_message_id(stop_row_of(stand, sid).id)
    assert host.interrupts == [interrupt["message_id"]]
    checkpoint_at = next(
        i for i, c in enumerate(host.calls) if c.call == "messages" and c.body["kind"] == "session.checkpoint"
    )
    stop_at = next(i for i, c in enumerate(host.calls) if c.call == "messages" and c.body["kind"] == "session.stop")
    assert any(c.call == "hello" and c.status == 200 for c in host.calls[checkpoint_at:stop_at])
    stop_row = stand.snapshots(sid)[-1]
    assert stop_row.reason == SnapshotReason.STOP  # the stop step writes no row of its own
    assert received(host, "session.stop")[0]["message_id"] == stop_step_message_id(stop_row.id)
    assert stand.session(sid).state == SessionState.STOPPING

    parts = _transcript_parts(2)
    for part, data in enumerate(parts):
        host.emit("session.transcript", {"agent_session_id": "agent-src", "part": part, "parts": 2, "data": data})
    stopped_seq = host.emit("session.stopped")
    await until(lambda: stand.session(sid).state == SessionState.STOPPED)

    assert stored_once(stand, sid).count("session.transcript") == 2  # stored as ordinary events
    stop_row = stop_row_of(stand, sid)
    assert stop_row.transcript_seq == stopped_seq
    assert stop_row.state == SnapshotRowState.READY
    assert stand.session(sid).continue_until is not None
    assert stand.actor(sid) not in stand.port.actors

    await sessions.continue_session(sid)  # restores the same session from its stop row (AC3)
    await until(lambda: stand.session(sid).state == SessionState.WORK)
    assert stand.bindings(sid)[-1].source_snapshot_id == stop_row.id


# --- AC9: restore and continue reclaim, and the restore kill window ---------------------------------------------


async def test_restore_reclaims_and_a_pod_killed_before_delivery_still_sends_one_session_agent(stand):
    api, pod_a = stand.pod("api"), await stand.pod("pod-a").start()
    sid = await start_session(api)
    await drive_to_work(stand, sid)
    [row] = stand.snapshots(sid)
    stand.port.lose(stand.actor(sid))

    pod_a.gate.held.add(AGENT)
    # Only pod-a may send the new binding's session.agent: once pod-a's hello has claimed that binding, the restore's
    # own best-effort delivery from the API process would send it past the held gate.
    api.gate.unreachable.add(AGENT)
    await api.wiring.session_service().restore(sid)
    host = stand.host(sid)
    await until(lambda: pod_a.gate.holding)
    assert stand.session(sid).state == SessionState.WORK
    await pod_a.kill()
    await stand.pod("pod-b").start()
    await until(lambda: agent_row(stand, sid).state == OutboxState.ACCEPTED)

    assert_resumed_before_bind_and_hello(stand, stand.bindings(sid)[-1].actor_name)
    hello = host.calls_of("hello")[0]
    assert hello.body["reclaim"] == {
        "current": tokens.open_token(row.claimed_token_enc),
        "new": tokens.open_token(stand.bindings(sid)[-1].token_enc),
    }
    assert (hello.body.get("stream"), hello.body["after_seq"]) == (None, 0)  # a fresh host on the new actor (D4)
    assert len(received(host, AGENT)) == 1  # the new binding's own, never the old binding's row
    assert [m["message_id"] for m in received(host, AGENT)] == [agent_row(stand, sid).message_id]


def assert_resumed_before_bind_and_hello(stand: Stand, actor_name: str) -> None:
    """Requirement 15: the create-from-tag actor was resumed after its egress policy step and before the bind write;
    its host only exists from that resume on, so every hello came after it."""
    calls = stand.port.calls
    assert calls.index(("ensure_egress_policy", actor_name)) < calls.index(("resume", actor_name))
    assert stand.port.resumed[actor_name] is None  # not bound yet at the resume
    assert stand.router.hosts[actor_name].calls_of("hello")


def watch_policy_step(stand: Stand) -> list[tuple[str, int]]:
    """Record ``(actor_name, host calls so far)`` at each ``ensure_egress_policy``: the step must precede any hello."""
    seen: list[tuple[str, int]] = []
    original = stand.port.ensure_egress_policy

    async def ensure(actor_name, policy):
        host = stand.router.hosts.get(actor_name)  # a create-from-tag actor serves no host before its resume
        seen.append((actor_name, len(host.calls) if host is not None else 0))
        return await original(actor_name, policy)

    stand.port.ensure_egress_policy = ensure
    return seen


async def test_continue_work_stop_restores_without_start(stand):
    """AC3, AC13: continue of a work stop restores the same session from its ``stop`` row, at that row's contract
    version, and sends no ``session.start``."""
    api = stand.pod("api")
    await stand.pod("pod-a").start()
    stop_row = await _stopped_with_transcript(stand, api, parts=2)
    sid = stop_row.session_id
    assert stop_row.transcript_seq is not None and stop_row.contract_version is not None
    starts = len(stand.rows(sid, START))
    policy_seen = watch_policy_step(stand)

    await api.wiring.session_service().continue_session(sid)
    await until(lambda: stand.session(sid).state == SessionState.WORK)

    binding = stand.bindings(sid)[-1]
    host = stand.host(sid)
    assert binding.source_snapshot_id == stop_row.id  # a same-session restore from the stop row
    assert binding.contract_version == stop_row.contract_version
    assert received(host, START) == [] and received(host, RESUME) == []
    assert len(stand.rows(sid, START)) == starts
    assert any(name == binding.actor_name for name, _ in policy_seen)
    await until(lambda: host.calls_of("hello"))
    assert_resumed_before_bind_and_hello(stand, binding.actor_name)
    assert host.calls_of("hello")[0].body["reclaim"]["current"] == tokens.open_token(stop_row.claimed_token_enc)
    assert stand.session(sid).continue_until is None


async def test_continue_never_replays_the_old_stop_into_the_new_incarnation(stand):
    """Stand fix 4: the continue's reclaim requeues the rows after the stop row's checkpoint, the old ``session.stop``
    among them; it belongs to the stopped incarnation and must never reach the new host. The session stays ``work``
    and a message is accepted."""
    api = stand.pod("api")
    await stand.pod("pod-a").start()
    stop_row = await _stopped_with_transcript(stand, api, parts=1)
    sid = stop_row.session_id
    assert len(stand.rows(sid, "session.stop")) == 1

    await api.wiring.session_service().continue_session(sid)
    await until(lambda: stand.session(sid).state == SessionState.WORK)
    host = stand.host(sid)
    await until(lambda: stand.bindings(sid)[-1].claimed_at is not None and stand.position(sid).generation > 0)
    await api.wiring.session_messages().send_message(sid, MessageContent.of_text("carry on"))
    await until(lambda: received(host, "session.message"))

    assert received(host, "session.stop") == []
    assert stand.session(sid).state == SessionState.WORK
    assert [r.state for r in stand.rows(sid, "session.stop")] == [OutboxState.LOST]


async def test_continue_of_a_suspend_stop_restores_the_old_way_on_the_same_session(stand):
    api = stand.pod("api")
    await stand.pod("pod-a").start()
    sid = await start_session(api)
    await drive_to_work(stand, sid)
    sessions = api.wiring.session_service()
    await sessions.suspend(sid)
    await until(lambda: stand.session(sid).state == SessionState.SUSPENDED)
    await sessions.stop(sid)
    await until(lambda: stand.session(sid).state == SessionState.STOPPED)
    [stop_row] = [r for r in stand.snapshots(sid) if r.transcript_generation is None and r.transcript_seq is None][-1:]
    retired = stand.position(sid).generation
    policy_seen = watch_policy_step(stand)

    await sessions.continue_session(sid)
    await until(lambda: stand.session(sid).state == SessionState.WORK)

    binding = stand.bindings(sid)[-1]
    host = stand.host(sid)
    assert binding.source_snapshot_id == stop_row.id  # a tag restore through the replacer, not a fresh incarnation
    assert stand.position(sid).generation >= retired
    assert received(host, RESUME) == [] and received(host, START) == []
    assert any(name == binding.actor_name for name, _ in policy_seen)
    await until(lambda: host.calls_of("hello"))
    assert_resumed_before_bind_and_hello(stand, binding.actor_name)
    assert host.calls_of("hello")[0].body["reclaim"]["current"] == tokens.open_token(stop_row.claimed_token_enc)
    assert stand.session(sid).continue_until is None


async def test_continue_from_a_forced_stop_row_reclaims_with_no_position_and_requeues_nothing(stand, monkeypatch):
    """AC4, AC6 (4g D3): the host never answers the pre-stop checkpoint, the step deadline passes and settle forces
    the snapshot: the stop row is ``ready`` with no checkpoint position. Continue from it re-claims the channel on a
    fresh host (no stream, ``after_seq`` 0) and requeues no rows."""
    from codemie.service.codeminions.channel import hello as hello_module

    requeued: list[tuple] = []
    original_requeue = hello_module.outbox_repo.requeue_after

    def requeue_after(db, sid, *position):
        requeued.append((sid, *position))
        return original_requeue(db, sid, *position)

    monkeypatch.setattr(hello_module.outbox_repo, "requeue_after", requeue_after)
    api = stand.pod("api")
    await stand.pod("pod-a").start()
    sid = await start_session(api)
    await drive_to_work(stand, sid)
    host = stand.host(sid)
    host.fence_on_checkpoint = False  # the host takes the pre-stop checkpoint but never answers it
    sessions = api.wiring.session_service()

    await sessions.stop(sid)
    await until(lambda: received(host, "session.checkpoint")[-1]["message_id"] == stand.session(sid).step_message_id)
    with Session(stand.engine) as db:  # the pre-stop step outlives its deadline
        session = db.get(CodeMinionsSession, sid)
        session.step_since = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
        db.add(session)
        db.commit()
    assert await api.wiring.snapshots.settle(sid) is True
    await api.wiring.snapshots.drain()

    await until(lambda: received(host, "session.stop"))
    host.emit("session.stopped")
    await until(lambda: stand.session(sid).state == SessionState.STOPPED)
    stop_row = stop_row_of(stand, sid)
    assert stop_row.state == SnapshotRowState.READY
    assert (stop_row.checkpoint_generation, stop_row.checkpoint_seq) == (None, None)
    assert stand.session(sid).continue_until is not None

    await sessions.continue_session(sid)
    await until(lambda: stand.session(sid).state == SessionState.WORK)

    binding = stand.bindings(sid)[-1]
    new_host = stand.host(sid)
    assert binding.source_snapshot_id == stop_row.id
    await until(lambda: new_host.calls_of("hello"))
    hello = new_host.calls_of("hello")[0]
    assert hello.body["reclaim"]["current"] == tokens.open_token(stop_row.claimed_token_enc)
    assert (hello.body.get("stream"), hello.body["after_seq"]) == (None, 0)
    await until(lambda: stand.bindings(sid)[-1].claimed_at is not None and stand.position(sid).generation > 0)
    assert requeued == []  # a forced row has no position: the reclaim requeues nothing
    assert stand.session(sid).continue_until is None


# --- AC7: the marker's own message right after a resume or a replace --------------------------------------------


async def test_resume_then_suspend_delivers_the_checkpoint_without_waiting(stand):
    api, pod_a = stand.pod("api"), await stand.pod("pod-a").start()
    sid = await start_session(api)
    await drive_to_work(stand, sid)
    sessions, host = api.wiring.session_service(), stand.host(sid)
    await sessions.suspend(sid)
    await until(lambda: stand.session(sid).state == SessionState.SUSPENDED)
    await pod_a.shutdown()  # no owner between the two calls: the host stays fenced by the first suspend
    assert host.fenced
    checkpoints = len(received(host, "session.checkpoint"))

    await sessions.resume(sid)
    await sessions.suspend(sid)
    assert len(received(host, "session.checkpoint")) == checkpoints  # 409 fenced: the row waits for the owner
    await stand.pod("pod-b").start()
    await until(lambda: len(received(host, "session.checkpoint")) == checkpoints + 1, deadline=3.0)
    await until(lambda: stand.session(sid).state == SessionState.SUSPENDED)


async def test_replace_then_stop_delivers_session_stop_without_waiting(stand):
    api, pod_a = stand.pod("api"), await stand.pod("pod-a").start()
    sid = await start_session(api)
    await drive_to_work(stand, sid)
    await pod_a.shutdown()  # no owner between the two calls: the new binding stays unclaimed
    stand.port.lose(stand.actor(sid))
    sessions = api.wiring.session_service()

    await sessions.restore(sid)
    await sessions.stop(sid)
    host = stand.host(sid)
    assert host.fenced and received(host, "session.stop") == []
    await stand.pod("pod-b").start()
    await until(lambda: received(host, "session.stop"), deadline=3.0)
    host.emit("session.stopped")
    await until(lambda: stand.session(sid).state == SessionState.STOPPED)


# --- AC12: a provider without memory suspend survives the phase switch and the stray-wake re-suspend --------------


def assert_host_moved_hello(stand: Stand, sid: str, generation_before: int) -> None:
    """The resume restarted the host (a new stream, nothing kept in memory) and the owner's Host-moved ``hello``
    (no stream, ``after_seq`` 0) opened a new generation on that stream."""
    host = stand.host(sid)
    name = stand.actor(sid)
    old_stream, calls_before = stand.port.restarts[name][-1]
    assert host.stream != old_stream
    moved = [
        c
        for c in host.calls[calls_before:]
        if c.call == "hello" and c.status == 200 and c.body.get("stream") is None and c.body["after_seq"] == 0
    ]
    assert moved, "no Host-moved hello after the restart"
    position = stand.position(sid)
    assert position.stream == host.stream and position.generation > generation_before


async def test_phase_switch_without_memory_suspend_ends_in_work_after_a_host_moved_hello(stand):
    stand.without_memory_suspend()
    api = stand.pod("api")
    await stand.pod("pod-a").start()
    sid = await start_session(api)
    await until(lambda: stand.bindings(sid)[0].claimed_at is not None)
    await until(lambda: stand.position(sid) is not None and stand.position(sid).generation > 0)
    generation = stand.position(sid).generation

    stand.host(sid).emit("setup.done")
    await until(lambda: stand.port.restarts.get(stand.actor(sid)))
    await until(lambda: accepted(stand, sid, AGENT))
    await until(lambda: stand.session(sid).snapshot_in_progress is None)
    await until(lambda: stand.position(sid).stream == stand.host(sid).stream)

    session = stand.session(sid)
    assert (session.state, session.phase) == (SessionState.WORK, "work")
    assert [row.reason for row in stand.snapshots(sid)] == ["phase_switch"]
    assert_host_moved_hello(stand, sid, generation)
    assert len(received(stand.host(sid), AGENT)) == 1  # the restarted host gets the one session.agent
    assert len(stand.rows(sid, AGENT)) == 1


async def test_stray_wake_resuspend_without_memory_suspend_then_resume_ends_in_work_after_a_host_moved_hello(stand):
    stand.without_memory_suspend()
    api = stand.pod("api")
    await stand.pod("pod-a").start()
    sid = await start_session(api)
    await drive_to_work(stand, sid)
    sessions = api.wiring.session_service()
    stand.port.tag_readiness = Readiness.PENDING  # the suspend tag is not ready: the sandbox is kept, not parked
    await sessions.suspend(sid)
    await until(lambda: stand.session(sid).state == SessionState.SUSPENDED)
    name = stand.actor(sid)
    assert name in stand.port.actors

    stand.port.set_actor_status(name, SandboxState.RUNNING)  # a stray wake
    steps = ChannelSteps(api.wiring.sessions, api.wiring.runtime, api.wiring.snapshots)
    await steps.resuspend_if_running(sid)
    assert stand.port.actors[name].state == SandboxState.SUSPENDED
    assert stand.session(sid).state == SessionState.SUSPENDED
    generation = stand.position(sid).generation
    restarts = len(stand.port.restarts.get(name, []))

    await sessions.resume(sid)
    assert len(stand.port.restarts.get(name, [])) == restarts + 1
    await until(lambda: stand.position(sid).stream == stand.host(sid).stream)
    await until(lambda: stand.session(sid).state == SessionState.WORK)

    assert stand.actor(sid) == name  # resumed in place: no restore
    assert_host_moved_hello(stand, sid, generation)
    await api.wiring.session_messages().send_message(sid, MessageContent.of_text("carry on"))
    await until(lambda: accepted(stand, sid, "session.message"))
    assert len(received(stand.host(sid), "session.message")) == 1
