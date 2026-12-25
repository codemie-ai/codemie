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

"""``hello``, reclaim and Host moved against the fake host (spec "Poll loop", "hello and tokens", "Host moved", AC8,
AC9)."""

from __future__ import annotations

import base64
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlmodel import Session, SQLModel

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.configs import config
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsOutboxMessage,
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
from codemie.service.codeminions.channel import pending_reset, tokens
from codemie.service.codeminions.channel.errors import (
    ChannelProtocolError,
    ContractNotServed,
    HostMoved,
    HostUnavailable,
    InvalidRequest,
)
from codemie.service.codeminions.channel.hello import HelloOutcome, HelloRunner, may_hello
from codemie.service.codeminions.channel.host_channel import OutboxHostChannel
from codemie.service.codeminions.channel.outbox import (
    CHECKPOINT_KIND,
    STOP_KIND,
    checkpoint_retry_message_id,
    control_message_id,
    epoch_reset_message_id,
    stop_step_message_id,
)
from codemie.service.encryption.encryption_factory import EncryptionFactory
from tests.codemie.service.codeminions.channel.fake_host import FakeRouter, failure
from tests.codemie.service.codeminions.sessions.conftest import (
    DrainingSnapshotEngine,
    FakeHostChannel,
    FakePort,
    FakeRuntime,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsOutboxMessage.__table__,
]
ACTOR = "cm-actor-1"
# Contract-valid payloads of the kinds ``add`` writes; any other kind is written with ``{}``.
_PAYLOADS = {
    "session.message": {"content": [{"type": "text", "text": "hi"}], "options": {}},
    "session.agent": {"content": [{"type": "text", "text": "t"}], "options": {}},
}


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


def _event(seq: int, kind: str) -> dict:
    return {"seq": seq, "time": "2026-11-18T10:00:00Z", "kind": kind, "source": "agent", "payload": {}}


class World:
    """One session with an open binding, its fake host, the hello runner and the outbox channel."""

    def __init__(self, engine, router, *, claimed: bool = True, state: str = SessionState.WORK, actor: str = ACTOR):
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
                claimed_at=utcnow() if claimed else None,
            )
            db.add(binding)
            db.commit()
            self.sid, self.binding_id = session.id, binding.id
        self.host = router.add(actor, self.sid)
        if claimed:
            self.host.claim(self.token)
        self.runner = HelloRunner(router.client(), router.address_of, self.sessions, self.events, engine=engine)
        self.channel = OutboxHostChannel(router.client(), router.address_of, engine=engine)

    def open_position(self, kinds: list[str]) -> None:
        """Generation 1 on the host's stream, with ``kinds`` emitted by the host and stored at seq 1..n."""
        assert self.events.open_generation(self.sid, 0, self.host.stream, 0)
        for kind in kinds:
            self.host.emit(kind)
        stored = [_event(seq, kind) for seq, kind in enumerate(kinds, start=1)]
        if stored:
            self.events.store_events(self.sid, 1, stored)

    def add(self, message_id: str, kind: str = "session.message", state: str = OutboxState.PENDING, **fields) -> None:
        with Session(self.engine) as db:
            payload = _PAYLOADS.get(kind, {})
            assert outbox_repo.insert_message(db, self.sid, message_id, kind, payload, fields.pop("snapshot_id", None))
            row = db.execute(
                select(CodeMinionsOutboxMessage).where(
                    CodeMinionsOutboxMessage.session_id == self.sid, CodeMinionsOutboxMessage.message_id == message_id
                )
            ).scalar_one()
            row.state = state
            for key, value in fields.items():
                setattr(row, key, value)
            db.add(row)
            db.commit()

    def states(self) -> dict[str, str]:
        with Session(self.engine) as db:
            rows = outbox_repo.pending_in_order(db, self.sid, states=list(OutboxState))
            return {r.message_id: r.state for r in rows}

    def marker(self, step: str = SnapshotStep.HOST) -> str:
        """A ``taking`` snapshot row set as the session's marker in ``step``; returns its id."""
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

    def session(self) -> CodeMinionsSession:
        return self.sessions.get(self.sid)

    def binding(self) -> CodeMinionsBinding:
        return self.sessions.open_binding(self.sid)

    def position(self) -> CodeMinionsChannelPosition:
        return self.events.position(self.sid)

    def own_row(self) -> CodeMinionsOutboxMessage | None:
        marker = self.session().snapshot_in_progress
        with Session(self.engine) as db:
            rows = outbox_repo.pending_in_order(db, self.sid, states=list(OutboxState))
            return next((r for r in rows if r.message_id == control_message_id(marker)), None)


@pytest.fixture
def world(engine, router):
    return World(engine, router)


async def test_changed_stream_opens_generation_at_zero_and_resends_after_checkpoint(world):
    world.open_position(["agent.message", "checkpoint.done", "agent.message"])
    snapshot_id = world.marker()
    own = control_message_id(snapshot_id)
    world.add("m-old", state=OutboxState.COVERED, covered_generation=1, covered_seq=2)
    world.add("m-new", state=OutboxState.ACCEPTED)
    for kind in ("session.answer", "session.approval", "session.interrupt"):
        world.add(kind, kind=kind, state=OutboxState.ACCEPTED)
    world.add(own, kind="session.checkpoint", state=OutboxState.ACCEPTED, snapshot_id=snapshot_id)
    assert not may_hello(world.session(), world.binding(), world.own_row())  # the poll loop would not say hello
    world.host.restart()
    with pytest.raises(HostMoved) as moved:
        await world.router.client().events(
            world.router.address(ACTOR),
            world.token,
            world.sid,
            world.position().stream,
            3,
            0,
            10,
            version=contract_module.current(),
        )

    outcome = await world.runner.on_host_moved(world.sid, moved.value)

    assert outcome == HelloOutcome.OPENED
    assert world.host.calls_of("hello")[-1].body["after_seq"] == 0
    position = world.position()
    assert (position.generation, position.stream, position.stored_seq) == (2, world.host.stream, 0)
    assert world.states() == {
        "m-old": OutboxState.COVERED,
        "m-new": OutboxState.PENDING,
        "session.answer": OutboxState.LOST,
        "session.approval": OutboxState.LOST,
        "session.interrupt": OutboxState.LOST,
        own: OutboxState.PENDING,
    }
    binding = world.binding()
    assert binding.claimed_at is not None and not binding.hello_due
    await world.channel.deliver(world.sid)
    assert [m["message_id"] for m in world.host.received] == [own]


def _session(state=SessionState.WORK, marker=None, step=None):
    return CodeMinionsSession(
        size="standard",
        user_id="u",
        task="t",
        state=state,
        snapshot_in_progress=marker,
        snapshot_step=step,
        step_kind=None if step is None else CHECKPOINT_KIND,
    )


BOUND = CodeMinionsBinding(session_id="s", actor_name=ACTOR, token_enc="sealed")


@pytest.mark.parametrize(
    ("session", "binding", "own_state", "expected"),
    [
        (_session(SessionState.STARTING), BOUND, None, True),
        (_session(SessionState.WORK), BOUND, None, True),
        (_session(SessionState.RESUMING), BOUND, None, False),
        (_session(SessionState.SUSPENDED), BOUND, None, False),
        (_session(SessionState.WORK), None, None, False),
        (_session(SessionState.WORK), CodeMinionsBinding(session_id="s", actor_name=ACTOR), None, False),
        (_session(SessionState.SUSPENDING, "snap", SnapshotStep.HOST), BOUND, None, True),
        (_session(SessionState.SUSPENDING, "snap", SnapshotStep.HOST), BOUND, OutboxState.PENDING, True),
        (_session(SessionState.SUSPENDING, "snap", SnapshotStep.HOST), BOUND, OutboxState.ACCEPTED, False),
        (_session(SessionState.STOPPING, "snap", SnapshotStep.HOST), BOUND, OutboxState.COVERED, False),
        (_session(SessionState.SUSPENDING, "snap", SnapshotStep.BACKEND), BOUND, OutboxState.PENDING, False),
    ],
)
def test_may_hello_encodes_the_poll_loop_rule(session, binding, own_state, expected):
    own_row = None if own_state is None else CodeMinionsOutboxMessage(session_id="s", message_id="c", kind="k")
    if own_row is not None:
        own_row.state = own_state

    assert may_hello(session, binding, own_row) is expected


def test_may_hello_of_a_stop_step_without_a_marker():
    """The stop step is read off ``step_kind``: no marker, host step, its own row still pending."""
    session = _session(SessionState.STOPPING, None, SnapshotStep.HOST)
    session.step_kind = STOP_KIND
    pending = CodeMinionsOutboxMessage(session_id="s", message_id="c", kind=STOP_KIND, state=OutboxState.PENDING)
    accepted = CodeMinionsOutboxMessage(session_id="s", message_id="c", kind=STOP_KIND, state=OutboxState.ACCEPTED)

    assert may_hello(session, BOUND, pending) is True
    assert may_hello(session, BOUND, accepted) is False


async def test_own_row_is_the_row_of_the_step_message_id(world):
    """``_own_row`` selects by ``step_message_id``: a stop step with no marker still finds its row."""
    world.marker()
    with Session(world.engine) as db:
        session = db.get(CodeMinionsSession, world.sid)
        session.snapshot_in_progress, session.step_kind, session.step_message_id = None, STOP_KIND, "stop-row-id"
        db.add(session)
        db.add(CodeMinionsOutboxMessage(session_id=world.sid, message_id="stop-row-id", kind=STOP_KIND))
        db.commit()

    row = world.runner._own_row(world.session())

    assert row is not None and row.message_id == "stop-row-id"


async def test_hello_is_skipped_when_not_due_or_under_the_markers_accepted_row(world):
    world.open_position([])
    assert await world.runner.run_hello(world.sid) == HelloOutcome.SKIPPED
    snapshot_id = world.marker()
    world.add(control_message_id(snapshot_id), kind="session.checkpoint", state=OutboxState.ACCEPTED)
    world.sessions.mark_hello_due(world.binding_id)

    assert await world.runner.run_hello(world.sid, takeover=True) == HelloOutcome.SKIPPED

    assert world.host.calls_of("hello") == []
    assert world.binding().hello_due


async def test_hello_is_skipped_under_the_markers_accepted_busy_retry(world):
    """CR-003: after a ``busy`` refusal of attempt 0, the marker's own row is its newest checkpoint attempt; while
    that one is ``accepted`` no ``hello`` lifts the snapshot's own fence."""
    world.open_position([])
    snapshot_id = world.marker()
    world.add(
        control_message_id(snapshot_id),
        kind="session.checkpoint",
        state=OutboxState.REFUSED,
        snapshot_id=snapshot_id,
    )
    world.add(
        checkpoint_retry_message_id(control_message_id(snapshot_id)),
        kind="session.checkpoint",
        state=OutboxState.ACCEPTED,
        snapshot_id=snapshot_id,
    )
    with Session(world.engine) as db:  # what retry_checkpoint does: the step follows the newest attempt
        session = db.get(CodeMinionsSession, world.sid)
        session.step_message_id = checkpoint_retry_message_id(control_message_id(snapshot_id))
        db.add(session)
        db.commit()
    world.sessions.mark_hello_due(world.binding_id)

    assert await world.runner.run_hello(world.sid, takeover=True) == HelloOutcome.SKIPPED

    assert world.host.calls_of("hello") == []
    assert world.binding().hello_due


async def test_first_hello_claims_and_opens_generation_one_at_zero(engine, router):
    world = World(engine, router, claimed=False, state=SessionState.STARTING)

    assert await world.runner.run_hello(world.sid) == HelloOutcome.OPENED

    (call,) = world.host.calls_of("hello")
    assert (call.body["after_seq"], call.body["session_id"], "reclaim" in call.body) == (0, world.sid, False)
    assert world.host.token == world.token
    position = world.position()
    assert (position.generation, position.stream, position.stored_seq) == (1, world.host.stream, 0)
    assert world.binding().claimed_at is not None


async def test_an_opening_hello_stores_the_answered_version_on_the_binding(engine, synthetic_contract):
    world = World(engine, FakeRouter(), claimed=False, state=SessionState.STARTING)
    assert world.binding().contract_version is None

    assert await world.runner.run_hello(world.sid) == HelloOutcome.OPENED

    assert world.binding().contract_version == synthetic_contract


async def test_a_claiming_hello_stores_the_answered_version_on_the_binding(engine, synthetic_contract):
    world = World(engine, FakeRouter())
    world.open_position([])
    with Session(engine) as db:
        binding = db.get(CodeMinionsBinding, world.binding_id)
        binding.hello_due = True
        db.add(binding)
        db.commit()

    assert await world.runner.run_hello(world.sid) == HelloOutcome.CLAIMED

    assert world.binding().contract_version == synthetic_contract


def _restored_world(engine, router, kinds: list[str], checkpoint: tuple[int, int] | None) -> tuple[World, str]:
    """A binding made from a snapshot on a new actor (AC11, D4): generation 1 stored from the old actor's stream, the
    source snapshot at ``checkpoint`` with the old claimed token, and a fresh host (new stream, no events, seq and
    epoch 0) that holds that claim. Returns the world and the old token."""
    world = World(engine, router, claimed=False)
    old_token = tokens.new_token()
    world.host.claim(old_token)
    assert world.events.open_generation(world.sid, 0, "st-old-actor", 0)
    world.events.store_events(world.sid, 1, [_event(seq, kind) for seq, kind in enumerate(kinds, start=1)])
    generation, seq = checkpoint if checkpoint is not None else (None, None)
    with Session(engine) as db:
        source = CodeMinionsSessionSnapshot(
            session_id=world.sid,
            tag_name="tag-source",
            reason=SnapshotReason.SUSPEND,
            claimed_token_enc=tokens.seal(old_token),
            checkpoint_generation=generation,
            checkpoint_seq=seq,
        )
        db.add(source)
        db.flush()
        binding = db.get(CodeMinionsBinding, world.binding_id)
        binding.source_snapshot_id = source.id
        db.add(binding)
        db.commit()
    return world, old_token


async def test_reclaim_hello_sends_no_stream_and_after_seq_zero(engine, router):
    world, old_token = _restored_world(engine, router, ["agent.message", "checkpoint.done", "agent.message"], (1, 2))

    assert await world.runner.run_hello(world.sid) == HelloOutcome.OPENED

    (call,) = world.host.calls_of("hello")
    assert call.body["reclaim"] == {"current": old_token, "new": world.token}
    assert (call.body.get("stream"), call.body["after_seq"]) == (None, 0)
    assert world.host.token == world.token
    position = world.position()
    assert (position.generation, position.stream, position.stored_seq, position.acked_seq) == (
        2,
        world.host.stream,
        0,
        0,
    )
    assert world.binding().claimed_at is not None


async def test_reclaim_requeues_after_restored_checkpoint(engine, router):
    """The rows the restored snapshot does not hold are those after ITS checkpoint (1, 1), not after the newest stored
    checkpoint (1, 3)."""
    world, _ = _restored_world(engine, router, ["checkpoint.done", "agent.message", "checkpoint.done"], (1, 1))
    world.add("by-1", state=OutboxState.COVERED, covered_generation=1, covered_seq=1)
    world.add("by-3", state=OutboxState.COVERED, covered_generation=1, covered_seq=3)
    world.add("after", state=OutboxState.ACCEPTED)
    world.add("answer", kind="session.answer", state=OutboxState.ACCEPTED)

    assert await world.runner.run_hello(world.sid) == HelloOutcome.OPENED

    assert world.states() == {
        "by-1": OutboxState.COVERED,
        "by-3": OutboxState.PENDING,
        "after": OutboxState.PENDING,
        "answer": OutboxState.LOST,
    }


async def test_reclaim_without_checkpoint_loses_accepted_rows(engine, router, monkeypatch):
    """Ruling: a source snapshot with no checkpoint gives no restored position to requeue after; the newest stored
    checkpoint is not a stand-in for it (it may lie after the snapshot), so no row is requeued. The fresh host holds
    no input the old one had accepted, so the session's ``accepted`` rows turn ``lost`` in the transaction that opens
    the generation (``open_generation``'s ``then``); a covered row stays covered."""
    world, _ = _restored_world(engine, router, ["checkpoint.done"], None)
    world.add("by-1", state=OutboxState.COVERED, covered_generation=1, covered_seq=1)
    world.add("after", state=OutboxState.ACCEPTED)
    world.add("queued", state=OutboxState.PENDING)
    callbacks = []
    open_generation = world.events.open_generation

    def spy(*args, then=None, **kwargs):
        callbacks.append(then)
        return open_generation(*args, then=then, **kwargs)

    monkeypatch.setattr(world.events, "open_generation", spy)

    assert await world.runner.run_hello(world.sid) == HelloOutcome.OPENED

    assert world.host.calls_of("hello")[0].body["after_seq"] == 0
    assert len(callbacks) == 1 and callbacks[0] is not None
    assert world.states() == {"by-1": OutboxState.COVERED, "after": OutboxState.LOST, "queued": OutboxState.PENDING}


async def test_same_stream_behind_opens_at_latest_seq_and_resends_after_the_checkpoint_below_it(world):
    world.open_position(["checkpoint.done", "checkpoint.done", "agent.message", "checkpoint.done", "agent.message"])
    world.add("by-1", state=OutboxState.COVERED, covered_generation=1, covered_seq=1)
    world.add("by-2", state=OutboxState.COVERED, covered_generation=1, covered_seq=2)
    world.add("by-4", state=OutboxState.COVERED, covered_generation=1, covered_seq=4)
    world.host.restart(stream=world.host.stream, keep_through=3)
    world.sessions.mark_hello_due(world.binding_id)

    assert await world.runner.run_hello(world.sid) == HelloOutcome.OPENED

    assert [c.body["after_seq"] for c in world.host.calls_of("hello")] == [5, 3]
    position = world.position()
    assert (position.generation, position.stream, position.stored_seq) == (2, world.host.stream, 3)
    assert world.states() == {"by-1": OutboxState.COVERED, "by-2": OutboxState.COVERED, "by-4": OutboxState.PENDING}
    assert not world.binding().hello_due


def _await_agent_start(world: World) -> None:
    """A confirmed reset whose agent start (m-1) the host accepted and has not answered with agent.start yet."""
    with Session(world.engine) as db:
        row = db.get(CodeMinionsSession, world.sid)
        row.reset_epoch, row.reset_owed = 1, "start"
        db.add(row)
        db.commit()
    world.add("m-1", state=OutboxState.ACCEPTED)


async def test_a_new_stream_ends_the_wait_for_agent_start_and_owes_the_start_again(world):
    world.open_position(["agent.message"])
    _await_agent_start(world)
    world.host.restart(keep_through=1)
    world.sessions.mark_hello_due(world.binding_id)

    assert await world.runner.run_hello(world.sid) == HelloOutcome.OPENED

    assert world.session().reset_owed == "start"
    assert world.states()["m-1"] != OutboxState.ACCEPTED  # no start in flight: the next message starts the agent


async def test_the_same_stream_keeps_the_wait_for_agent_start(world):
    world.open_position(["agent.message", "agent.message", "agent.message"])
    _await_agent_start(world)
    world.host.restart(stream=world.host.stream, keep_through=2)
    world.sessions.mark_hello_due(world.binding_id)

    assert await world.runner.run_hello(world.sid) == HelloOutcome.OPENED

    # the host lost the start with its restart: the same row goes again under its own id, nothing is released
    assert world.states()["m-1"] == OutboxState.PENDING and world.session().reset_owed == "start"


async def test_unauthorized_hello_fails_the_session(world):
    world.open_position([])
    world.host.claim(tokens.new_token())  # another writer's claim; no reclaim pair to take it back
    world.sessions.mark_hello_due(world.binding_id)

    assert await world.runner.run_hello(world.sid) == HelloOutcome.FAILED

    assert world.session().state == SessionState.FAILED


async def test_second_seq_ahead_to_hello_in_a_row_fails_the_session(world):
    world.open_position(["agent.message", "agent.message", "agent.message"])
    for latest in (1, 0):
        world.host.script("hello", 409, failure("seq_ahead", latest_seq=latest, stream=world.host.stream, epoch=0))
    world.sessions.mark_hello_due(world.binding_id)

    assert await world.runner.run_hello(world.sid) == HelloOutcome.FAILED

    assert [c.body["after_seq"] for c in world.host.calls_of("hello")] == [3, 1]
    assert world.session().state == SessionState.FAILED


async def test_unauthorized_send_says_hello_at_stored_seq_and_goes_on(world):
    world.open_position(["agent.message", "agent.message"])
    world.host.token = None  # the host forgot the claim
    world.add("m-1")
    result = await world.channel.deliver(world.sid)
    assert isinstance(result.error, HostMoved)

    assert await world.runner.on_host_moved(world.sid, result.error) == HelloOutcome.CLAIMED

    assert [c.body["after_seq"] for c in world.host.calls_of("hello")] == [2]
    assert world.position().generation == 1
    await world.channel.deliver(world.sid)
    assert world.states() == {"m-1": OutboxState.ACCEPTED}


async def test_transient_failure_holds_the_hello_due(world):
    world.open_position([])
    world.host.script_error("hello", HostUnavailable("down"))

    assert await world.runner.run_hello(world.sid, takeover=True) == HelloOutcome.HELD

    assert world.binding().hello_due
    assert world.session().state == SessionState.WORK


async def test_a_held_hello_logs_why(world, codemie_logs):
    """Stand fix 3: a session whose actor never runs only sees its hello held; the line names the reason (an id, a
    status or a type name), not just the error class."""
    world.open_position([])
    world.host.script_error("hello", ChannelProtocolError("hello answer 502: unexpected status"))

    assert await world.runner.run_hello(world.sid, takeover=True) == HelloOutcome.HELD

    assert "error=ChannelProtocolError reason=hello answer 502: unexpected status" in codemie_logs.text()


async def test_a_held_hello_does_not_log_a_host_detail(world, codemie_logs):
    """An ``invalid_request`` detail is the host's free text and may quote the request (the hello carries the token):
    only its class is logged."""
    world.open_position([])
    world.host.script_error("hello", InvalidRequest("fails const at token: tok-secret"))

    await world.runner.run_hello(world.sid, takeover=True)

    assert "tok-secret" not in codemie_logs.text()


async def test_a_crash_before_the_requeue_commits_leaves_the_generation_unopened(world, monkeypatch):
    world.open_position(["agent.message"])
    world.add("m-new", state=OutboxState.ACCEPTED)
    world.host.restart()
    requeue_after = outbox_repo.requeue_after

    def crash(*_args, **_kwargs):
        raise RuntimeError("pod killed")

    monkeypatch.setattr(outbox_repo, "requeue_after", crash)
    with pytest.raises(RuntimeError):
        await world.runner.on_host_moved(world.sid, HostMoved(world.host.stream, 0))

    assert world.position().generation == 1  # opened only together with the requeue
    assert world.states() == {"m-new": OutboxState.ACCEPTED}

    monkeypatch.setattr(outbox_repo, "requeue_after", requeue_after)  # the next owner repeats the procedure
    assert await world.runner.on_host_moved(world.sid, HostMoved(world.host.stream, 0)) == HelloOutcome.OPENED
    assert world.position().generation == 2
    assert world.states() == {"m-new": OutboxState.PENDING}


def _store_version(world: World, version: int, *, hello_due: bool = True) -> None:
    with Session(world.engine) as db:
        binding = db.get(CodeMinionsBinding, world.binding_id)
        binding.contract_version, binding.hello_due = version, hello_due
        db.add(binding)
        db.commit()


async def test_hello_offers_the_binding_version_and_a_different_answer_holds_it(engine, synthetic_contract):
    older = synthetic_contract - 1
    world = World(engine, FakeRouter())
    world.open_position([])
    _store_version(world, older)
    world.host.version = older

    assert await world.runner.run_hello(world.sid) == HelloOutcome.CLAIMED
    assert world.host.calls_of("hello")[-1].body["contract"] == older
    assert world.binding().contract_version == older

    _store_version(world, older)
    world.host.version = synthetic_contract  # the host answers a version other than the offer: ContractUnsupported
    assert await world.runner.run_hello(world.sid) == HelloOutcome.HELD
    assert world.host.calls_of("hello")[-1].body["contract"] == older
    assert world.binding().contract_version == older
    assert world.binding().hello_due


# --- a stored version this build does not serve (newer: held; retired: failed) -------------------------------------

SERVED = 2  # this build's current() and its only listed version: 3 is newer, 1 retired


@pytest.fixture
def served_only(contract_versions) -> int:
    contract_versions(current=SERVED, versions=[SERVED])
    return SERVED


async def test_a_newer_binding_version_holds_the_hello_and_leaves_the_session_alone(engine, router, served_only):
    world = World(engine, router)
    world.open_position([])
    _store_version(world, served_only + 1, hello_due=False)
    before = world.session()

    assert await world.runner.run_hello(world.sid, takeover=True) == HelloOutcome.HELD

    assert world.host.calls_of("hello") == []
    after = world.session()
    assert (after.state, after.version) == (before.state, before.version)
    assert world.binding().contract_version == served_only + 1


async def test_a_retired_binding_version_fails_the_session_once(engine, router, served_only):
    world = World(engine, router)
    world.open_position([])
    _store_version(world, served_only - 1)
    before = world.session().version

    assert await world.runner.run_hello(world.sid, takeover=True) == HelloOutcome.FAILED
    assert await world.runner.run_hello(world.sid, takeover=True) == HelloOutcome.SKIPPED

    assert world.host.calls_of("hello") == []
    session = world.session()
    assert (session.state, session.version) == (SessionState.FAILED, before + 1)


async def test_a_retired_version_restored_from_a_snapshot_fails_the_session_without_a_reclaim(
    engine, router, served_only
):
    world = World(engine, router, claimed=False)
    with Session(engine) as db:
        source = CodeMinionsSessionSnapshot(
            session_id=world.sid,
            tag_name="tag-source",
            reason=SnapshotReason.SUSPEND,
            claimed_token_enc=tokens.seal(tokens.new_token()),
            contract_version=served_only - 1,
        )
        db.add(source)
        db.flush()
        binding = db.get(CodeMinionsBinding, world.binding_id)
        binding.source_snapshot_id, binding.contract_version = source.id, served_only - 1
        db.add(binding)
        db.commit()

    assert await world.runner.run_hello(world.sid) == HelloOutcome.FAILED

    assert world.host.calls_of("hello") == []
    assert world.session().state == SessionState.FAILED


async def test_host_moved_on_an_unserved_version_is_left_to_the_next_cycle(engine, router, served_only):
    world = World(engine, router)
    world.open_position([])
    _store_version(world, served_only + 1)

    assert await world.runner.on_host_moved(world.sid, HostMoved(world.host.stream, 0)) == HelloOutcome.SKIPPED
    assert world.host.calls_of("hello") == []
    assert world.session().state == SessionState.WORK


async def test_the_host_channel_raises_on_an_unserved_version_and_writes_no_row(engine, router, served_only):
    world = World(engine, router)
    world.open_position([])
    for version, newer in ((served_only + 1, True), (served_only - 1, False)):
        _store_version(world, version, hello_due=False)
        with pytest.raises(ContractNotServed) as raised:
            await world.channel.send(
                world.sid, "session.message", {"content": [{"type": "text", "text": "hi"}], "options": {}}
            )
        assert raised.value.newer is newer
        assert world.states() == {}
    world.add("m-1")
    with pytest.raises(ContractNotServed):
        await world.channel.deliver(world.sid)
    assert world.states() == {"m-1": OutboxState.PENDING}
    assert world.host.calls_of("messages") == []


async def test_post_resume_hello_401_ends_stopped_with_window(engine, router):
    """A work stop past its tagged pre-stop snapshot: the post-resume hello is answered 401. ``_fail_sync`` leaves the
    ``stopping`` session alone; the ``session.stop`` step's deadline then deletes and ends it ``stopped``, with the
    window from the tag."""
    world = World(engine, router, state=SessionState.STOPPING)
    world.open_position([])
    past = utcnow() - timedelta(seconds=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S + 60)
    with Session(engine) as db:
        stop_row = CodeMinionsSessionSnapshot(
            session_id=world.sid, tag_name="cm-stop", reason=SnapshotReason.STOP, state=SnapshotRowState.READY
        )
        db.add(stop_row)
        db.flush()
        stop_message_id = stop_step_message_id(stop_row.id)
        session = db.get(CodeMinionsSession, world.sid)
        session.snapshot_step, session.step_since = SnapshotStep.HOST, past
        session.step_kind, session.step_message_id = STOP_KIND, stop_message_id
        db.add(session)
        db.commit()
    world.add(stop_message_id, kind="session.stop")
    world.host.claim(tokens.new_token())  # the host answers the hello 401
    world.sessions.mark_hello_due(world.binding_id)

    assert await world.runner.run_hello(world.sid) == HelloOutcome.FAILED

    assert world.session().state == SessionState.STOPPING
    port = FakePort()
    await port.create(ACTOR)
    snapshots = DrainingSnapshotEngine(world.sessions, FakeRuntime(port), FakeHostChannel())
    assert await snapshots.settle(world.sid) is True
    session = world.session()
    assert session.state == SessionState.STOPPED
    assert session.continue_until is not None
    assert ACTOR not in port.actors
    assert world.host.received == []  # session.stop was never sent


async def test_an_opening_hello_stores_whether_the_host_takes_files(engine, synthetic_contract):
    world = World(engine, FakeRouter(), claimed=False, state=SessionState.STARTING)
    world.host.parts = ["text", "file"]

    assert await world.runner.run_hello(world.sid) == HelloOutcome.OPENED

    assert world.binding().supports_files is True


async def test_the_latest_hello_decides_the_stored_supports_files(engine, synthetic_contract):
    world = World(engine, FakeRouter())
    world.open_position([])
    world.host.parts = ["text", "file"]
    with Session(engine) as db:
        binding = db.get(CodeMinionsBinding, world.binding_id)
        binding.hello_due = True
        db.add(binding)
        db.commit()
    assert await world.runner.run_hello(world.sid) == HelloOutcome.CLAIMED
    assert world.binding().supports_files is True

    world.host.parts = None  # a runtime that no longer names the file part, or names none at all
    with Session(engine) as db:
        binding = db.get(CodeMinionsBinding, world.binding_id)
        binding.hello_due = True
        db.add(binding)
        db.commit()
    assert await world.runner.run_hello(world.sid) == HelloOutcome.CLAIMED

    assert world.binding().supports_files is False


async def test_a_hello_answer_without_options_or_capabilities_records_a_binding(engine, synthetic_contract):
    world = World(engine, FakeRouter(), claimed=False, state=SessionState.STARTING)
    world.host.parts = ["text", "file"]

    assert await world.runner.run_hello(world.sid) == HelloOutcome.OPENED

    binding = world.binding()
    assert binding.contract_version is not None
    assert binding.supports_files is True
    assert not hasattr(binding, "capabilities")


async def test_a_hello_answer_that_still_names_options_and_capabilities_is_tolerated(engine, synthetic_contract):
    world = World(engine, FakeRouter(), claimed=False, state=SessionState.STARTING)
    world.host.options = ["model"]  # a runtime of the older contract
    world.host.capabilities = ["reset"]

    assert await world.runner.run_hello(world.sid) == HelloOutcome.OPENED

    assert world.binding().contract_version is not None


# --- the hello rule (EPMCDME-19144): the host's ``reset_epoch`` ``h`` against the session's ``t`` and ``reset_owed`` ---


def _due_session(world: World, *, epoch: int, owed: str | None) -> None:
    with Session(world.engine) as db:
        session = db.get(CodeMinionsSession, world.sid)
        session.reset_epoch, session.reset_owed = epoch, owed
        binding = db.get(CodeMinionsBinding, world.binding_id)
        binding.hello_due = True
        db.add(session)
        db.add(binding)
        db.commit()


@pytest.mark.parametrize(
    ("h", "t", "owed", "expected", "rows_lost"),
    [
        pytest.param(2, 2, "reset", "start", True, id="h-equals-t-owed-reset-moves-to-start"),
        pytest.param(2, 2, "start", "start", False, id="h-equals-t-owed-start-unchanged"),
        pytest.param(2, 2, None, None, False, id="h-equals-t-owed-none-unchanged"),
        pytest.param(1, 2, None, "reset", True, id="h-behind-owed-none-owes-the-reset"),
        pytest.param(1, 2, "start", "reset", True, id="h-behind-owed-start-owes-the-reset"),
        pytest.param(1, 2, "reset", "reset", False, id="h-behind-owed-reset-unchanged"),
        pytest.param(3, 2, "reset", "reset", False, id="h-ahead-owed-reset-unchanged"),
        pytest.param(3, 2, "start", "start", False, id="h-ahead-owed-start-unchanged"),
        pytest.param(3, 2, None, None, False, id="h-ahead-owed-none-unchanged"),
        pytest.param(None, 2, "reset", "reset", False, id="missing-key-skips-the-rule"),
        pytest.param(None, 2, None, None, False, id="missing-key-owed-none-skips-the-rule"),
    ],
)
async def test_the_hello_rule_moves_the_owed_state_by_the_hosts_reset_epoch(
    engine, router, h, t, owed, expected, rows_lost
):
    world = World(engine, router)
    world.open_position([])
    _due_session(world, epoch=t, owed=owed)
    row_id = epoch_reset_message_id(world.sid, t, 0)
    world.add(row_id, kind="session.reset", state=OutboxState.ACCEPTED)
    world.host.hello_reset_epoch = h

    assert await world.runner.run_hello(world.sid) == HelloOutcome.CLAIMED

    assert world.session().reset_owed == expected
    assert world.states()[row_id] == (OutboxState.LOST if rows_lost else OutboxState.ACCEPTED)


async def test_hello_current_with_a_reset_owed_loses_the_pending_reset_row_of_the_epoch(engine, router):
    """CR-013: h == t and a reset owed moves to start and the epoch's reset rows are lost at once, so a pending row
    is never sent after the host already holds the reset."""
    world = World(engine, router)
    world.open_position([])
    _due_session(world, epoch=2, owed="reset")
    row_id = epoch_reset_message_id(world.sid, 2, 0)
    world.add(row_id, kind="session.reset", state=OutboxState.PENDING)
    world.host.hello_reset_epoch = 2

    assert await world.runner.run_hello(world.sid) == HelloOutcome.CLAIMED

    assert world.session().reset_owed == "start"
    assert world.states()[row_id] == OutboxState.LOST


async def test_a_hello_without_a_reset_epoch_logs_a_warning_and_skips_the_rule(engine, router, codemie_logs):
    world = World(engine, router)
    world.open_position([])
    _due_session(world, epoch=1, owed="reset")

    assert await world.runner.run_hello(world.sid) == HelloOutcome.CLAIMED

    assert world.session().reset_owed == "reset"
    assert "without a reset_epoch" in codemie_logs.text()


async def test_a_hello_behind_loses_the_reset_rows_and_an_old_done_is_ignored(engine, router):
    world = World(engine, router)
    world.open_position([])
    _due_session(world, epoch=2, owed=None)
    first = epoch_reset_message_id(world.sid, 2, 0)
    world.add(first, kind="session.reset", state=OutboxState.ACCEPTED)
    world.host.hello_reset_epoch = 1

    assert await world.runner.run_hello(world.sid) == HelloOutcome.CLAIMED
    assert world.session().reset_owed == "reset" and world.states()[first] == OutboxState.LOST

    # a replayed done of the lost row changes nothing
    assert not pending_reset.on_reset_done(engine, world.sid, {"reset_id": first, "reset_epoch": 2})
    assert world.session().reset_owed == "reset"


async def test_after_a_hello_behind_a_waiting_input_gets_reset_row_n_plus_1_on_the_wire(engine, router):
    """AC7: the hello rule loses the epoch's reset rows; the next pass writes row n + 1 and sends it."""
    world = World(engine, router)
    world.open_position([])
    _due_session(world, epoch=2, owed=None)
    first = epoch_reset_message_id(world.sid, 2, 0)
    second = epoch_reset_message_id(world.sid, 2, 1)
    world.add(first, kind="session.reset", state=OutboxState.ACCEPTED)
    world.host.hello_reset_epoch = 1
    assert await world.runner.run_hello(world.sid) == HelloOutcome.CLAIMED
    assert world.session().reset_owed == "reset" and world.states()[first] == OutboxState.LOST

    world.add("m-1")
    await world.channel.deliver(world.sid)

    assert [m["message_id"] for m in world.host.received if m["kind"] == "session.reset"] == [second]
    assert world.states()[second] == OutboxState.ACCEPTED and world.states()["m-1"] == OutboxState.PENDING
