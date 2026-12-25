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

"""Delivery of outbox rows through the real host channel against the fake host (spec "Outbox", AC7, AC14)."""

from __future__ import annotations

import asyncio
import base64
from datetime import timedelta
from uuid import UUID

import pytest
from sqlmodel import Session, SQLModel, select, update

from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    EventOrigin,
    OutboxState,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    SnapshotStep,
    utcnow,
)
from codemie.service.codeminions.channel import tokens
from codemie.service.codeminions.channel.errors import Fenced, HostMoved, HostUnavailable, MessageTooLarge
from codemie.service.codeminions.channel.host_channel import OutboxHostChannel, _Outgoing, port_address
from codemie.service.codeminions.channel.outbox import (
    AGENT_KIND,
    CHECKPOINT_KIND,
    STOP_KIND,
    agent_message_id,
    control_message_id,
    host_holds_agent,
)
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
    CodeMinionsOwnerLease.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsSessionEvent.__table__,  # read after an accepted reset or start row
]
ACTOR = "cm-actor-1"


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


class World:
    """One claimed session in ``work`` with an open binding, its channel position and its fake host."""

    def __init__(self, engine, router):
        self.engine = engine
        token = tokens.new_token()
        with Session(engine) as db:
            session = CodeMinionsSession(
                user_id="u", task="t", state=SessionState.WORK, phase=SessionPhase.WORK, size="standard"
            )
            db.add(session)
            db.flush()
            binding = CodeMinionsBinding(
                session_id=session.id,
                actor_name=ACTOR,
                token_enc=tokens.seal(token),
                bound_session_id=session.id,
                claimed_at=utcnow(),
            )
            db.add(binding)
            db.commit()
            self.sid, self.binding_id = session.id, binding.id
        self.host = router.add(ACTOR, self.sid)
        self.host.claim(token)
        with Session(engine) as db:
            db.add(
                CodeMinionsChannelPosition(
                    session_id=self.sid, generation=1, stream=self.host.stream, stored_seq=0, acked_seq=0
                )
            )
            db.commit()
        self.channel = OutboxHostChannel(router.client(), router.address_of, engine=engine)

    def add(self, message_id: str, kind: str = "session.message", snapshot_id: str | None = None) -> None:
        with Session(self.engine) as db:
            payload = {"content": [{"type": "text", "text": message_id}], "options": {}}
            assert outbox_repo.insert_message(db, self.sid, message_id, kind, payload, snapshot_id)
            db.commit()

    def states(self) -> dict[str, str]:
        with Session(self.engine) as db:
            rows = outbox_repo.pending_in_order(db, self.sid, states=list(OutboxState))
            return {r.message_id: r.state for r in rows}

    def update_session(self, **values) -> None:
        with Session(self.engine) as db:
            row = db.get(CodeMinionsSession, self.sid)
            for key, value in values.items():
                setattr(row, key, value)
            db.add(row)
            db.commit()

    def update_binding(self, **values) -> None:
        with Session(self.engine) as db:
            row = db.get(CodeMinionsBinding, self.binding_id)
            for key, value in values.items():
                setattr(row, key, value)
            db.add(row)
            db.commit()

    def snapshot(self, state: str = SnapshotRowState.TAKING) -> str:
        with Session(self.engine) as db:
            row = CodeMinionsSessionSnapshot(
                session_id=self.sid, tag_name=f"tag-{utcnow().timestamp()}-{state}", reason=SnapshotReason.SUSPEND
            )
            row.state = state
            db.add(row)
            db.commit()
            return row.id

    @property
    def uid(self) -> UUID:
        return UUID(self.sid)


@pytest.fixture
def world(engine, router):
    return World(engine, router)


async def test_refused_row_is_terminal_and_later_rows_still_go(world):
    world.add("m-1")
    world.add("m-2")
    world.host.script("messages", 400, failure("invalid_request", detail="refused by host"))

    result = await world.channel.deliver(world.uid)

    assert world.states() == {"m-1": OutboxState.REFUSED, "m-2": OutboxState.ACCEPTED}
    assert [m["message_id"] for m in world.host.received] == ["m-2"]
    assert result.error is None
    assert result.refused == ("m-1",) and result.accepted == ("m-2",)


async def test_concurrent_deliveries_of_one_session_send_each_row_once(world):
    world.add("m-1")
    world.add("m-2")

    await asyncio.gather(world.channel.deliver(world.uid), world.channel.deliver(world.uid))

    assert [c.body["message_id"] for c in world.host.calls_of("messages")] == ["m-1", "m-2"]
    assert world.states() == {"m-1": OutboxState.ACCEPTED, "m-2": OutboxState.ACCEPTED}


@pytest.mark.parametrize("status", [403, 404, 422])
async def test_other_host_4xx_refuses_the_row_and_later_rows_still_go(world, status):
    world.add("m-1")
    world.add("m-2")
    world.host.script("messages", status)

    result = await world.channel.deliver(world.uid)

    assert world.states() == {"m-1": OutboxState.REFUSED, "m-2": OutboxState.ACCEPTED}
    assert result.error is None and result.refused == ("m-1",)


async def test_send_names_the_row_it_wrote_even_when_this_pass_sent_nothing(world):
    """The wake: the host has not said hello, so nothing is sent now and a later pass delivers the row. The caller
    waits for answers naming this id, so the result must carry it (the accepted list is empty)."""
    world.update_binding(hello_due=True)

    result = await world.channel.send(world.uid, "session.workspace.snapshot", {})

    assert result.accepted == () and result.message_id is not None
    assert world.states() == {result.message_id: "pending"}
    world.update_binding(hello_due=False)
    later = await world.channel.deliver(world.uid)
    assert later.accepted == (result.message_id,)


async def test_send_writes_the_row_and_delivers_it(world):
    await world.channel.send(world.uid, "session.message", {"content": [{"type": "text", "text": "hi"}], "options": {}})

    (row_state,) = world.states().values()
    assert row_state == OutboxState.ACCEPTED
    assert world.host.received_kinds() == ["session.message"]
    assert world.host.received[0]["stream"] == world.host.stream


async def test_send_refuses_an_oversized_message_before_writing_a_row(world):
    with pytest.raises(MessageTooLarge):
        await world.channel.send(
            world.uid, "session.message", {"content": [{"type": "text", "text": "x" * 2_000_000}], "options": {}}
        )

    assert world.states() == {}
    assert world.host.calls == []


async def test_older_undeliverable_row_does_not_hold_back_the_markers_control_row(world):
    world.add("free")  # no snapshot: waits while a marker is set
    snapshot_id = world.snapshot()
    world.update_session(
        snapshot_in_progress=snapshot_id,
        snapshot_step=SnapshotStep.HOST,
        step_since=utcnow(),
        step_kind=CHECKPOINT_KIND,
        step_message_id="control",
    )
    world.add("control", kind="session.checkpoint", snapshot_id=snapshot_id)

    result = await world.channel.deliver(world.uid)

    assert world.states() == {"free": OutboxState.PENDING, "control": OutboxState.ACCEPTED}
    assert world.host.received_kinds() == ["session.checkpoint"]
    assert result.accepted == ("control",)


async def test_rows_of_an_ended_snapshot_and_a_foreign_agent_row_turn_lost(world):
    ended = world.snapshot(state=SnapshotRowState.READY)
    world.add("old-control", kind="session.stop", snapshot_id=ended)
    world.add("old-agent", kind=AGENT_KIND)
    world.add(agent_message_id(world.binding_id), kind=AGENT_KIND)

    result = await world.channel.deliver(world.uid)

    assert world.states() == {
        "old-control": OutboxState.LOST,
        "old-agent": OutboxState.LOST,
        agent_message_id(world.binding_id): OutboxState.ACCEPTED,
    }
    assert world.host.received_kinds() == [AGENT_KIND]
    assert set(result.lost) == {"old-control", "old-agent"}


async def test_the_agent_row_of_the_current_epoch_reaches_the_host_and_the_one_of_epoch_zero_is_lost(world):
    world.update_session(reset_epoch=2)
    world.add(agent_message_id(world.binding_id, 0), kind=AGENT_KIND)
    world.add(agent_message_id(world.binding_id, 2), kind=AGENT_KIND)

    await world.channel.deliver(world.uid)

    assert world.states() == {
        agent_message_id(world.binding_id, 0): OutboxState.LOST,
        agent_message_id(world.binding_id, 2): OutboxState.ACCEPTED,
    }
    assert world.host.received_kinds() == [AGENT_KIND]


async def test_fenced_answer_keeps_the_row_pending_and_is_returned(world):
    world.add("m-1")
    world.add("m-2")
    world.host.fenced = True

    result = await world.channel.deliver(world.uid)

    assert isinstance(result.error, Fenced)
    assert result.held == "m-1"
    assert world.states() == {"m-1": OutboxState.PENDING, "m-2": OutboxState.PENDING}


@pytest.mark.parametrize(
    "arrange",
    [
        pytest.param(lambda host: host.script("messages", 401), id="unauthorized"),
        pytest.param(lambda host: host.restart(), id="stream-mismatch"),
        pytest.param(lambda host: host.script_error("messages", HostUnavailable("down")), id="unavailable"),
    ],
)
async def test_non_terminal_errors_leave_the_row_pending(world, arrange):
    world.add("m-1")
    arrange(world.host)

    result = await world.channel.deliver(world.uid)

    assert result.error is not None
    assert world.states() == {"m-1": OutboxState.PENDING}


async def test_a_moved_host_is_returned_as_host_moved(world):
    world.add("m-1")
    world.host.restart()

    result = await world.channel.deliver(world.uid)

    assert isinstance(result.error, HostMoved)


async def test_nothing_is_sent_while_hello_is_due_or_unclaimed(world):
    world.add("m-1")
    await world.channel.hello(world.uid)

    result = await world.channel.deliver(world.uid)

    assert result.accepted == () and world.host.calls == []
    assert world.states() == {"m-1": OutboxState.PENDING}
    with Session(world.engine) as db:
        assert db.get(CodeMinionsBinding, world.binding_id).hello_due is True


async def test_send_unrecorded_sends_without_a_row(world):
    await world.channel.send_unrecorded(world.uid, "session.stop", {})

    assert world.states() == {}
    assert world.host.received_kinds() == ["session.stop"]


async def test_send_unrecorded_swallows_host_errors(world):
    world.host.script_error("messages", HostUnavailable("down"))

    await world.channel.send_unrecorded(world.uid, "session.stop", {})

    assert world.states() == {}


async def test_port_address_addresses_the_bindings_actor_by_name_and_uid():
    calls = []

    class Port:
        def channel_address(self, name, uid=None):
            calls.append((name, uid))
            return FakeRouter.address(name)

    binding = CodeMinionsBinding(session_id="s", actor_name=ACTOR, actor_uid="uid-1")

    assert port_address(Port())(binding) == FakeRouter.address(ACTOR)
    assert calls == [(ACTOR, "uid-1")]  # plain name and uid: no Actor value is built


async def test_control_row_whose_snapshot_row_was_deleted_is_lost_not_sent(world):
    snapshot_id = world.snapshot(SnapshotRowState.READY)
    world.add("ctl", kind="session.checkpoint", snapshot_id=snapshot_id)
    with Session(world.engine) as db:
        db.delete(db.get(CodeMinionsSessionSnapshot, snapshot_id))
        db.commit()
    with Session(world.engine) as db:
        assert db.exec(select(CodeMinionsOutboxMessage.snapshot_id)).one() is None  # ON DELETE SET NULL

    result = await world.channel.deliver(world.uid)

    assert world.states() == {"ctl": OutboxState.LOST}
    assert result.lost == ("ctl",)
    assert world.host.received == []


@pytest.mark.parametrize(("kind", "restarted"), [(STOP_KIND, True), (CHECKPOINT_KIND, False)])
async def test_sending_the_step_message_restarts_the_clock_of_a_clock_from_send_kind(world, kind, restarted):
    """The session.stop step's deadline counts from when session.stop is sent; a checkpoint send (the pre-stop
    snapshot, counted from the work -> stopping write) leaves its step clock alone."""
    snapshot_id = world.snapshot()
    owned = snapshot_id if kind == CHECKPOINT_KIND else None  # the session.stop step has no marker and no row
    before = utcnow() - timedelta(minutes=5)
    world.update_session(
        state=SessionState.STOPPING,
        snapshot_in_progress=owned,
        snapshot_step=SnapshotStep.HOST,
        step_since=before,
        step_kind=kind,
        step_message_id=control_message_id(snapshot_id),
    )
    world.add(control_message_id(snapshot_id), kind=kind, snapshot_id=owned)

    result = await world.channel.deliver(world.uid)

    assert result.accepted == (control_message_id(snapshot_id),)
    with Session(world.engine) as db:
        step_since = db.get(CodeMinionsSession, world.sid).step_since
    assert (step_since > before) is restarted


@pytest.mark.parametrize(
    ("kind", "message_id", "restarted"),
    [
        pytest.param(STOP_KIND, "stop-1", True, id="the-step-message"),
        pytest.param(STOP_KIND, "stop-0", False, id="another-stop-row"),
        pytest.param(AGENT_KIND, "agent-1", False, id="an-agent-row"),
    ],
)
async def test_an_accepted_row_restarts_the_clock_only_for_the_live_step_message(world, kind, message_id, restarted):
    """The clock restarts on ACCEPTED only for the session's ``step_message_id`` of a ``clock_from_send`` kind; a
    kind outside the step traits (an agent row) is recorded without error and restarts nothing."""
    before = utcnow() - timedelta(minutes=5)
    world.update_session(
        state=SessionState.STOPPING,
        snapshot_step=SnapshotStep.HOST,
        step_since=before,
        step_kind=STOP_KIND,
        step_message_id="stop-1",
    )
    world.add(message_id, kind=kind)
    with Session(world.engine) as db:
        (row,) = outbox_repo.pending_in_order(db, world.sid)
        outgoing = _Outgoing(row.ordinal, row.message_id, row.kind, row.payload, row.snapshot_id)
        version = db.get(CodeMinionsSession, world.sid).version

    world.channel._set_state(world.sid, outgoing, OutboxState.ACCEPTED)

    assert world.states() == {message_id: OutboxState.ACCEPTED}
    with Session(world.engine) as db:
        stored = db.get(CodeMinionsSession, world.sid)
    assert (stored.step_since > before) is restarted
    assert stored.version == version + (1 if restarted else 0)


def _between_reads(monkeypatch, position: str, write) -> None:
    """Run ``write`` once inside ``_next_step``: just before or just after it reads the pending rows. Whatever order
    the session and the rows are read in, one of the two positions falls between the two reads."""
    real = outbox_repo.pending_in_order
    fired: list[bool] = []

    def wrapped(db, sid, *args, **kwargs):
        if not fired and position == "before-rows":
            fired.append(True)
            write(db)
        rows = real(db, sid, *args, **kwargs)
        if not fired and position == "after-rows":
            fired.append(True)
            write(db)
        return rows

    monkeypatch.setattr(outbox_repo, "pending_in_order", wrapped)


@pytest.mark.parametrize("position", ["before-rows", "after-rows"])
async def test_a_step_begun_between_the_reads_leaves_its_control_row_held_then_sent(world, monkeypatch, position):
    """AR-3: a step begun (here the snapshot-less stop step) between ``_next_step``'s reads of the rows and of the
    session never loses its control row: the session read taken after the rows shows it as the step's message."""
    world.update_session(state=SessionState.STOPPING)

    def begin_stop_step(db):
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == world.sid)
            .values(step_kind=STOP_KIND, step_message_id="stop-1", snapshot_step=SnapshotStep.HOST, step_since=utcnow())
            .execution_options(synchronize_session=False)
        )
        assert outbox_repo.insert_message(db, world.sid, "stop-1", STOP_KIND, {}, None)

    _between_reads(monkeypatch, position, begin_stop_step)

    first = await world.channel.deliver(world.uid)

    assert first.lost == ()
    assert world.states()["stop-1"] in (OutboxState.PENDING, OutboxState.ACCEPTED)
    await world.channel.deliver(world.uid)
    assert world.states() == {"stop-1": OutboxState.ACCEPTED}
    assert world.host.received_kinds() == [STOP_KIND]


async def test_a_session_that_owes_nothing_is_still_decided_under_the_session_lock(world, monkeypatch):
    """CR-001: a Clear committing after the first read must be seen, so the lock is taken whatever ``reset_owed`` is."""
    world.add("m-1")
    locked: list[bool] = []
    real_refresh = Session.refresh

    def refresh(self, instance, *args, **kwargs):
        locked.append(bool(kwargs.get("with_for_update")))
        return real_refresh(self, instance, *args, **kwargs)

    monkeypatch.setattr(Session, "refresh", refresh)

    await world.channel.deliver(world.uid)

    assert world.states() == {"m-1": OutboxState.ACCEPTED}
    assert any(locked)


async def test_a_session_that_owes_a_reset_is_decided_under_the_session_lock(world, monkeypatch):
    world.update_session(reset_epoch=1, reset_owed="reset")
    world.add("m-1")
    locked: list[bool] = []
    real_refresh = Session.refresh

    def refresh(self, instance, *args, **kwargs):
        locked.append(bool(kwargs.get("with_for_update")))
        return real_refresh(self, instance, *args, **kwargs)

    monkeypatch.setattr(Session, "refresh", refresh)

    await world.channel.deliver(world.uid)

    assert any(locked)


def _state_event(world, ordinal: int, state: str, generation: int = 1) -> None:
    with Session(world.engine) as db:
        db.add(
            CodeMinionsSessionEvent(
                session_id=world.sid,
                origin=EventOrigin.HOST,
                time=utcnow(),
                source="agent",
                kind="agent.state",
                ordinal=ordinal,
                seq=ordinal,
                generation=generation,
                payload={"state": state, "turn": "t"},
            )
        )
        db.commit()


def _holds(world) -> bool:
    with Session(world.engine) as db:
        return host_holds_agent(db, db.get(CodeMinionsSession, world.sid))


def test_host_holds_agent_is_true_for_the_newest_agent_state_in_work(world):
    _state_event(world, 1, "idle")
    _state_event(world, 2, "work")

    assert _holds(world) is True


def test_host_holds_agent_is_false_without_an_agent_state_event(world):
    assert _holds(world) is False


def test_host_holds_agent_is_false_when_the_newest_agent_state_is_not_work(world):
    _state_event(world, 1, "work")
    _state_event(world, 2, "idle")

    assert _holds(world) is False


def test_host_holds_agent_is_false_for_a_snapshot_of_a_previous_generation(world):
    with Session(world.engine) as db:
        position = db.get(CodeMinionsChannelPosition, world.sid)
        position.generation = 2
        db.add(position)
        db.commit()
    _state_event(world, 1, "work", generation=1)

    assert _holds(world) is False


@pytest.mark.parametrize("state", [SessionState.STOPPED, SessionState.SUSPENDED])
def test_host_holds_agent_is_false_for_a_stopped_or_suspended_session(world, state):
    _state_event(world, 1, "work")
    world.update_session(state=state)

    assert _holds(world) is False
