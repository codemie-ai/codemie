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

"""The owner supervisor: two owners on one database against the fake host (spec "Owner and lease", AC3, AC4).

The database is a file sqlite shared by several connections (the owners, their renew loops and their poll tasks run
in worker threads at once), with every transaction ``BEGIN IMMEDIATE`` so concurrent writers wait instead of failing.
sqlite's ``datetime()`` is replaced by one with microseconds, so the lease clock is as fine as the TTLs here (1 s).
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import dataclasses
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, event, update
from sqlmodel import Session, SQLModel, select

import tests.codemie.sqlite_harness  # noqa: F401  # registers the JSONB/ARRAY sqlite compilation
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.core.lease import LeaseGrant
from codemie.repository.codeminions_lease_repository import CodeMinionsLeaseRepository, OwnerLease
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
    SessionState,
    utcnow,
)
from codemie.service.codeminions.channel import owner as owner_module
from codemie.service.codeminions.channel import tokens
from codemie.service.codeminions.channel.client import ChannelClient
from codemie.service.codeminions.channel.hello import HelloRunner
from codemie.service.codeminions.channel.host_channel import OutboxHostChannel
from codemie.service.codeminions.channel.owner import (
    ROUTER_POOL_HEADROOM,
    OwnerParams,
    OwnerSupervisor,
    _PollTask,
    capacity,
)
from codemie.service.codeminions.channel.poller import PollerDeps
from codemie.service.codeminions.channel.routing import EventRouter
from codemie.service.encryption.encryption_factory import EncryptionFactory
from tests.codemie.service.codeminions.channel.fake_host import TIMING, FakeRouter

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
PARAMS = OwnerParams(ttl_s=1.0, renew_s=0.2, period_s=0.1, max_sessions=40, router_pool_size=200)
POLLER = {"wait_s": 1, "idle_s": 0.01, "backoff_s": 0.01, "backoff_max_s": 0.05}
SLACK_S = 0.3  # scheduling and worker-thread latency on a loaded test runner
DEADLINE_S = 5.0
DB_NOW = datetime(2026, 12, 2, 12, 0, 0)


def grant_until(deadline: float) -> LeaseGrant:
    """A self-fence grant that runs out at the monotonic instant ``deadline``."""
    return LeaseGrant(until=DB_NOW + timedelta(seconds=deadline), db_now=DB_NOW, received_at=0.0)


def lease_of(session_id: str, epoch: int = 1, ttl: float = 5.0) -> OwnerLease:
    return OwnerLease(session_id, epoch, DB_NOW + timedelta(seconds=ttl), DB_NOW)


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
    engine = create_engine(
        f"sqlite:///{tmp_path / 'owner.db'}", connect_args={"check_same_thread": False, "timeout": 10}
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


class Hooks:
    async def setup_done(self, actor_name: str, ok: bool = True, result: str | None = None) -> None:
        pass

    async def checkpoint_done(self, actor_name: str, position: tuple[int, int] | None = None) -> None:
        pass

    async def session_stopped(self, actor_name: str, position: tuple[int, int] | None = None) -> None:
        pass


class Recorder:
    """Every request any owner sends, tagged with the owner and the monotonic time it was sent."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, object, float]] = []

    def polls(self, tag: str | None = None) -> list[tuple[str, str, object, float]]:
        return [c for c in self.calls if c[1] == "/v1/events" and (tag is None or c[0] == tag)]


class TaggedTransport:
    def __init__(self, router: FakeRouter, tag: str, recorder: Recorder) -> None:
        self._router, self._tag, self._recorder = router, tag, recorder
        self.timing = router.timing

    async def request(self, address, method, path, **kwargs):
        self._recorder.calls.append((self._tag, path, kwargs.get("params"), time.monotonic()))
        return await self._router.request(address, method, path, **kwargs)


class Leases(CodeMinionsLeaseRepository):
    """The lease repository with a stall switch (a stuck database) and a crash switch (no release on exit)."""

    def __init__(self, engine) -> None:
        super().__init__(engine=engine)
        self.stalled = False
        self.crashed = False
        self.renew_sent_ok: list[float] = []
        self._gate = threading.Event()

    def stall(self) -> None:
        self.stalled = True

    def unstall(self) -> None:
        self.stalled = False
        self._gate.set()

    def _wait(self) -> None:
        if self.stalled:
            self._gate.wait(DEADLINE_S)

    def claim(self, owner, limit, ttl, *, current):
        self._wait()
        return super().claim(owner, limit, ttl, current=current)

    def held(self, owner):
        self._wait()
        return super().held(owner)

    def renew(self, owner, session_ids, ttl):
        sent = time.monotonic()
        self._wait()
        renewed = super().renew(owner, session_ids, ttl)
        if not self.stalled:
            self.renew_sent_ok.append(sent)
        return renewed

    def release(self, owner, session_id):
        if not self.crashed:
            super().release(owner, session_id)


class World:
    """One claimed session in ``work``, its fake host and owners built over the shared database."""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.router = FakeRouter()
        self.recorder = Recorder()
        self.sessions = CodeMinionsSessionRepository(engine=engine)
        self.events = CodeMinionsEventRepository(engine=engine)
        self.owners: list[SimpleNamespace] = []
        self.sid, self.binding_id, self.host = self.add_session("cm-actor-1")

    def add_session(self, actor: str):
        token = tokens.new_token()
        with Session(self.engine) as db:
            session = CodeMinionsSession(user_id="u", task="t", state=SessionState.WORK, phase="work", size="standard")
            db.add(session)
            db.flush()
            binding = CodeMinionsBinding(
                session_id=session.id,
                actor_name=actor,
                token_enc=tokens.seal(token),
                bound_session_id=session.id,
                claimed_at=utcnow(),
            )
            db.add(binding)
            db.commit()
            sid, binding_id = session.id, binding.id
        host = self.router.add(actor, sid, long_poll_s=0.2)
        host.claim(token)
        return sid, binding_id, host

    def owner(self, host_name: str, params: OwnerParams = PARAMS) -> SimpleNamespace:
        tag = f"{host_name}#{len(self.owners)}"
        client = ChannelClient(TaggedTransport(self.router, tag, self.recorder))
        deps = PollerDeps(
            client=client,
            address_of=self.router.address_of,
            router=EventRouter(Hooks(), self.events, self.sessions, engine=self.engine),
            hello=HelloRunner(client, self.router.address_of, self.sessions, self.events, engine=self.engine),
            channel=OutboxHostChannel(client, self.router.address_of, engine=self.engine),
            sessions=self.sessions,
            events=self.events,
        )
        leases = Leases(self.engine)
        supervisor = OwnerSupervisor(
            deps, lease_repo=leases, renew_lease_repo=leases, params=params, poller_options=POLLER, host_name=host_name
        )
        owner = SimpleNamespace(tag=tag, leases=leases, sup=supervisor)
        self.owners.append(owner)
        return owner

    def lease_owner(self, sid: str) -> str | None:
        """The owner of the session's live lease (a released one stays as an expired row)."""
        with Session(self.engine) as db:
            return db.exec(
                select(CodeMinionsOwnerLease.owner_id).where(
                    CodeMinionsOwnerLease.session_id == sid, CodeMinionsOwnerLease.expires_at >= utcnow()
                )
            ).first()

    def set_state(self, sid: str, state: str) -> None:
        with Session(self.engine) as db:
            db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == sid).values(state=state))
            db.commit()

    async def close(self) -> None:
        for owner in self.owners:
            owner.leases.unstall()
            await owner.sup.stop()


@pytest_asyncio.fixture
async def world(engine):
    world = World(engine)
    yield world
    await world.close()


async def _until(predicate, deadline: float = DEADLINE_S) -> None:
    async with asyncio.timeout(deadline):
        while not predicate():
            await asyncio.sleep(0.005)


# --- AC3 -------------------------------------------------------------------------------------------------------------


async def test_two_owners_one_holder_and_takeover_within_ttl_plus_period(world):
    a, b = world.owner("pod-a"), world.owner("pod-b")
    await a.sup.start()
    await b.sup.start()
    await _until(lambda: world.recorder.polls())
    await asyncio.sleep(4 * PARAMS.renew_s)  # several renews and supervisor passes

    # Only one owner holds the lease and polls.
    holders = [o for o in (a, b) if o.sup.polling()]
    assert len(holders) == 1
    holder, other = holders[0], (b if holders[0] is a else a)
    assert holder.sup.polling() == {world.sid}
    assert world.lease_owner(world.sid) == holder.sup.owner_id
    assert {c[0] for c in world.recorder.polls()} == {holder.tag}

    world.host.emit("agent.message")
    await _until(lambda: world.events.position(world.sid).acked_seq == 1)

    # The holder dies: no renew, no release.
    holder.leases.crashed = True
    killed_at = time.monotonic()
    await holder.sup.stop()

    # A restarted owner under the same host name holds none of its predecessor's leases.
    restarted = world.owner(holder.sup.host_name)
    await restarted.sup.start()
    await asyncio.sleep(2 * PARAMS.period_s)
    assert restarted.sup.owner_id != holder.sup.owner_id
    assert restarted.sup.owner_id.startswith(holder.sup.host_name)
    assert restarted.sup.polling() == set()
    await restarted.sup.stop()

    # The other owner takes over within TTL plus one period and resumes from stored_seq.
    await _until(lambda: world.recorder.polls(other.tag))
    first_poll = world.recorder.polls(other.tag)[0]
    assert first_poll[3] - killed_at <= PARAMS.ttl_s + PARAMS.period_s + SLACK_S
    assert first_poll[2]["after"] == 1
    assert world.lease_owner(world.sid) == other.sup.owner_id

    # A holder whose renew stalls stops polling at its last renew send + TTL - renew period.
    await asyncio.sleep(3 * PARAMS.renew_s)
    other.leases.stall()
    await _until(lambda: not other.sup.polling())
    stopped_at = time.monotonic()
    elapsed = stopped_at - other.leases.renew_sent_ok[-1]
    fence = PARAMS.ttl_s - PARAMS.renew_s
    assert fence - 0.05 <= elapsed <= fence + SLACK_S


async def test_session_resumed_from_suspended_is_polled_again(world):
    owner = world.owner("pod-a")
    await owner.sup.start()
    await _until(lambda: owner.sup.polling() == {world.sid})

    world.set_state(world.sid, SessionState.SUSPENDED)
    await _until(lambda: owner.sup.polling() == set() and world.lease_owner(world.sid) is None)
    polls = len(world.recorder.polls())

    world.set_state(world.sid, SessionState.WORK)
    await _until(lambda: len(world.recorder.polls()) > polls)
    assert owner.sup.polling() == {world.sid}


async def test_hello_due_is_sent_by_the_owner_within_one_period(world):
    owner = world.owner("pod-a")
    world.host.long_poll_s = 5  # the poll task sits in a long poll; only a wake starts a new cycle
    await owner.sup.start()
    await _until(lambda: world.recorder.polls())
    hellos = len(world.host.calls_of("hello"))

    asked_at = time.monotonic()
    world.sessions.mark_hello_due(world.binding_id)  # e.g. from a non-owner pod
    await _until(lambda: len(world.host.calls_of("hello")) > hellos)
    assert time.monotonic() - asked_at <= PARAMS.period_s + SLACK_S


async def test_a_lease_taken_by_another_owner_stops_the_poll_task(world):
    owner = world.owner("pod-a", dataclasses.replace(PARAMS, ttl_s=30.0))
    await owner.sup.start()
    await _until(lambda: owner.sup.polling() == {world.sid})

    with Session(world.engine) as db:
        db.exec(
            update(CodeMinionsOwnerLease)
            .where(CodeMinionsOwnerLease.session_id == world.sid)
            .values(owner_id="someone-else", expires_at=utcnow() + timedelta(seconds=60))
        )
        db.commit()
    await _until(lambda: owner.sup.polling() == set(), deadline=DEADLINE_S)
    assert world.lease_owner(world.sid) == "someone-else"


async def test_a_passed_deadline_cancels_a_poll_task_stuck_mid_cycle():
    now = 100.0
    supervisor = OwnerSupervisor(None, lease_repo=None, renew_lease_repo=None, params=PARAMS, clock=lambda: now)
    stuck = asyncio.create_task(asyncio.sleep(60))  # a cycle blocked in a send when the fence passes
    stopped: list[bool] = []
    supervisor._tasks["s-1"] = _PollTask(SimpleNamespace(stop=lambda: stopped.append(True)), stuck)
    supervisor._grants["s-1"] = grant_until(now - 1)

    supervisor._fence_expired()
    await asyncio.wait({stuck}, timeout=DEADLINE_S)

    assert stuck.cancelled()
    assert stopped == [True]
    assert supervisor.polling() == set()


async def test_stop_ends_the_poll_tasks_and_releases_the_leases(world):
    owner = world.owner("pod-a")
    await owner.sup.start()
    await _until(lambda: owner.sup.polling() == {world.sid})

    await owner.sup.stop()
    assert owner.sup.polling() == set()
    assert world.lease_owner(world.sid) is None


async def test_capacity_is_clamped_to_the_router_pool_minus_headroom(monkeypatch):
    warning = MagicMock()
    monkeypatch.setattr(owner_module.logger, "warning", warning)

    assert capacity(40, 200) == 40
    warning.assert_not_called()
    assert capacity(190, 200) == 200 - ROUTER_POOL_HEADROOM
    warning.assert_called_once()
    assert capacity(5, ROUTER_POOL_HEADROOM) == 1


async def test_capacity_uses_the_pool_size_of_the_clients_transport(monkeypatch):
    monkeypatch.setattr(owner_module.config, "CODEMINIONS_OWNER_MAX_SESSIONS", 40)
    router = FakeRouter()
    router.timing = dataclasses.replace(TIMING, pool_size=60)
    deps = SimpleNamespace(client=router.client(), sessions=SimpleNamespace(open_bindings=list))
    leases = FakeLeases()
    supervisor = OwnerSupervisor(deps, lease_repo=leases, renew_lease_repo=leases, host_name="pod-a")

    await supervisor.start()
    try:
        assert supervisor._limit == capacity(40, 60) == 60 - ROUTER_POOL_HEADROOM
    finally:
        await supervisor.stop()


async def test_owner_at_capacity_warns_when_pollable_sessions_have_no_owner(world, monkeypatch):
    warning = MagicMock()
    monkeypatch.setattr(owner_module.logger, "warning", warning)
    world.add_session("cm-actor-2")
    owner = world.owner("pod-a", params=PARAMS.__class__(**{**PARAMS.__dict__, "max_sessions": 1}))
    await owner.sup.start()
    await _until(lambda: len(owner.sup.polling()) == 1)
    await _until(lambda: any("without an owner" in str(c.args[0]) for c in warning.call_args_list))


async def test_owner_warns_capacity_when_unowned_remain(world, monkeypatch):
    warning = MagicMock()
    monkeypatch.setattr(owner_module.logger, "warning", warning)
    world.add_session("cm-actor-2")
    owner = world.owner("pod-a", params=PARAMS.__class__(**{**PARAMS.__dict__, "max_sessions": 1}))
    await owner.sup.start()
    await _until(lambda: len(owner.sup.polling()) == 1)
    await _until(lambda: any("without an owner" in str(c.args[0]) for c in warning.call_args_list))

    calls = [c for c in warning.call_args_list if "without an owner" in str(c.args[0])]
    assert calls
    msg = str(calls[-1].args[0])
    extra = calls[-1].kwargs.get("extra", {})
    assert "unowned=1" in msg
    assert "held=1" in msg
    assert "capacity=1" in msg
    assert extra["alert"] == "codeminions_owner_capacity"
    assert extra["unowned"] == 1
    assert extra["held"] == 1
    assert extra["capacity"] == 1
    assert extra["owner"] == owner.sup.owner_id


async def test_a_session_at_a_newer_contract_version_is_left_unclaimed_across_passes(engine, contract_versions):
    contract_versions(current=2, versions=[2])  # this build speaks 2; a newer build wrote 3
    world = World(engine)
    try:
        newer, newer_binding, _ = world.add_session("cm-actor-newer")
        with Session(engine) as db:
            db.exec(update(CodeMinionsBinding).where(CodeMinionsBinding.id == newer_binding).values(contract_version=3))
            db.commit()
        owner = world.owner("pod-a")
        await owner.sup.start()
        await _until(lambda: owner.sup.polling() == {world.sid})
        await asyncio.sleep(3 * PARAMS.period_s)  # more supervisor passes

        assert owner.sup.polling() == {world.sid}
        assert world.lease_owner(newer) is None
        assert owner.leases.free_count(current=2) == 0
    finally:
        await world.close()


async def test_renew_engine_never_waits_longer_than_the_renew_period(monkeypatch):
    monkeypatch.setattr(owner_module.config, "PG_URL", "postgresql://user@localhost/db")
    monkeypatch.setattr(owner_module.config, "PG_IAM_AUTH_PROVIDER", None, raising=False)
    engine = owner_module.renew_engine(5)
    try:
        assert engine.pool.timeout() == 5
        assert engine.pool.size() == 1
    finally:
        engine.dispose()


async def test_the_poll_task_fence_is_a_view_of_the_owner_deadlines(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    created: list[dict] = []

    class FakePoller:
        def __init__(self, session_id, deps, **kwargs):
            created.append(kwargs)

        async def run(self) -> None:
            return None

    monkeypatch.setattr(owner_module, "SessionPoller", FakePoller)
    supervisor = OwnerSupervisor(
        None, lease_repo=MagicMock(), renew_lease_repo=None, params=PARAMS, clock=lambda: clock.now
    )
    supervisor._owner_id = "pod-a-1"
    supervisor._grants["s-1"] = grant_until(110.0)
    supervisor._start_poller("s-1")
    await asyncio.gather(*(entry.task for entry in supervisor._tasks.values()))
    may_send = created[0]["may_send"]

    assert may_send() is True
    supervisor._grants["s-1"] = grant_until(
        120.0
    )  # a renew moved the deadline: the predicate sees it, it holds no copy
    clock.now = 115.0
    assert may_send() is True
    clock.now = 120.0  # the deadline itself: _fence_expired treats it as passed, so does the fence
    assert may_send() is False
    supervisor._tasks.clear()
    supervisor._fence_expired()
    assert "s-1" not in supervisor._grants
    clock.now = 100.0
    assert may_send() is False  # no entry (expired, lost or the owner stopped): no send


async def test_the_poll_task_writes_as_the_owner_at_the_current_epoch(monkeypatch):
    created: list[dict] = []

    class FakePoller:
        def __init__(self, session_id, deps, **kwargs):
            created.append(kwargs)

        async def run(self) -> None:
            return None

    class ClaimingLeases:
        def __init__(self) -> None:
            self.epoch = 1

        def claim(self, owner, limit, ttl, *, current):
            return [lease_of("s-1", self.epoch)]

        def release(self, owner, session_id):
            pass

    monkeypatch.setattr(owner_module, "SessionPoller", FakePoller)
    monkeypatch.setattr(owner_module.contract_module, "current", lambda: 2)
    leases = ClaimingLeases()
    supervisor = OwnerSupervisor(None, lease_repo=leases, renew_lease_repo=None, params=PARAMS)
    supervisor._owner_id = "pod-a-1"

    await supervisor._claim(1)
    token = created[0]["owner"]
    assert (token.session_id, token.owner_id, token.epoch()) == ("s-1", "pod-a-1", 1)

    leases.epoch = 2  # this owner re-acquired its own expired lease: the running task's token sees the new epoch
    await supervisor._claim(1)
    assert token.epoch() == 2
    supervisor._apply_renewal(
        owner_module._Renewal(0.0, ["s-1"], asyncio.get_running_loop().create_future()), {"s-1": lease_of("s-1", 1)}
    )
    assert token.epoch() == 2  # a renew answered from before the re-claim never moves the epoch back

    supervisor._drop("s-1")
    assert token.epoch() is None  # a dropped lease: no epoch, so no commit passes the fence


async def test_a_refused_write_at_the_current_epoch_drops_the_lease_and_cancels_the_task():
    supervisor = OwnerSupervisor(None, lease_repo=None, renew_lease_repo=None, params=PARAMS)
    supervisor._owner_id = "pod-a-1"
    supervisor._loop = asyncio.get_running_loop()
    stuck = asyncio.create_task(asyncio.sleep(60))
    stopped: list[bool] = []
    supervisor._tasks["s-1"] = _PollTask(SimpleNamespace(stop=lambda: stopped.append(True)), stuck)
    supervisor._grants["s-1"] = grant_until(time.monotonic() + 60)
    supervisor._epochs["s-1"] = 5
    token = supervisor._token_of("s-1")

    await asyncio.to_thread(token.on_lost, 4)  # refused at an epoch this owner already moved past: ignored
    await asyncio.sleep(0)
    assert supervisor.polling() == {"s-1"}

    await asyncio.to_thread(token.on_lost, 5)  # from a worker thread, at the current epoch: the lease is lost
    await asyncio.wait({stuck}, timeout=DEADLINE_S)
    assert stuck.cancelled()
    assert stopped == [True]
    assert "s-1" not in supervisor._grants
    assert "s-1" not in supervisor._epochs


# --- AR-8: the renew runs on the owner's one-thread executor ---------------------------------------------------------

RENEW_THREAD = "codeminions-renew"
UNIT_PARAMS = OwnerParams(ttl_s=5.0, renew_s=0.2, period_s=0.1, max_sessions=40, router_pool_size=200)


class FakeLeases:
    """Lease repositories without a database: ``renew`` records the thread it ran on and can be blocked."""

    def __init__(self) -> None:
        self.renew_threads: list[str] = []
        self.renew_gate = threading.Event()
        self.renew_gate.set()
        self.release_gate = threading.Event()
        self.release_gate.set()

    def held(self, owner):
        return []

    def claim(self, owner, limit, ttl, *, current):
        return []

    def free_count(self, *, current):
        return 0

    def renew(self, owner, session_ids, ttl):
        self.renew_threads.append(threading.current_thread().name)
        self.renew_gate.wait(DEADLINE_S)
        return [lease_of(session_id) for session_id in session_ids]

    def release(self, owner, session_id):
        self.release_gate.wait(DEADLINE_S)

    def unblock(self) -> None:
        self.renew_gate.set()
        self.release_gate.set()


class RunningPoller:
    """A poll task that runs until stopped."""

    def __init__(self) -> None:
        self._stopped = asyncio.Event()

    def stop(self) -> None:
        self._stopped.set()

    def wake(self) -> None:
        pass

    async def run(self) -> None:
        await self._stopped.wait()


def _unit_owner(leases: FakeLeases) -> OwnerSupervisor:
    deps = SimpleNamespace(sessions=SimpleNamespace(open_bindings=list))
    return OwnerSupervisor(deps, lease_repo=leases, renew_lease_repo=leases, params=UNIT_PARAMS, host_name="pod-a")


def _add_poll_tasks(supervisor: OwnerSupervisor, count: int = 2) -> None:
    for n in range(count):
        poller = RunningPoller()
        supervisor._tasks[f"s-{n}"] = _PollTask(poller, asyncio.create_task(poller.run()))
        supervisor._grants[f"s-{n}"] = grant_until(time.monotonic() + UNIT_PARAMS.fence_s)


async def test_a_renew_completes_while_the_default_executor_is_saturated_and_a_release_is_blocked():
    leases = FakeLeases()
    leases.release_gate.clear()  # a release waiting on the application pool
    blocker = threading.Event()
    loop = asyncio.get_running_loop()
    loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=2))
    supervisor = _unit_owner(leases)
    try:
        saturating = [
            asyncio.ensure_future(asyncio.to_thread(leases.release, "pod-a-0", "s-0")),
            asyncio.ensure_future(asyncio.to_thread(blocker.wait, DEADLINE_S)),
        ]
        _add_poll_tasks(supervisor)
        await supervisor.start()
        await _until(lambda: leases.renew_threads, deadline=4 * UNIT_PARAMS.renew_s)
        assert all(name.startswith(RENEW_THREAD) for name in leases.renew_threads)
    finally:
        leases.unblock()
        blocker.set()
        await asyncio.gather(*saturating, return_exceptions=True)
        await supervisor.stop()


async def test_stop_is_not_delayed_by_a_blocked_renew_thread():
    leases = FakeLeases()
    leases.renew_gate.clear()
    supervisor = _unit_owner(leases)
    try:
        _add_poll_tasks(supervisor)
        await supervisor.start()
        await _until(lambda: leases.renew_threads)

        started = time.monotonic()
        await supervisor.stop()
        assert time.monotonic() - started <= 2 * UNIT_PARAMS.renew_s
        assert supervisor.polling() == set()
    finally:
        leases.unblock()


async def test_start_after_stop_renews_again_on_a_fresh_executor():
    leases = FakeLeases()
    supervisor = _unit_owner(leases)
    try:
        _add_poll_tasks(supervisor)
        await supervisor.start()
        await _until(lambda: leases.renew_threads)
        first_owner = supervisor.owner_id
        await supervisor.stop()

        leases.renew_threads.clear()
        _add_poll_tasks(supervisor)
        await supervisor.start()
        await _until(lambda: leases.renew_threads)
        assert supervisor.owner_id != first_owner
        assert all(name.startswith(RENEW_THREAD) for name in leases.renew_threads)
    finally:
        leases.unblock()
        await supervisor.stop()


async def test_the_renew_engine_checkout_never_runs_on_the_loop(world, loop_guard):
    owner = world.owner("pod-a")
    renew_threads: list[str] = []
    renew = owner.leases.renew

    def recording_renew(owner_id, session_ids, ttl):
        renew_threads.append(threading.current_thread().name)
        return renew(owner_id, session_ids, ttl)

    owner.leases.renew = recording_renew
    await owner.sup.start()
    await _until(lambda: owner.leases.renew_sent_ok)

    assert renew_threads and all(name.startswith(RENEW_THREAD) for name in renew_threads)
    assert loop_guard.hits == []
