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

"""The owner's poll task and its 409 reactions against the fake host (spec "Poll loop", "409 fenced", AC4, AC7)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import base64
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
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
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    SnapshotStep,
    utcnow,
)
from codemie.repository.codeminions_lease_repository import OwnerToken
from codemie.service.codeminions.channel import poller as poller_module
from codemie.service.codeminions.channel import tokens
from codemie.service.codeminions.channel.errors import HostMoved
from codemie.service.codeminions.channel.fence import OwnershipLapsed
from codemie.service.codeminions.channel.hello import HelloRunner
from codemie.service.codeminions.channel.host_channel import OutboxHostChannel
from codemie.service.codeminions.channel.outbox import CHECKPOINT_KIND, STOP_KIND, agent_message_id, control_message_id
from codemie.service.codeminions.channel.poller import PollerDeps, PollMode, SessionPoller, poll_mode
from codemie.service.codeminions.channel.reactions import FencedAction, fenced_action, react_to_fenced
from codemie.service.codeminions.channel.routing import EventRouter
from codemie.service.codeminions.sessions.replace import ReplaceOutcome
from codemie.service.codeminions.sessions.snapshots import SnapshotEngine, deliver_best_effort
from codemie.service.codeminions.sandbox.values import Actor, SandboxState
from codemie.service.encryption.encryption_factory import EncryptionFactory
from tests.codemie.service.codeminions.channel.fake_host import FakeRouter, failure
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsOwnerLease.__table__,
]
ACTOR = "cm-actor-1"
DEADLINE_S = 10.0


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


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def router():
    return FakeRouter()


class RecordingHooks:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def setup_done(self, actor_name: str, ok: bool = True, result: str | None = None) -> None:
        self.calls.append("setup_done")

    async def checkpoint_done(self, actor_name: str, position: tuple[int, int] | None = None) -> None:
        self.calls.append("checkpoint_done")

    async def session_stopped(self, actor_name: str, position: tuple[int, int] | None = None) -> None:
        self.calls.append("session_stopped")


class FakePort:
    def __init__(self) -> None:
        self.suspended: list[tuple[str, bool]] = []

    async def suspend(self, name: str, durable: bool = False):
        self.suspended.append((name, durable))


def _event(seq: int, kind: str) -> dict:
    return {"seq": seq, "time": "2026-11-18T10:00:00Z", "kind": kind, "source": "agent", "payload": {}}


class World:
    """One session with a claimed binding, its fake host and a poller wired to them."""

    def __init__(self, engine, router, *, state: str = SessionState.WORK, actor: str = ACTOR):
        self.engine = engine
        self.router = router
        self.sessions = CodeMinionsSessionRepository(engine=engine)
        self.events = CodeMinionsEventRepository(engine=engine)
        self.token = tokens.new_token()
        phase = SessionPhase.SETUP if state == SessionState.STARTING else SessionPhase.WORK
        with Session(engine) as db:
            session = CodeMinionsSession(user_id="u", task="t", state=state, phase=phase, size="standard")
            db.add(session)
            db.flush()
            binding = CodeMinionsBinding(
                session_id=session.id,
                actor_name=actor,
                token_enc=tokens.seal(self.token),
                bound_session_id=session.id,
                claimed_at=utcnow(),
            )
            db.add(binding)
            db.commit()
            self.sid, self.binding_id = session.id, binding.id
        self.host = router.add(actor, self.sid)
        self.host.claim(self.token)
        self.hooks = RecordingHooks()
        self.port = FakePort()
        self.released: list[str] = []
        client = router.client()
        self.deps = PollerDeps(
            client=client,
            address_of=router.address_of,
            router=EventRouter(self.hooks, self.events, self.sessions, engine=engine),
            hello=HelloRunner(client, router.address_of, self.sessions, self.events, engine=engine),
            channel=OutboxHostChannel(client, router.address_of, engine=engine),
            sessions=self.sessions,
            events=self.events,
            port=self.port,
        )

    def poller(self, **timing) -> SessionPoller:
        timing = {"wait_s": 1, "idle_s": 0.01, "backoff_s": 0.01, **timing}
        return SessionPoller(self.sid, self.deps, release=self.released.append, **timing)

    def open_position(self, kinds: list[str]) -> None:
        """Generation 1 on the host's stream, ``kinds`` emitted by the host and stored at seq 1..n, none acked."""
        assert self.events.open_generation(self.sid, 0, self.host.stream, 0)
        for kind in kinds:
            self.host.emit(kind)
        if kinds:
            self.events.store_events(self.sid, 1, [_event(seq, kind) for seq, kind in enumerate(kinds, start=1)])

    def marker(self, step: str) -> str:
        with Session(self.engine) as db:
            row = CodeMinionsSessionSnapshot(session_id=self.sid, tag_name="tag-marker", reason=SnapshotReason.SUSPEND)
            db.add(row)
            db.flush()
            session = db.get(CodeMinionsSession, self.sid)
            session.snapshot_in_progress, session.snapshot_step = row.id, step
            session.step_kind, session.step_message_id = CHECKPOINT_KIND, control_message_id(row.id)
            session.step_since = session.step_since or utcnow()
            db.add(session)
            db.commit()
            return row.id

    def add_message(self, message_id: str) -> None:
        with Session(self.engine) as db:
            assert outbox_repo.insert_message(
                db,
                self.sid,
                message_id,
                "session.message",
                {"content": [{"type": "text", "text": "hi"}], "options": {}},
            )
            db.commit()

    def row_state(self, message_id: str) -> str:
        with Session(self.engine) as db:
            rows = outbox_repo.pending_in_order(db, self.sid, states=list(OutboxState))
            return next(r.state for r in rows if r.message_id == message_id)

    def set_state(self, state: str) -> None:
        with Session(self.engine) as db:
            session = db.get(CodeMinionsSession, self.sid)
            session.state = state
            db.add(session)
            db.commit()

    def calls(self) -> list[str]:
        return [c.call for c in self.host.calls]


async def _until(predicate, deadline: float = DEADLINE_S) -> None:
    async with asyncio.timeout(deadline):
        while not predicate():
            await asyncio.sleep(0.005)


async def _run_until(poller: SessionPoller, predicate) -> None:
    """Run the poller until ``predicate`` holds, then stop it and wait for it to end."""
    task = asyncio.create_task(poller.run())
    try:
        await _until(lambda: predicate() or task.done())
    finally:
        poller.stop()
        await asyncio.wait_for(task, DEADLINE_S)


# --- the poll loop ---------------------------------------------------------------------------------------------------


async def test_no_poll_in_suspended_or_step_backend_and_takeover_routes_before_hello(engine, router):
    for state in (SessionState.SUSPENDED, SessionState.STOPPED, SessionState.FAILED):
        world = World(engine, router, state=state, actor=f"cm-{state}")
        world.open_position([])
        await asyncio.wait_for(world.poller().run(), DEADLINE_S)  # exits by itself
        assert world.host.calls_of("events") == [], state
        assert world.released == [world.sid], state

    backend = World(engine, router, actor="cm-backend")
    backend.open_position([])
    backend.marker(SnapshotStep.BACKEND)
    poller = backend.poller()
    task = asyncio.create_task(poller.run())
    await asyncio.sleep(0.1)  # several idle periods
    poller.stop()
    await asyncio.wait_for(task, DEADLINE_S)
    assert backend.host.calls == []  # neither an events poll nor a hello

    takeover = World(engine, router)
    takeover.open_position(["agent.message", "setup.done"])  # stored by an earlier owner, never acked
    await _run_until(takeover.poller(), lambda: takeover.host.calls_of("events"))
    calls = takeover.calls()
    assert calls.index("ack") < calls.index("hello") < calls.index("events")
    assert takeover.host.acked_seq == 2
    assert takeover.events.position(takeover.sid).acked_seq == 2
    assert takeover.hooks.calls == ["setup_done"]


@pytest.mark.parametrize(
    ("state", "step", "mode"),
    [
        (SessionState.STARTING, None, PollMode.POLL),
        (SessionState.WORK, None, PollMode.POLL),
        (SessionState.RESUMING, None, PollMode.POLL),
        (SessionState.WORK, SnapshotStep.HOST, PollMode.POLL),
        (SessionState.SUSPENDING, SnapshotStep.HOST, PollMode.POLL),
        (SessionState.STOPPING, SnapshotStep.HOST, PollMode.POLL),
        (SessionState.SUSPENDING, SnapshotStep.BACKEND, PollMode.WAIT),
        (SessionState.STOPPING, SnapshotStep.BACKEND, PollMode.WAIT),
        (SessionState.WORK, SnapshotStep.BACKEND, PollMode.WAIT),
        (SessionState.SUSPENDING, None, PollMode.WAIT),
        (SessionState.SUSPENDED, None, PollMode.EXIT),
        (SessionState.STOPPED, None, PollMode.EXIT),
        (SessionState.FAILED, None, PollMode.EXIT),
    ],
)
async def test_poll_mode_follows_state_and_marker_step(state, step, mode):
    session = SimpleNamespace(
        state=state,
        snapshot_in_progress=None if step is None else "snap",
        snapshot_step=step,
        step_kind=None if step is None else CHECKPOINT_KIND,
    )
    assert poll_mode(session) == mode


@pytest.mark.parametrize(("step", "mode"), [(SnapshotStep.HOST, PollMode.POLL), (SnapshotStep.BACKEND, PollMode.WAIT)])
async def test_poll_mode_of_a_stop_step_without_a_marker(step, mode):
    """A stop step in ``stopping`` is read off the step, not a marker: it has none."""
    session = SimpleNamespace(
        state=SessionState.STOPPING,
        snapshot_in_progress=None,
        snapshot_step=step,
        step_kind=STOP_KIND,
        step_message_id="stop-message",
    )
    assert poll_mode(session) == mode


async def test_poll_mode_of_a_missing_session_is_exit():
    assert poll_mode(None) == PollMode.EXIT


@pytest.mark.parametrize("state", list(SessionState))
@pytest.mark.parametrize("step", [None, SnapshotStep.HOST, SnapshotStep.BACKEND])
async def test_poll_mode_exits_for_revoked_session_in_every_state(state, step):
    """A revoked session closes its host channel at the flag, whatever its state and host step."""
    session = SimpleNamespace(
        state=state,
        revoked=True,
        snapshot_in_progress=None if step is None else "snap",
        snapshot_step=step,
        step_kind=None if step is None else CHECKPOINT_KIND,
    )
    assert poll_mode(session) == PollMode.EXIT


async def test_events_are_ingested_routed_and_acked(engine, router):
    world = World(engine, router)
    world.open_position([])
    world.host.emit("agent.message")
    world.host.emit("setup.done")
    await _run_until(world.poller(), lambda: world.host.acked_seq == 2)
    position = world.events.position(world.sid)
    assert (position.stored_seq, position.acked_seq) == (2, 2)
    assert world.hooks.calls == ["setup_done"]


async def test_first_hello_in_starting_opens_the_generation_then_polls(engine, router):
    world = World(engine, router, state=SessionState.STARTING)
    world.host.emit("setup.done")
    await _run_until(world.poller(), lambda: world.host.acked_seq == 1)
    assert world.events.position(world.sid).generation == 1
    assert world.hooks.calls == ["setup_done"]


async def test_session_leaving_poll_states_ends_the_task_and_releases(engine, router):
    world = World(engine, router)
    world.open_position([])
    world.host.long_poll_s = 5
    poller = world.poller(wait_s=25)
    task = asyncio.create_task(poller.run())
    await _until(lambda: world.host.calls_of("events"))
    world.set_state(SessionState.SUSPENDED)
    poller.wake()
    await asyncio.wait_for(task, DEADLINE_S)
    assert world.released == [world.sid]


async def test_wake_cancels_the_long_poll_and_runs_a_due_hello(engine, router):
    world = World(engine, router)
    world.open_position([])
    world.host.long_poll_s = 5
    poller = world.poller(wait_s=25)
    task = asyncio.create_task(poller.run())
    try:
        await _until(lambda: world.host.calls_of("events"))
        assert len(world.host.calls_of("hello")) == 1  # the takeover hello
        world.sessions.mark_hello_due(world.binding_id)
        poller.wake()
        await _until(lambda: len(world.host.calls_of("hello")) == 2, deadline=1.0)  # well before the 5 s poll ends
    finally:
        poller.stop()
        await asyncio.wait_for(task, DEADLINE_S)


async def test_host_moved_on_events_runs_the_host_moved_procedure(engine, router):
    world = World(engine, router)
    world.open_position(["agent.message"])
    world.events.mark_acked(world.sid, 1, 1)
    world.host.acked_seq = 1
    poller = world.poller()
    task = asyncio.create_task(poller.run())
    try:
        await _until(lambda: world.host.calls_of("events"))
        hellos = len(world.host.calls_of("hello"))
        world.host.restart(keep_through=1)  # the next poll answers on another stream
        # the predicate reads only the fake host: the poller's worker threads own the sqlite connection meanwhile
        await _until(lambda: len(world.host.calls_of("hello")) > hellos and world.host.calls[-1].status == 200)
    finally:
        poller.stop()
        await asyncio.wait_for(task, DEADLINE_S)
    assert world.events.position(world.sid).stream == world.host.stream
    assert len(world.host.calls_of("hello")) > hellos


async def test_stop_during_a_cycle_sends_nothing_more(engine, router):
    world = World(engine, router)
    world.open_position(["agent.message"])
    world.add_message("m-1")
    poller = world.poller()
    route_window = world.deps.router.route_window

    async def route_then_stop(session_id):  # the self-fence lands while the stored window is routed
        poller.stop()
        return await route_window(session_id)

    world.deps.router.route_window = route_then_stop
    await asyncio.wait_for(poller.run(), DEADLINE_S)

    assert world.calls() == []  # no ack, hello, send or poll after the stop
    assert world.row_state("m-1") == OutboxState.PENDING
    assert world.released == [world.sid]


async def test_an_unclaimed_binding_says_hello_before_any_other_call(engine, router):
    world = World(engine, router)
    world.open_position(["agent.message", "setup.done"])  # stored on the binding before a replace
    with Session(engine) as db:
        db.exec(update(CodeMinionsBinding).where(CodeMinionsBinding.id == world.binding_id).values(claimed_at=None))
        db.commit()

    await _run_until(world.poller(), lambda: world.host.acked_seq == 2)

    assert world.calls()[0] == "hello"
    assert world.hooks.calls == ["setup_done"]
    assert world.events.position(world.sid).acked_seq == 2


async def test_transient_error_backs_off_and_retries(engine, router):
    world = World(engine, router)
    world.open_position([])
    world.host.script_error("events", httpx.ConnectError("down"))
    world.host.emit("agent.message")
    await _run_until(world.poller(), lambda: world.host.acked_seq == 1)
    assert len(world.host.calls_of("events")) >= 2


async def test_fenced_delivery_in_work_runs_hello_then_delivers(engine, router):
    world = World(engine, router)
    world.open_position([])
    world.add_message("m-1")
    world.host.script("messages", 409, failure("fenced"))
    await _run_until(world.poller(), lambda: world.host.received_kinds() == ["session.message"])
    assert world.row_state("m-1") == OutboxState.ACCEPTED
    assert len(world.host.calls_of("hello")) == 2  # the takeover hello and the one the fence asked for
    assert world.port.suspended == []


async def test_stale_lease_on_a_delivery_ends_the_task_quietly_and_leaves_the_row_pending(engine, router):
    """409 stale_lease the lease row confirms (no owner in context here): no retry, no Host moved, the task ends."""
    world = World(engine, router)
    world.open_position([])
    world.add_message("m-1")
    world.host.script("messages", 409, failure("stale_lease", lease_epoch=9))
    poller = world.poller()

    await asyncio.wait_for(poller.run(), 5)

    assert world.row_state("m-1") == OutboxState.PENDING
    assert len(world.host.calls_of("messages")) == 1
    assert len(world.host.calls_of("hello")) == 1  # the takeover hello only: no Host-moved hello
    assert world.released == [world.sid]


async def test_stale_lease_on_the_takeover_hello_ends_the_task(engine, router):
    world = World(engine, router)
    world.open_position([])
    world.host.lease_epoch = 9  # a newer owner's hello passed this pod's epoch on the host

    await asyncio.wait_for(world.poller().run(), 5)

    assert len(world.host.calls_of("hello")) == 1
    assert world.host.calls_of("messages") == []
    assert world.released == [world.sid]


# --- 409 fenced reactions --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "step_kind", "action"),
    [
        (SessionState.SUSPENDED, None, FencedAction.RESUSPEND),
        (SessionState.WORK, None, FencedAction.HELLO),
        (SessionState.RESUMING, None, FencedAction.KEEP_PENDING),
        (SessionState.WORK, CHECKPOINT_KIND, FencedAction.KEEP_PENDING),
        (SessionState.SUSPENDING, CHECKPOINT_KIND, FencedAction.KEEP_PENDING),
        (SessionState.STOPPING, CHECKPOINT_KIND, FencedAction.KEEP_PENDING),
        (SessionState.STOPPING, STOP_KIND, FencedAction.KEEP_PENDING),
    ],
)
async def test_fenced_action_by_state_and_step(state, step_kind, action):
    assert fenced_action(SimpleNamespace(state=state, step_kind=step_kind)) == action


async def test_fenced_in_suspended_suspends_again_with_no_state_change(engine, router):
    world = World(engine, router, state=SessionState.SUSPENDED)
    before = world.sessions.get(world.sid)
    action = await react_to_fenced(before, world.sessions.open_binding(world.sid), world.sessions, world.port)
    assert action == FencedAction.RESUSPEND
    assert world.port.suspended == [(ACTOR, True)]
    after = world.sessions.get(world.sid)
    assert (after.state, after.version) == (SessionState.SUSPENDED, before.version)
    assert not world.sessions.open_binding(world.sid).hello_due


async def test_fenced_in_work_without_marker_sets_hello_due(engine, router):
    world = World(engine, router)
    action = await react_to_fenced(
        world.sessions.get(world.sid), world.sessions.open_binding(world.sid), world.sessions, world.port
    )
    assert action == FencedAction.HELLO
    assert world.sessions.open_binding(world.sid).hello_due
    assert world.port.suspended == []


async def test_fenced_under_a_marker_leaves_the_row_pending(engine, router):
    world = World(engine, router)
    world.marker(SnapshotStep.HOST)
    action = await react_to_fenced(
        world.sessions.get(world.sid), world.sessions.open_binding(world.sid), world.sessions, world.port
    )
    assert action == FencedAction.KEEP_PENDING
    assert not world.sessions.open_binding(world.sid).hello_due
    assert world.port.suspended == []


# --- the send-path fence (AR-8, AC7): fake clock, no cancellation ----------------------------------------------------

FENCE_AT = 10.0  # the owner's deadline on the fake clock
LAPSED_RUN_S = 5.0  # a lapsed poll task ends by itself well within this


NEW_ACTOR = "cm-new-actor"


class RunningPort:
    """The replaced actor reads running: ``finish_in_flight`` goes on to the bind write, ``hello`` and delivery."""

    async def get(self, name: str) -> Actor:
        return Actor(name, f"uid-{name}", SandboxState.RUNNING, None, "tpl-src", "tag-src")

    async def ensure_egress_policy(self, actor_name: str, policy) -> None:
        """The policy step before the bind write succeeds (AC7)."""


class Lapse:
    """A fake owner clock and deadline, a predicate over them, and spies on what must not follow a lapse."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.now = 0.0
        self.calls_at_lapse: int | None = None
        self.cycle_errors: list[type[BaseException]] = []
        self.reacted: list[str] = []
        self.marked: list[tuple[int, int]] = []
        mark_acked = world.events.mark_acked

        def spy_mark_acked(session_id, generation, seq):
            self.marked.append((generation, seq))
            return mark_acked(session_id, generation, seq)

        world.events.mark_acked = spy_mark_acked
        on_host_moved = world.deps.hello.on_host_moved

        async def spy_on_host_moved(session_id, error):
            self.reacted.append("on_host_moved")
            return await on_host_moved(session_id, error)

        world.deps.hello.on_host_moved = spy_on_host_moved

    def may_send(self) -> bool:
        return self.now < FENCE_AT

    def lapse(self) -> None:
        self.now = FENCE_AT
        self.calls_at_lapse = len(self.world.host.calls)

    def after_call(self, call: str, nth: int = 1) -> None:
        """Pass the deadline once the host answered its ``nth`` ``call`` (while the answer is in flight)."""
        request = self.world.router.request

        async def lapsing(address, method, path, **kwargs):
            try:
                return await request(address, method, path, **kwargs)
            finally:
                if self.calls_at_lapse is None and len(self.world.host.calls_of(call)) >= nth:
                    self.lapse()

        self.world.router.request = lapsing

    def poller(self) -> SessionPoller:
        poller = self.world.poller(may_send=self.may_send)
        cycle = poller._cycle
        react_to_fenced = poller._react_to_fenced

        async def spy_cycle():
            try:
                await cycle()
            except BaseException as error:
                self.cycle_errors.append(type(error))
                raise

        async def spy_react_to_fenced():
            self.reacted.append("react_to_fenced")
            return await react_to_fenced()

        poller._cycle = spy_cycle
        poller._react_to_fenced = spy_react_to_fenced
        return poller

    async def run(self, poller: SessionPoller) -> None:
        """The task ends by itself (no stop, no cancel, no exception: no "poll task failed"), sending nothing more."""
        await asyncio.wait_for(poller.run(), LAPSED_RUN_S)
        assert poller._stopped
        assert self.calls_at_lapse is not None
        assert len(self.world.host.calls) == self.calls_at_lapse
        assert self.reacted == []
        assert self.world.released == [self.world.sid]
        assert not self.world.sessions.open_binding(self.world.sid).hello_due


async def test_lapse_between_two_outbox_rows_sends_no_second_row(engine, router):
    world = World(engine, router)
    world.open_position([])
    world.add_message("m-1")
    world.add_message("m-2")
    lapse = Lapse(world)
    lapse.after_call("messages")
    await lapse.run(lapse.poller())
    assert world.host.received_kinds() == ["session.message"]
    assert world.row_state("m-2") == OutboxState.PENDING
    assert lapse.cycle_errors == [OwnershipLapsed]
    assert world.calls().count("events") == 0


async def test_lapse_between_two_routed_rows_routes_no_second_row_and_acks_nothing(engine, router):
    world = World(engine, router)
    world.open_position(["setup.done", "setup.done"])
    lapse = Lapse(world)
    setup_done = world.hooks.setup_done

    async def lapsing_setup_done(actor_name, ok=True, result=None):
        await setup_done(actor_name)
        lapse.lapse()

    world.hooks.setup_done = lapsing_setup_done
    await lapse.run(lapse.poller())
    assert world.hooks.calls == ["setup_done"]
    assert lapse.marked == []
    assert world.calls() == []  # no ack, hello or poll
    assert world.events.position(world.sid).acked_seq == 0
    assert lapse.cycle_errors == [OwnershipLapsed]


async def test_lapse_during_a_hello_retry_sends_no_retry_and_writes_nothing(engine, router):
    world = World(engine, router)
    world.open_position([])
    world.host.script("hello", 409, failure("stream_mismatch", stream="s-elsewhere", latest_seq=0))
    lapse = Lapse(world)
    lapse.after_call("hello")
    before = world.events.position(world.sid)
    await lapse.run(lapse.poller())
    assert world.calls() == ["hello"]
    after = world.events.position(world.sid)
    assert (after.generation, after.stream) == (before.generation, before.stream)
    assert world.sessions.get(world.sid).state == SessionState.WORK
    assert lapse.cycle_errors == [OwnershipLapsed]


async def test_hook_delivery_after_the_lapse_leaves_its_row_pending_and_nothing_is_acked(engine, router):
    world = World(engine, router)
    world.open_position(["setup.done"])
    lapse = Lapse(world)

    # a hook's guarded write commits a row, then delivers it
    async def checkpointing_setup_done(actor_name, ok=True, result=None):
        lapse.lapse()
        world.add_message("m-hook")
        await deliver_best_effort(world.deps.channel, world.sid)

    world.hooks.setup_done = checkpointing_setup_done
    await lapse.run(lapse.poller())
    assert world.row_state("m-hook") == OutboxState.PENDING
    assert lapse.marked == []
    assert world.calls() == []  # no send, ack, hello or poll
    assert lapse.cycle_errors == [OwnershipLapsed]


async def test_background_step_spawned_from_a_hook_after_the_lapse_leaves_its_row_pending(engine, router):
    world = World(engine, router)
    world.open_position(["setup.done"])
    lapse = Lapse(world)
    spawned: list[asyncio.Task] = []

    # like SnapshotEngine._spawn: the default context copy
    async def spawning_setup_done(actor_name, ok=True, result=None):
        lapse.lapse()
        world.add_message("m-background")
        spawned.append(asyncio.get_running_loop().create_task(deliver_best_effort(world.deps.channel, world.sid)))

    world.hooks.setup_done = spawning_setup_done
    await lapse.run(lapse.poller())
    await asyncio.wait_for(asyncio.gather(*spawned), DEADLINE_S)
    assert world.row_state("m-background") == OutboxState.PENDING
    assert world.calls() == []


async def test_background_finish_in_flight_spawned_from_a_hook_after_the_lapse_leaves_its_row_pending(engine, router):
    world = World(engine, router)
    world.open_position(["setup.done"])
    new_token = tokens.new_token()
    new_host = router.add(NEW_ACTOR, world.sid)
    new_host.claim(new_token)
    snapshots = SnapshotEngine(world.sessions, SimpleNamespace(port=RunningPort()), world.deps.channel)
    lapse = Lapse(world)
    poller_done = asyncio.Event()
    spawned: list[asyncio.Task] = []

    async def finish(session, binding):
        # Exercise the inherited fence after the poller has left its own fenced context.
        await poller_done.wait()
        return binding.id, await snapshots.finish_in_flight(session, binding)

    # a replace interrupted after create, finished in the background
    async def spawning_setup_done(actor_name, ok=True, result=None):
        lapse.lapse()
        world.set_state(SessionState.RESUMING)
        with Session(engine) as db:
            db.add(
                CodeMinionsSessionSnapshot(
                    session_id=world.sid,
                    tag_name="tag-src",
                    template_name="tpl-src",
                    reason=SnapshotReason.PHASE_SWITCH,
                    state=SnapshotRowState.READY,
                )
            )
            db.commit()
        binding = world.sessions.insert_binding(
            world.sid, NEW_ACTOR, token_enc=tokens.seal(new_token), bound_session_id=world.sid
        )
        spawned.append(snapshots._spawn(finish(world.sessions.get(world.sid), binding)))

    world.hooks.setup_done = spawning_setup_done
    try:
        await asyncio.wait_for(lapse.poller().run(), LAPSED_RUN_S)
    finally:
        poller_done.set()
        assert await snapshots.drain(DEADLINE_S) == 0
    [task] = spawned
    binding_id, outcome = task.result()
    assert outcome == ReplaceOutcome.REPLACED  # the bind write and the agent row were committed
    assert world.row_state(agent_message_id(binding_id)) == OutboxState.PENDING
    assert new_host.calls == []
    assert world.calls() == []
    assert lapse.cycle_errors == [OwnershipLapsed]


@pytest.mark.parametrize(
    ("status", "body"),
    [(200, None), (401, None), (409, failure("stream_mismatch"))],
    ids=["claimed", "unauthorized", "host-moved-held"],
)
async def test_hello_answered_after_the_lapse_writes_nothing(engine, router, status, body):
    world = World(engine, router)
    world.open_position([])
    if status != 200:
        world.host.script("hello", status, body)
    writes: list[str] = []
    for owner, name in (
        (world.sessions, "record_hello"),
        (world.sessions, "mark_hello_due"),
        (world.sessions, "transition"),
        (world.events, "open_generation"),
    ):
        original = getattr(owner, name)

        def spy(*args, _name=name, _original=original, **kwargs):
            writes.append(_name)
            return _original(*args, **kwargs)

        setattr(owner, name, spy)
    lapse = Lapse(world)
    lapse.after_call("hello")
    await lapse.run(lapse.poller())
    assert writes == []
    assert world.calls() == ["hello"]
    assert world.sessions.get(world.sid).state == SessionState.WORK
    assert lapse.cycle_errors == [OwnershipLapsed]


@pytest.mark.parametrize(
    "answer",
    [failure("fenced"), failure("stream_mismatch", stream="s-elsewhere", latest_seq=0)],
    ids=["fenced", "host-moved"],
)
async def test_delivery_answered_after_the_lapse_gets_no_reaction(engine, router, answer):
    world = World(engine, router)
    world.open_position([])
    world.add_message("m-1")
    world.host.script("messages", 409, answer)
    lapse = Lapse(world)
    lapse.after_call("messages")
    await lapse.run(lapse.poller())
    assert world.row_state("m-1") == OutboxState.PENDING
    assert world.calls() == ["hello", "messages"]
    assert lapse.cycle_errors == [OwnershipLapsed]


async def test_events_answered_host_moved_after_the_lapse_gets_no_reaction(engine, router):
    world = World(engine, router)
    world.open_position([])
    world.host.script("events", 409, failure("stream_mismatch", stream="s-elsewhere", latest_seq=0))
    lapse = Lapse(world)
    lapse.after_call("events")
    await lapse.run(lapse.poller())
    assert world.calls() == ["hello", "events"]
    assert lapse.cycle_errors == [HostMoved]  # a router answer, not a lapse: the fence check decides


async def test_ack_answered_host_moved_after_the_lapse_gets_no_reaction(engine, router):
    world = World(engine, router)
    world.open_position(["agent.message"])
    world.host.script("ack", 409, failure("stream_mismatch", stream="s-elsewhere", latest_seq=0))
    lapse = Lapse(world)
    lapse.after_call("ack")
    await lapse.run(lapse.poller())
    assert world.calls() == ["ack"]
    assert lapse.cycle_errors == [HostMoved]  # a router answer, not a lapse: the fence check decides


async def test_events_answered_after_the_lapse_change_only_the_event_store(engine, router):
    world = World(engine, router)
    world.open_position([])
    world.host.emit("setup.done")
    lapse = Lapse(world)
    lapse.after_call("events")
    before = world.sessions.get(world.sid)
    await lapse.run(lapse.poller())
    position = world.events.position(world.sid)
    assert (position.stored_seq, position.acked_seq) == (1, 0)
    assert world.hooks.calls == []
    assert lapse.marked == []
    after = world.sessions.get(world.sid)
    assert (after.state, after.version) == (before.state, before.version)
    assert world.calls() == ["hello", "events"]
    assert lapse.cycle_errors == [OwnershipLapsed]


async def test_an_unfenced_poller_is_not_stopped_by_the_fence(engine, router):
    world = World(engine, router)
    world.open_position([])
    world.host.emit("agent.message")
    await _run_until(world.poller(), lambda: world.host.acked_seq == 1)
    assert world.host.acked_seq == 1


class HeaderRouter(FakeRouter):
    """The fake router, also recording (actor, call path, contract header, query) of each request."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[tuple[str, str, str, dict | None]] = []

    async def request(self, address, method, path, *, headers, json=None, params=None, read_timeout):  # noqa: PLR0913
        self.seen.append((address.authority, path, headers["Codeminions-Contract"], params))
        return await super().request(
            address, method, path, headers=headers, json=json, params=params, read_timeout=read_timeout
        )


async def test_a_replace_to_a_binding_at_another_version_is_spoken_on_the_next_cycle(engine, synthetic_contract):
    older = synthetic_contract - 1
    contract_module._index()["versions"][str(synthetic_contract)]["limits"]["max_events"] = 7
    router = HeaderRouter()
    world = World(engine, router)
    world.open_position([])
    world.host.version = older
    with Session(engine) as db:
        db.get(CodeMinionsBinding, world.binding_id).contract_version = older
        db.commit()
    polls = lambda actor: [s for s in router.seen if s[0] == actor and s[1] == "/v1/events"]  # noqa: E731

    poller = world.poller()
    task = asyncio.create_task(poller.run())
    try:
        await _until(lambda: polls(ACTOR))
        with Session(engine) as db:  # the replace: the old binding ends, a claimed one at N becomes current
            db.get(CodeMinionsBinding, world.binding_id).ended_at = utcnow()
            replacement = CodeMinionsBinding(
                session_id=world.sid,
                actor_name="cm-actor-2",
                token_enc=tokens.seal(world.token),
                bound_session_id=world.sid,
                claimed_at=utcnow(),
                contract_version=synthetic_contract,
            )
            db.add(replacement)
            db.commit()
        router.add("cm-actor-2", world.sid, stream=world.host.stream, version=synthetic_contract).claim(world.token)
        poller.wake()
        await _until(lambda: polls("cm-actor-2"))
    finally:
        poller.stop()
        await asyncio.wait_for(task, DEADLINE_S)

    (_, _, before, before_query), *_ = polls(ACTOR)
    (_, _, after, after_query), *_ = polls("cm-actor-2")
    assert (before, before_query["max"]) == (str(older), 1000)
    assert (after, after_query["max"]) == (str(synthetic_contract), 7)


# --- a stored version this build does not serve ----------------------------------------------------------------------

SERVED = 2  # this build's current() and its only listed version: 3 is newer, 1 retired


def _store_version(world: World, version: int | None) -> None:
    with Session(world.engine) as db:
        db.get(CodeMinionsBinding, world.binding_id).contract_version = version
        db.commit()


def _logged(mock, text: str) -> int:
    return sum(text in str(call.args[0]) for call in mock.call_args_list)


async def test_a_poller_meeting_a_newer_version_mid_task_releases_once_logs_once_and_ends(
    engine, router, contract_versions, monkeypatch
):
    contract_versions(current=SERVED, versions=[SERVED])
    world = World(engine, router)
    world.open_position([])
    warning = MagicMock(wraps=poller_module.logger.warning)
    monkeypatch.setattr(poller_module.logger, "warning", warning)
    poller = world.poller()
    task = asyncio.create_task(poller.run())
    try:
        await _until(lambda: world.host.calls_of("events"))
        hellos = len(world.host.calls_of("hello"))  # the takeover hello of the first cycle
        _store_version(world, SERVED + 1)  # a replace by a newer build raced this claim
        poller.wake()
        await asyncio.wait_for(asyncio.shield(task), DEADLINE_S)  # the poll task ends by itself
    finally:
        poller.stop()
        await asyncio.wait_for(task, DEADLINE_S)

    assert world.released == [world.sid]
    assert _logged(warning, "newer contract version") == 1
    assert _logged(warning, "backing off") == 0
    assert len(world.host.calls_of("hello")) == hellos
    assert world.sessions.get(world.sid).state == SessionState.WORK


async def test_a_retired_version_fails_the_session_once_from_the_poll_cycle_with_no_back_off(
    engine, router, contract_versions, monkeypatch
):
    contract_versions(current=SERVED, versions=[SERVED])
    world = World(engine, router)
    world.open_position([])
    _store_version(world, SERVED - 1)
    before = world.sessions.get(world.sid).version
    warning = MagicMock(wraps=poller_module.logger.warning)
    monkeypatch.setattr(poller_module.logger, "warning", warning)
    poller = world.poller(backoff_s=60)  # a back-off would outlast the deadline below

    await asyncio.wait_for(poller.run(), DEADLINE_S)  # ends by itself, without a back-off pause

    session = world.sessions.get(world.sid)
    assert (session.state, session.version) == (SessionState.FAILED, before + 1)
    assert world.released == [world.sid]
    assert world.host.calls == []
    assert _logged(warning, "backing off") == 0


# --- the write fence (lease epoch) -----------------------------------------------------------------------------------


def _lease(engine, session_id: str, owner_id: str, epoch: int) -> None:
    """Put the session's lease row at ``owner_id`` and ``epoch`` (live for an hour)."""
    with Session(engine) as db:
        row = db.get(CodeMinionsOwnerLease, session_id) or CodeMinionsOwnerLease(
            session_id=session_id, owner_id=owner_id, expires_at=utcnow()
        )
        row.owner_id, row.epoch, row.expires_at = owner_id, epoch, utcnow() + timedelta(hours=1)
        db.add(row)
        db.commit()


async def test_a_poller_writing_at_its_epoch_stores_routes_and_acks(engine, router):
    world = World(engine, router)
    world.open_position([])
    _lease(engine, world.sid, "pod-a", 3)
    # Pause empty follow-up polls so the loop does not spin SQLite commits before stop() lands.
    world.host.long_poll_s = 1.0
    world.host.emit("agent.message")
    world.host.emit("setup.done")
    owner = OwnerToken(world.sid, "pod-a", epoch=lambda: 3)

    await _run_until(world.poller(owner=owner), lambda: world.host.acked_seq == 2)

    position = world.events.position(world.sid)
    assert (position.stored_seq, position.acked_seq) == (2, 2)
    assert world.hooks.calls == ["setup_done"]


async def test_a_poller_whose_lease_was_taken_over_writes_nothing_and_ends(engine, router):
    world = World(engine, router)
    world.open_position([])
    _lease(engine, world.sid, "pod-b", 4)  # pod-b took the lease over while pod-a's poller was stalled
    world.host.emit("agent.message")
    world.host.emit("setup.done")
    lost: list[int | None] = []
    owner = OwnerToken(world.sid, "pod-a", epoch=lambda: 3, on_lost=lost.append)
    poller = world.poller(owner=owner)

    await asyncio.wait_for(poller.run(), DEADLINE_S)  # ends on its own: a refused commit is a lost lease

    position = world.events.position(world.sid)
    assert (position.generation, position.stored_seq, position.acked_seq) == (1, 0, 0)
    assert world.hooks.calls == []
    assert world.host.acked_seq == 0
    assert lost and set(lost) == {3}
    assert world.released == [world.sid]  # the release runs outside the owner token
