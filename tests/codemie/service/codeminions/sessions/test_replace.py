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

"""CodeMinions replace path: a new actor from a snapshot row under a new binding (spec "One replace path"; AC9, AC14)."""

from __future__ import annotations

from uuid import UUID

import pytest
from sqlmodel import Session, SQLModel, select

from codemie.configs import config
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import BindActor, CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
)
from codemie.service.codeminions.sessions.egress import egress_policy_from_config
from codemie.service.codeminions.sessions.replace import ReplaceOutcome, ReplaceRequest
from codemie.service.codeminions.sessions.snapshots import KIND_AGENT, SnapshotEngine
from codemie.service.codeminions.sandbox.errors import (
    InvalidState,
    NotFound,
    OutcomeUnknown,
    ProviderError,
    SnapshotNotUsable,
)
from codemie.service.codeminions.sandbox.naming import is_codemie_name
from codemie.service.codeminions.channel.outbox import agent_message_id
from codemie.service.codeminions.sandbox.values import SandboxState
from tests.codemie.service.codeminions.sessions.conftest import CRASHED, RUNNING, SUSPENDED, outbox_rows, watch_policy
from tests.codemie.service.codeminions.loop_guard import watch_loop
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
]
OLD_NAME = "cm-old-actor"


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def snapshots(repo, fake_runtime, fake_host):
    return SnapshotEngine(repo, fake_runtime, fake_host)


def _row(
    engine, session_id: str, reason: str, tag: str = "tag-src", contract_version: int | None = None
) -> CodeMinionsSessionSnapshot:
    row = CodeMinionsSessionSnapshot(
        session_id=session_id,
        tag_name=tag,
        template_name="tpl-src",
        reason=reason,
        state=SnapshotRowState.READY,
        contract_version=contract_version,
    )
    with Session(engine) as db:
        db.add(row)
        db.commit()
        db.refresh(row)
        return row


async def _resuming(repo, fake_port, old: str | None = "missing", old_name: str = OLD_NAME) -> str:
    """A ``resuming`` session (``stop_reason`` set) bound to OLD_NAME; ``old`` is the old actor's state, or
    ``missing`` (it reads NotFound), or None (no open old binding, as after a stop)."""
    session = repo.insert_session(user_id="u-1", task="task", configuration={}, actor_name=old_name)
    binding = repo.binding(session.id)
    assert repo.bind_actor(session.id, BindActor(session.version, SessionState.STARTING, binding.id, "old-uid", None))
    current = repo.get(session.id)
    assert repo.transition(
        current.id,
        current.version,
        [SessionState.STARTING],
        SessionState.WORK,
        phase=SessionPhase.WORK,
        stop_reason="x",
    )
    if old not in ("missing", None):
        actor = await fake_port.create(old_name)
        fake_port.set_actor_status(old_name, old)
        with Session(repo._engine) as db:
            stored = db.get(CodeMinionsBinding, binding.id)
            stored.actor_uid = actor.uid
            db.add(stored)
            db.commit()
    if old is None:
        repo.end_binding(session.id)
    current = repo.get(session.id)
    assert repo.transition(current.id, current.version, [SessionState.WORK], SessionState.RESUMING)
    fake_port.calls.clear()
    return session.id


def _bindings(engine, session_id: str) -> list[CodeMinionsBinding]:
    with Session(engine) as db:
        statement = select(CodeMinionsBinding).where(CodeMinionsBinding.session_id == session_id)
        return list(db.exec(statement).all())


def _new_binding(engine, session_id: str) -> CodeMinionsBinding:
    (binding,) = [b for b in _bindings(engine, session_id) if b.actor_name != OLD_NAME]
    return binding


def _old_binding(engine, session_id: str) -> CodeMinionsBinding:
    (binding,) = [b for b in _bindings(engine, session_id) if b.actor_name == OLD_NAME]
    return binding


# --- replace --------------------------------------------------------------------------------------------------------


async def test_replace_binds_new_actor_and_reaches_work_with_agent(snapshots, repo, engine, fake_port, fake_host):
    session_id = await _resuming(repo, fake_port)
    source = _row(engine, session_id, SnapshotReason.PHASE_SWITCH)
    seen = {}
    original = fake_port.create

    async def create(name, template=None, snapshot=None):
        seen["binding"] = repo.binding_by_actor(name)
        seen["args"] = (template, snapshot)
        return await original(name, template, snapshot)

    fake_port.create = create

    outcome = await snapshots.replace(session_id, ReplaceRequest(source, agent_allowed=True))

    assert outcome == ReplaceOutcome.REPLACED
    new = _new_binding(engine, session_id)
    assert is_codemie_name(new.actor_name)
    assert seen["binding"] is not None and seen["binding"].session_id == session_id
    assert seen["args"] == ("tpl-src", "tag-src")
    assert new.ended_at is None and new.actor_uid == fake_port.actors[new.actor_name].uid
    assert _old_binding(engine, session_id).ended_at is not None
    session = repo.get(session_id)
    assert session.state == SessionState.WORK and session.stop_reason is None
    assert fake_host.calls == [("hello", UUID(session_id)), ("deliver", UUID(session_id))]
    [agent] = outbox_rows(engine, session_id, KIND_AGENT)
    assert (agent.message_id, agent.snapshot_id, agent.payload) == (
        agent_message_id(new.id),
        None,
        {"content": [{"type": "text", "text": session.task}], "options": {}},
    )


async def test_replace_inserts_the_new_binding_with_the_snapshots_version(
    snapshots, repo, engine, fake_port, synthetic_contract
):
    session_id = await _resuming(repo, fake_port)
    source = _row(engine, session_id, SnapshotReason.SUSPEND, contract_version=synthetic_contract)

    assert await snapshots.replace(session_id, ReplaceRequest(source)) == ReplaceOutcome.REPLACED

    assert _new_binding(engine, session_id).contract_version == synthetic_contract


async def test_replace_without_agent_for_phase_switch_row_or_non_phase_switch_row(
    snapshots, repo, engine, fake_port, fake_host
):
    session_id = await _resuming(repo, fake_port)
    source = _row(engine, session_id, SnapshotReason.PHASE_SWITCH)

    await snapshots.replace(session_id, ReplaceRequest(source, agent_allowed=False))

    assert fake_host.calls == [("hello", UUID(session_id))]

    other = await _resuming(repo, fake_port, old=None, old_name="cm-old-2")
    fake_host.calls.clear()
    await snapshots.replace(other, ReplaceRequest(_row(engine, other, SnapshotReason.SUSPEND, "tag-2"), True))
    assert fake_host.calls == [("hello", UUID(other))]
    assert repo.get(other).state == SessionState.WORK


async def test_replace_deletes_crashed_old_actor_by_uid(snapshots, repo, engine, fake_port):
    session_id = await _resuming(repo, fake_port, old=CRASHED)
    source = _row(engine, session_id, SnapshotReason.STOP)

    assert await snapshots.replace(session_id, ReplaceRequest(source, True)) == ReplaceOutcome.REPLACED

    assert OLD_NAME not in fake_port.actors
    assert ("delete", OLD_NAME) in fake_port.calls


async def test_replace_leaves_old_actor_that_is_not_crashed(snapshots, repo, engine, fake_port):
    session_id = await _resuming(repo, fake_port, old=SUSPENDED)

    await snapshots.replace(session_id, ReplaceRequest(_row(engine, session_id, SnapshotReason.STOP), True))

    assert OLD_NAME in fake_port.actors
    assert ("delete", OLD_NAME) not in fake_port.calls


async def test_replace_failed_old_delete_is_only_logged(snapshots, repo, engine, fake_port):
    session_id = await _resuming(repo, fake_port, old=CRASHED)
    fake_port.fail("delete", ProviderError("boom"))

    outcome = await snapshots.replace(session_id, ReplaceRequest(_row(engine, session_id, SnapshotReason.STOP), True))

    assert outcome == ReplaceOutcome.REPLACED
    assert repo.get(session_id).state == SessionState.WORK


@pytest.mark.parametrize(
    "exc", [SnapshotNotUsable("not ready"), NotFound("tag-src"), InvalidState("bad"), ProviderError("boom")]
)
async def test_replace_failed_create_fails_session_ends_new_binding_deletes_crashed_old(
    snapshots, repo, engine, fake_port, fake_host, exc
):
    session_id = await _resuming(repo, fake_port, old=CRASHED)
    fake_port.fail("create", exc)

    outcome = await snapshots.replace(session_id, ReplaceRequest(_row(engine, session_id, SnapshotReason.STOP), True))

    assert outcome == ReplaceOutcome.FAILED
    assert repo.get(session_id).state == SessionState.FAILED
    assert _new_binding(engine, session_id).ended_at is not None
    assert OLD_NAME not in fake_port.actors
    assert fake_host.calls == []


async def test_replace_outcome_unknown_stays_resuming_with_new_binding_open(snapshots, repo, engine, fake_port):
    session_id = await _resuming(repo, fake_port)
    fake_port.fail("create", OutcomeUnknown("cm-x"))

    outcome = await snapshots.replace(session_id, ReplaceRequest(_row(engine, session_id, SnapshotReason.STOP), True))

    assert outcome == ReplaceOutcome.UNKNOWN
    assert repo.get(session_id).state == SessionState.RESUMING
    new = _new_binding(engine, session_id)
    assert new.ended_at is None and new.actor_uid is None and is_codemie_name(new.actor_name)


async def test_replace_bind_lost_to_settle_keeps_the_actor_settle_bound(snapshots, repo, engine, fake_port, fake_host):
    session_id = await _resuming(repo, fake_port)
    original = fake_port.create

    async def create(name, template=None, snapshot=None):
        actor = await original(name, template, snapshot)
        # The create outlasts the step deadline: settle's finish_in_flight binds the actor and reaches work first.
        assert await snapshots.finish_in_flight(repo.get(session_id), repo.binding_by_actor(name)) == (
            ReplaceOutcome.REPLACED
        )
        return actor

    fake_port.create = create

    outcome = await snapshots.replace(session_id, ReplaceRequest(_row(engine, session_id, SnapshotReason.STOP), True))

    assert outcome == ReplaceOutcome.REPLACED
    new = _new_binding(engine, session_id)
    assert new.actor_name in fake_port.actors
    assert new.ended_at is None and new.actor_uid == fake_port.actors[new.actor_name].uid
    assert ("delete", new.actor_name) not in fake_port.calls
    assert repo.get(session_id).state == SessionState.WORK
    assert fake_host.calls.count(("hello", UUID(session_id))) == 1


async def test_replace_lost_bind_deletes_created_actor(snapshots, repo, engine, fake_port, fake_host):
    session_id = await _resuming(repo, fake_port)
    original = fake_port.create

    async def create(name, template=None, snapshot=None):
        actor = await original(name, template, snapshot)
        current = repo.get(session_id)
        assert repo.transition(current.id, current.version, [SessionState.RESUMING], SessionState.FAILED)
        return actor

    fake_port.create = create

    outcome = await snapshots.replace(session_id, ReplaceRequest(_row(engine, session_id, SnapshotReason.STOP), True))

    assert outcome == ReplaceOutcome.LOST
    new = _new_binding(engine, session_id)
    assert new.actor_name not in fake_port.actors
    assert new.ended_at is not None
    assert repo.get(session_id).state == SessionState.FAILED
    assert fake_host.calls == []


# --- the egress policy step (AC7) ----------------------------------------------------------------------------------


async def test_replace_applies_the_egress_policy_after_create_before_the_bind_write_and_hello(
    snapshots, repo, engine, fake_port, fake_host
):
    session_id = await _resuming(repo, fake_port)
    seen = watch_policy(fake_port, fake_host)

    outcome = await snapshots.replace(session_id, ReplaceRequest(_row(engine, session_id, SnapshotReason.STOP)))

    assert outcome == ReplaceOutcome.REPLACED
    new = _new_binding(engine, session_id)
    assert seen == [(new.actor_name, [])]
    assert [c[0] for c in fake_port.calls][:2] == ["create", "ensure_egress_policy"]
    assert fake_port.egress_policies[new.actor_name] == egress_policy_from_config()
    assert fake_host.calls == [("hello", UUID(session_id))]


@pytest.mark.parametrize("failure", ["port", "unset"])
async def test_replace_policy_failure_deletes_the_new_actor_by_uid_then_fails(
    snapshots, repo, engine, fake_port, fake_host, monkeypatch, failure
):
    session_id = await _resuming(repo, fake_port, old=CRASHED)
    source = _row(engine, session_id, SnapshotReason.PHASE_SWITCH)
    if failure == "port":
        fake_port.fail("ensure_egress_policy", ProviderError("boom"))
    else:
        monkeypatch.setattr(config, "CODEMINIONS_GATEWAY_BASE_URL", "")

    outcome = await snapshots.replace(session_id, ReplaceRequest(source, True))

    assert outcome == ReplaceOutcome.FAILED
    assert repo.get(session_id).state == SessionState.FAILED
    new = _new_binding(engine, session_id)
    assert new.ended_at is not None and new.actor_uid is None
    assert new.actor_name not in fake_port.actors
    assert ("delete", new.actor_name) in fake_port.calls
    assert OLD_NAME not in fake_port.actors
    assert fake_host.calls == []
    assert outbox_rows(engine, session_id, KIND_AGENT) == []


async def test_replace_policy_failure_whose_delete_fails_fails_the_session_keeping_the_new_binding_open(
    snapshots, repo, engine, fake_port, fake_host
):
    """CR-001: the undeleted actor keeps a binding that names it, so settle and reconcile can still delete it."""
    session_id = await _resuming(repo, fake_port, old=CRASHED)
    source = _row(engine, session_id, SnapshotReason.PHASE_SWITCH)
    fake_port.fail("ensure_egress_policy", ProviderError("boom"))
    fake_port.fail("delete", ProviderError("boom"))

    outcome = await snapshots.replace(session_id, ReplaceRequest(source, True))

    assert outcome == ReplaceOutcome.FAILED
    assert repo.get(session_id).state == SessionState.FAILED
    new = _new_binding(engine, session_id)
    assert new.ended_at is None
    assert new.actor_name in fake_port.actors
    assert repo.open_binding(session_id).id == new.id
    assert fake_host.calls == []


async def test_finish_in_flight_policy_failure_whose_delete_fails_keeps_the_in_flight_binding_open(
    snapshots, repo, engine, fake_port, fake_host
):
    session_id, binding = await _in_flight(repo, engine, fake_port, RUNNING, old=CRASHED)
    fake_port.fail("ensure_egress_policy", ProviderError("boom"))
    fake_port.fail("delete", ProviderError("boom"))

    outcome = await snapshots._replacer.finish_in_flight(repo.get(session_id), binding)

    assert outcome == ReplaceOutcome.FAILED
    assert repo.get(session_id).state == SessionState.FAILED
    assert repo.open_binding(session_id).id == binding.id
    assert "cm-new-actor" in fake_port.actors
    assert fake_host.calls == []


async def test_finish_in_flight_applies_the_egress_policy_before_hello(snapshots, repo, engine, fake_port, fake_host):
    session_id, binding = await _in_flight(repo, engine, fake_port, RUNNING)
    seen = watch_policy(fake_port, fake_host)

    outcome = await snapshots._replacer.finish_in_flight(repo.get(session_id), binding)

    assert outcome == ReplaceOutcome.REPLACED
    assert seen == [("cm-new-actor", [])]
    assert fake_port.egress_policies["cm-new-actor"] == egress_policy_from_config()
    assert fake_host.calls == [("hello", UUID(session_id))]


async def test_finish_in_flight_policy_failure_takes_the_in_flight_failed_outcome(
    snapshots, repo, engine, fake_port, fake_host
):
    session_id, binding = await _in_flight(repo, engine, fake_port, RUNNING, old=CRASHED)
    fake_port.fail("ensure_egress_policy", ProviderError("boom"))

    outcome = await snapshots._replacer.finish_in_flight(repo.get(session_id), binding)

    assert outcome == ReplaceOutcome.FAILED
    assert repo.get(session_id).state == SessionState.FAILED
    assert repo.open_binding(session_id) is None
    assert "cm-new-actor" not in fake_port.actors
    assert OLD_NAME not in fake_port.actors
    assert _old_binding(engine, session_id).ended_at is not None
    assert fake_host.calls == []


# --- the model and the Clear in a replace -------------------------------------------------------------------------


def _set_reset(engine, session_id: str, *, epoch: int, owed: str | None) -> None:
    with Session(engine) as db:
        stored = db.get(CodeMinionsSession, session_id)
        stored.reset_epoch, stored.reset_owed = epoch, owed
        db.add(stored)
        db.commit()


async def test_a_replace_never_infers_a_model_for_the_agent_message(snapshots, repo, engine, fake_port, fake_host):
    session_id = await _resuming(repo, fake_port)
    source = _row(engine, session_id, SnapshotReason.PHASE_SWITCH)

    await snapshots.replace(session_id, ReplaceRequest(source, agent_allowed=True))

    [agent] = outbox_rows(engine, session_id, KIND_AGENT)
    assert agent.payload["options"] == {}  # the model goes with the next message


@pytest.mark.parametrize("owed", ["start", "reset"])
async def test_a_replace_after_a_clear_writes_no_agent_message_and_leaves_the_slot_to_the_next_message(
    snapshots, repo, engine, fake_port, fake_host, owed
):
    session_id = await _resuming(repo, fake_port)
    _set_reset(engine, session_id, epoch=2, owed=owed)
    source = _row(engine, session_id, SnapshotReason.PHASE_SWITCH)

    outcome = await snapshots.replace(session_id, ReplaceRequest(source, agent_allowed=True))

    assert outcome == ReplaceOutcome.REPLACED
    assert outbox_rows(engine, session_id) == []  # no session.agent, no session.reset: no session.task
    assert fake_host.calls == [("hello", UUID(session_id))]
    assert repo.get(session_id).state == SessionState.WORK
    assert repo.get(session_id).reset_owed == owed


async def test_a_replace_after_the_agent_restarted_post_clear_sends_the_agent_message_again(
    snapshots, repo, engine, fake_port, fake_host
):
    session_id = await _resuming(repo, fake_port)
    _checkpoint_event(engine, session_id, 1)
    _set_reset(engine, session_id, epoch=2, owed=None)  # the user's message after the Clear took the slot
    source = _checkpoint_row(engine, session_id, generation=1, seq=1, reason=SnapshotReason.PHASE_SWITCH)

    outcome = await snapshots.replace(session_id, ReplaceRequest(source, agent_allowed=True))

    assert outcome == ReplaceOutcome.REPLACED
    [agent] = outbox_rows(engine, session_id)
    assert agent.kind == "session.agent"
    assert agent.message_id == agent_message_id(repo.open_binding(session_id).id, 2)  # the id of the current epoch
    assert repo.get(session_id).reset_owed is None


async def test_a_checkpoint_replace_after_a_clear_leaves_the_slot_as_it_was(
    snapshots, repo, engine, fake_port, fake_host
):
    session_id = await _resuming(repo, fake_port)
    _checkpoint_event(engine, session_id, 1)
    _set_reset(engine, session_id, epoch=2, owed=None)  # a checkpoint taken after the Clear
    source = _checkpoint_row(engine, session_id, generation=1, seq=1)

    await snapshots.replace(session_id, ReplaceRequest(source, agent_allowed=True))

    assert repo.get(session_id).reset_owed is None


def _checkpoint_row(
    engine, session_id: str, *, generation: int | None, seq: int | None, reason: str = SnapshotReason.SUSPEND
) -> CodeMinionsSessionSnapshot:
    row = _row(engine, session_id, reason)
    with Session(engine) as db:
        stored = db.get(CodeMinionsSessionSnapshot, row.id)
        stored.checkpoint_generation, stored.checkpoint_seq = generation, seq
        db.add(stored)
        db.commit()
        db.refresh(stored)
        return stored


def _checkpoint_event(engine, session_id: str, seq: int) -> int:
    """Store a host ``checkpoint.done`` at (generation 1, ``seq``); returns its ordinal."""
    events = CodeMinionsEventRepository(engine)
    events.open_generation(session_id, 0, "st-1", 0)
    event = {"seq": seq, "time": "2026-11-22T10:00:00Z", "kind": "checkpoint.done", "source": "host", "payload": {}}
    events.store_events(session_id, 1, [event])
    return events.last_ordinals([session_id])[session_id]


@pytest.mark.parametrize("checkpoint", [(1, 1), None], ids=["older-checkpoint", "no-checkpoint"])
async def test_a_restore_of_a_cleared_session_owes_nothing_the_hello_of_the_new_host_decides(
    snapshots, repo, engine, fake_port, fake_host, checkpoint
):
    session_id = await _resuming(repo, fake_port)
    if checkpoint is not None:
        _checkpoint_event(engine, session_id, 1)
    _set_reset(engine, session_id, epoch=1, owed=None)
    source = _checkpoint_row(
        engine, session_id, generation=checkpoint and checkpoint[0], seq=checkpoint and checkpoint[1]
    )

    outcome = await snapshots.replace(session_id, ReplaceRequest(source, agent_allowed=True))

    assert outcome == ReplaceOutcome.REPLACED
    assert repo.get(session_id).reset_owed is None


# --- finish_in_flight ---------------------------------------------------------------------------------------------


async def _in_flight(
    repo, engine, fake_port, new_state: str | None, old: str | None = None
) -> tuple[str, CodeMinionsBinding]:
    """A replace interrupted after create: ``resuming``, a new binding with no uid. ``old`` as for ``_resuming``
    (None: no older open binding, as after a continue)."""
    session_id = await _resuming(repo, fake_port, old=old)
    binding = repo.insert_binding(session_id, "cm-new-actor")
    if new_state is not None:
        await fake_port.create("cm-new-actor", "tpl-src", "tag-src")
        fake_port.set_actor_status("cm-new-actor", new_state)
    fake_port.calls.clear()
    return session_id, binding


async def test_finish_in_flight_running_binds_and_reaches_work(snapshots, repo, engine, fake_port, fake_host):
    session_id, binding = await _in_flight(repo, engine, fake_port, RUNNING)
    _row(engine, session_id, SnapshotReason.PHASE_SWITCH)

    outcome = await snapshots._replacer.finish_in_flight(repo.get(session_id), binding)

    assert outcome == ReplaceOutcome.REPLACED
    session = repo.get(session_id)
    assert session.state == SessionState.WORK and session.stop_reason is None
    assert repo.open_binding(session_id).actor_uid == fake_port.actors["cm-new-actor"].uid
    assert fake_host.calls == [("hello", UUID(session_id)), ("deliver", UUID(session_id))]
    [agent] = outbox_rows(engine, session_id, KIND_AGENT)
    assert (agent.message_id, agent.payload) == (
        agent_message_id(binding.id),
        {"content": [{"type": "text", "text": session.task}], "options": {}},
    )


async def test_finish_in_flight_agent_decided_by_newest_ready(snapshots, repo, engine, fake_port, fake_host):
    session_id, binding = await _in_flight(repo, engine, fake_port, RUNNING)
    _row(engine, session_id, SnapshotReason.STOP)

    await snapshots._replacer.finish_in_flight(repo.get(session_id), binding)

    assert fake_host.calls == [("hello", UUID(session_id))]


@pytest.mark.parametrize("new_state", [None, CRASHED])
async def test_finish_in_flight_lost_actor_fails_and_ends_binding(snapshots, repo, engine, fake_port, new_state):
    session_id, binding = await _in_flight(repo, engine, fake_port, new_state)

    outcome = await snapshots._replacer.finish_in_flight(repo.get(session_id), binding)

    assert outcome == ReplaceOutcome.FAILED
    assert repo.get(session_id).state == SessionState.FAILED
    assert repo.open_binding(session_id) is None
    assert "cm-new-actor" not in fake_port.actors
    if new_state == CRASHED:
        assert ("delete", "cm-new-actor") in fake_port.calls


async def test_finish_in_flight_unsettled_actor_is_left(snapshots, repo, engine, fake_port, fake_host):
    session_id, binding = await _in_flight(repo, engine, fake_port, SandboxState.UNKNOWN)

    outcome = await snapshots._replacer.finish_in_flight(repo.get(session_id), binding)

    assert outcome == ReplaceOutcome.UNKNOWN
    assert repo.get(session_id).state == SessionState.RESUMING
    assert repo.open_binding(session_id).actor_uid is None
    assert fake_host.calls == []


@pytest.mark.parametrize("old", [CRASHED, "missing"])
async def test_finish_in_flight_lost_deletes_a_gone_old_actor_and_ends_its_binding(
    snapshots, repo, engine, fake_port, old
):
    session_id, binding = await _in_flight(repo, engine, fake_port, None, old=old)

    outcome = await snapshots._replacer.finish_in_flight(repo.get(session_id), binding)

    assert outcome == ReplaceOutcome.FAILED
    assert repo.get(session_id).state == SessionState.FAILED
    assert OLD_NAME not in fake_port.actors
    assert _old_binding(engine, session_id).ended_at is not None
    assert repo.open_binding(session_id) is None
    if old == CRASHED:
        assert ("delete", OLD_NAME) in fake_port.calls


async def test_finish_in_flight_lost_keeps_an_old_actor_that_is_not_gone(snapshots, repo, engine, fake_port):
    session_id, binding = await _in_flight(repo, engine, fake_port, None, old=SUSPENDED)

    outcome = await snapshots._replacer.finish_in_flight(repo.get(session_id), binding)

    assert outcome == ReplaceOutcome.FAILED
    assert OLD_NAME in fake_port.actors
    assert ("delete", OLD_NAME) not in fake_port.calls
    assert _old_binding(engine, session_id).ended_at is None


# --- create-from-tag starts suspended: resume before the bind write and hello (requirement 15) -----------------------


def watch_resume(fake_port, fake_host, repo) -> list[tuple[str, str | None, list[tuple]]]:
    """Wrap ``fake_port.resume``: each call appends ``(actor_name, the actor's binding uid, host calls so far)``, so a
    test can assert the resume ran before the bind write and before any ``hello``."""
    seen: list[tuple[str, str | None, list[tuple]]] = []
    original = fake_port.resume

    async def resume(name):
        binding = repo.binding_by_actor(name)
        seen.append((name, binding.actor_uid if binding else None, list(fake_host.calls)))
        return await original(name)

    fake_port.resume = resume
    return seen


def watch_delete(fake_port) -> list[tuple[str, str | None]]:
    """Wrap ``fake_port.delete``: each call appends ``(name, uid)``."""
    seen: list[tuple[str, str | None]] = []
    original = fake_port.delete

    async def delete(name, uid=None):
        seen.append((name, uid))
        return await original(name, uid=uid)

    fake_port.delete = delete
    return seen


async def test_replace_resumes_the_created_actor_after_the_policy_step_before_the_bind_write_and_hello(
    snapshots, repo, engine, fake_port, fake_host
):
    session_id = await _resuming(repo, fake_port)
    seen = watch_resume(fake_port, fake_host, repo)

    outcome = await snapshots.replace(session_id, ReplaceRequest(_row(engine, session_id, SnapshotReason.STOP)))

    assert outcome == ReplaceOutcome.REPLACED
    new = _new_binding(engine, session_id)
    assert [c[0] for c in fake_port.calls][:3] == ["create", "ensure_egress_policy", "resume"]
    assert seen == [(new.actor_name, None, [])]  # not bound yet, no hello yet
    assert fake_port.actors[new.actor_name].state == RUNNING
    assert new.actor_uid == fake_port.actors[new.actor_name].uid
    assert fake_host.calls == [("hello", UUID(session_id))]


async def test_replace_resume_failure_deletes_the_new_actor_by_uid_then_fails(
    snapshots, repo, engine, fake_port, fake_host
):
    session_id = await _resuming(repo, fake_port, old=CRASHED)
    source = _row(engine, session_id, SnapshotReason.PHASE_SWITCH)
    fake_port.fail("resume", ProviderError("boom"))
    deletes = watch_delete(fake_port)

    outcome = await snapshots.replace(session_id, ReplaceRequest(source, True))

    assert outcome == ReplaceOutcome.FAILED
    assert repo.get(session_id).state == SessionState.FAILED
    new = _new_binding(engine, session_id)
    assert new.ended_at is not None and new.actor_uid is None
    assert new.actor_name not in fake_port.actors
    assert deletes[0][0] == new.actor_name and deletes[0][1] is not None  # by the created actor's uid
    assert OLD_NAME not in fake_port.actors
    assert fake_host.calls == []
    assert outbox_rows(engine, session_id, KIND_AGENT) == []


async def test_replace_resume_failure_whose_delete_fails_keeps_the_new_binding_open(
    snapshots, repo, engine, fake_port, fake_host
):
    session_id = await _resuming(repo, fake_port)
    fake_port.fail("resume", ProviderError("boom"))
    fake_port.fail("delete", ProviderError("boom"))

    outcome = await snapshots.replace(session_id, ReplaceRequest(_row(engine, session_id, SnapshotReason.STOP)))

    assert outcome == ReplaceOutcome.FAILED
    assert repo.get(session_id).state == SessionState.FAILED
    new = _new_binding(engine, session_id)
    assert new.ended_at is None and new.actor_name in fake_port.actors
    assert fake_host.calls == []


async def test_replace_resume_outcome_unknown_stays_resuming_with_the_new_binding_open(
    snapshots, repo, engine, fake_port, fake_host
):
    session_id = await _resuming(repo, fake_port)
    fake_port.fail("resume", OutcomeUnknown("lost"))

    outcome = await snapshots.replace(session_id, ReplaceRequest(_row(engine, session_id, SnapshotReason.STOP)))

    assert outcome == ReplaceOutcome.UNKNOWN
    assert repo.get(session_id).state == SessionState.RESUMING
    new = _new_binding(engine, session_id)
    assert new.ended_at is None and new.actor_uid is None
    assert new.actor_name in fake_port.actors
    assert ("delete", new.actor_name) not in fake_port.calls
    assert fake_host.calls == []


async def test_finish_in_flight_suspended_actor_gets_the_policy_step_then_resume_then_binds(
    snapshots, repo, engine, fake_port, fake_host
):
    session_id, binding = await _in_flight(repo, engine, fake_port, SUSPENDED)
    seen = watch_resume(fake_port, fake_host, repo)

    outcome = await snapshots._replacer.finish_in_flight(repo.get(session_id), binding)

    assert outcome == ReplaceOutcome.REPLACED
    names = [c[0] for c in fake_port.calls]
    assert names.index("ensure_egress_policy") < names.index("resume")
    assert seen == [("cm-new-actor", None, [])]
    assert fake_port.actors["cm-new-actor"].state == RUNNING
    assert repo.open_binding(session_id).actor_uid == fake_port.actors["cm-new-actor"].uid
    assert repo.get(session_id).state == SessionState.WORK
    assert fake_host.calls == [("hello", UUID(session_id))]


async def test_finish_in_flight_running_actor_is_not_resumed(snapshots, repo, engine, fake_port, fake_host):
    session_id, binding = await _in_flight(repo, engine, fake_port, RUNNING)

    outcome = await snapshots._replacer.finish_in_flight(repo.get(session_id), binding)

    assert outcome == ReplaceOutcome.REPLACED
    assert fake_port.count("resume") == 0


async def test_finish_in_flight_resume_failure_deletes_the_actor_by_uid_and_fails(
    snapshots, repo, engine, fake_port, fake_host
):
    session_id, binding = await _in_flight(repo, engine, fake_port, SUSPENDED, old=CRASHED)
    fake_port.fail("resume", ProviderError("boom"))
    deletes = watch_delete(fake_port)
    uid = fake_port.actors["cm-new-actor"].uid

    outcome = await snapshots._replacer.finish_in_flight(repo.get(session_id), binding)

    assert outcome == ReplaceOutcome.FAILED
    assert repo.get(session_id).state == SessionState.FAILED
    assert ("cm-new-actor", uid) in deletes
    assert "cm-new-actor" not in fake_port.actors
    assert repo.open_binding(session_id) is None
    assert OLD_NAME not in fake_port.actors
    assert fake_host.calls == []


async def test_finish_in_flight_resume_outcome_unknown_is_left(snapshots, repo, engine, fake_port, fake_host):
    session_id, binding = await _in_flight(repo, engine, fake_port, SUSPENDED)
    fake_port.fail("resume", OutcomeUnknown("lost"))

    outcome = await snapshots._replacer.finish_in_flight(repo.get(session_id), binding)

    assert outcome == ReplaceOutcome.UNKNOWN
    assert repo.get(session_id).state == SessionState.RESUMING
    assert repo.open_binding(session_id).id == binding.id
    assert "cm-new-actor" in fake_port.actors
    assert fake_host.calls == []


# --- off the event loop (AR-8) --------------------------------------------------------------------------------------


async def test_replace_keeps_db_work_and_the_token_seal_off_the_loop(snapshots, repo, engine, fake_port, fake_host):
    session_id = await _resuming(repo, fake_port, old=CRASHED)
    source = _row(engine, session_id, SnapshotReason.PHASE_SWITCH)

    with watch_loop() as guard:
        outcome = await snapshots.replace(session_id, ReplaceRequest(source, agent_allowed=True))

    guard.assert_clean()
    assert outcome == ReplaceOutcome.REPLACED


async def test_a_failed_create_keeps_db_work_off_the_loop(snapshots, repo, engine, fake_port):
    session_id = await _resuming(repo, fake_port, old=CRASHED)
    source = _row(engine, session_id, SnapshotReason.PHASE_SWITCH)
    fake_port.fail("create", ProviderError("boom"))

    with watch_loop() as guard:
        outcome = await snapshots.replace(session_id, ReplaceRequest(source))

    guard.assert_clean()
    assert outcome == ReplaceOutcome.FAILED
