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

"""CodeMinions admin restore and continue (spec "Restore", "Continue"; AC2, AC3, AC5, AC7, AC10; 4c AC3, AC4)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
from sqlmodel import Session, SQLModel, select

from codemie.configs import config
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository, StoreResult
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    utcnow,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.sessions.service import (
    CodeMinionsSessionService,
    CodeMinionsUnavailable,
    SessionConflict,
    StartRequest,
)
from codemie.service.codeminions.sessions.egress import egress_policy_from_config
from codemie.service.codeminions.sessions.refusals import NotStopped, RetentionOver
from codemie.service.codeminions.sandbox.errors import ProviderError
from codemie.service.codeminions.sandbox.naming import is_codemie_name
from codemie.service.codeminions.sandbox.values import Actor, Readiness, SandboxState
from tests.codemie.service.codeminions.sessions.conftest import (
    CRASHED,
    DrainingSnapshotEngine,
    watch_policy,
)
from tests.codemie.service.codeminions.loop_guard import watch_loop
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from codemie.rest_api.models.codeminions_quota import CodeMinionsPendingAnswer

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsPendingAnswer.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
]
USER = User(id="admin-1", username="admin")
STOP_AT = (1, 3)  # the (generation, seq) of session.stopped, after the two transcript parts at seq 1 and 2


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
def service(repo, fake_runtime, fake_host):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host)


@pytest.fixture
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


def _clear(fake_port, fake_host) -> None:
    fake_port.calls.clear()
    fake_host.calls.clear()


async def _in_work(service, repo, snapshots, fake_port, fake_host) -> tuple[str, str]:
    """A session past its phase switch, its ``phase_switch`` tag ``ready``; logs cleared."""
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    assert repo.get(view.id).state == SessionState.WORK
    row = repo.latest_snapshot(view.id, reason=SnapshotReason.PHASE_SWITCH)
    repo.set_row_state(row.id, SnapshotRowState.READY)
    _clear(fake_port, fake_host)
    return view.id, view.actor_name


def _transcript_event(seq: int, part: int) -> dict:
    payload = {"agent_session_id": "agent-1", "part": part, "parts": 2, "data": f"chunk-{part}"}
    return {
        "seq": seq,
        "time": f"2026-11-19T00:00:{seq:02d}Z",
        "kind": "session.transcript",
        "source": "host",
        "payload": payload,
    }


async def _stopped(service, repo, snapshots, fake_port, fake_host, transcript: bool = True) -> str:
    """A session stopped from ``work`` at ``STOP_AT`` of generation 1, after the host stored a complete two-part
    transcript (none with ``transcript=False``): its stop row ``pending`` (tag ready on the port), ``continue_until``
    set."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    events = CodeMinionsEventRepository(engine=repo._engine)
    assert events.open_generation(session_id, 0, "st-1", 0)
    if transcript:
        batch = [_transcript_event(1, 0), _transcript_event(2, 1)]
        assert events.store_events(session_id, 1, batch) == StoreResult.STORED
    await service.stop(session_id)
    await snapshots.checkpoint_done(actor)  # the pre-stop snapshot, then the session.stop step
    await snapshots.session_stopped(actor, position=STOP_AT)
    session = repo.get(session_id)
    assert session.state == SessionState.STOPPED
    assert session.continue_until is not None
    row = repo.newest_stop_row(session_id)
    assert row.state == SnapshotRowState.PENDING
    fake_port.set_snapshot_readiness(row.tag_name, Readiness.READY)
    _clear(fake_port, fake_host)
    return session_id


async def _stopped_without_transcript(service, repo, snapshots, fake_port, fake_host) -> str:
    return await _stopped(service, repo, snapshots, fake_port, fake_host, transcript=False)


def _bindings(engine, session_id: str) -> list[CodeMinionsBinding]:
    with Session(engine) as db:
        statement = select(CodeMinionsBinding).where(CodeMinionsBinding.session_id == session_id)
        return list(db.exec(statement).all())


def _set_session(engine, session_id: str, **fields) -> None:
    with Session(engine) as db:
        stored = db.get(CodeMinionsSession, session_id)
        for key, value in fields.items():
            setattr(stored, key, value)
        db.add(stored)
        db.commit()


def _set_row(engine, row_id: str, **fields) -> None:
    with Session(engine) as db:
        stored = db.get(CodeMinionsSessionSnapshot, row_id)
        for key, value in fields.items():
            setattr(stored, key, value)
        db.add(stored)
        db.commit()


def _yielding_get(fake_port) -> None:
    original = fake_port.get

    async def get(name):
        await asyncio.sleep(0)
        return await original(name)

    fake_port.get = get


# --- restore (AC2, AC3, AC5, AC10) ----------------------------------------------------------------------------------


async def test_restore_of_work_session_with_missing_actor_reaches_work_on_a_new_binding(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, old = await _in_work(service, repo, snapshots, fake_port, fake_host)
    source = repo.newest_restorable(session_id)
    del fake_port.actors[old]

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK
    assert view.actor_name != old
    assert is_codemie_name(view.actor_name)
    assert fake_port.count("create") == 1
    assert fake_port.actors[view.actor_name].source_snapshot == source.tag_name
    open_bindings = [b for b in _bindings(engine, session_id) if b.ended_at is None]
    assert [b.actor_name for b in open_bindings] == [view.actor_name]
    assert ("hello", UUID(session_id)) in fake_host.calls


async def test_restore_applies_the_egress_policy_before_hello(service, repo, snapshots, fake_port, fake_host):
    session_id, old = await _in_work(service, repo, snapshots, fake_port, fake_host)
    del fake_port.actors[old]
    seen = watch_policy(fake_port, fake_host)

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK
    assert seen == [(view.actor_name, [])]
    assert fake_port.egress_policies[view.actor_name] == egress_policy_from_config()
    assert ("hello", UUID(session_id)) in fake_host.calls


async def test_restore_deletes_a_crashed_old_actor_by_uid(service, repo, snapshots, fake_port, fake_host):
    session_id, old = await _in_work(service, repo, snapshots, fake_port, fake_host)
    fake_port.set_actor_status(old, CRASHED)

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK
    assert old not in fake_port.actors


async def test_restore_of_live_actor_is_409_without_create(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)

    with pytest.raises(SessionConflict):
        await service.restore(session_id)

    assert fake_port.count("create") == 0
    assert repo.get(session_id).state == SessionState.WORK


@pytest.mark.parametrize("suspended", [False, True])
async def test_restore_without_ready_row_is_409_and_fails_the_session(
    service, repo, snapshots, engine, fake_port, fake_host, suspended
):
    """AC9: with no source, restore fails the session (as lost-actor replace does), then answers 409."""
    session_id, old = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _set_row(engine, repo.newest_restorable(session_id).id, state=SnapshotRowState.FAILED)
    if suspended:
        _set_session(engine, session_id, state=SessionState.SUSPENDED)
    del fake_port.actors[old]

    with pytest.raises(SessionConflict):
        await service.restore(session_id)

    assert fake_port.count("create") == 0
    assert repo.get(session_id).state == SessionState.FAILED
    assert fake_host.calls == []


async def test_restore_rereads_pending_rows_first(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, old = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = repo.newest_restorable(session_id)
    _set_row(engine, row.id, state=SnapshotRowState.PENDING)
    fake_port.set_snapshot_readiness(row.tag_name, Readiness.READY)
    del fake_port.actors[old]

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK
    assert ("get_snapshot", row.tag_name) in fake_port.calls


async def test_restore_while_marker_is_set_is_409(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)

    with pytest.raises(SessionConflict):
        await service.restore(session_id)

    assert fake_port.count("create") == 0


async def test_restore_of_failed_session_without_stop_reason(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, old = await _in_work(service, repo, snapshots, fake_port, fake_host)
    session = repo.get(session_id)
    assert repo.transition(session.id, session.version, [SessionState.WORK], SessionState.FAILED)
    del fake_port.actors[old]

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK


async def test_two_concurrent_restores_make_one_create(service, repo, snapshots, fake_port, fake_host):
    session_id, old = await _in_work(service, repo, snapshots, fake_port, fake_host)
    del fake_port.actors[old]
    _yielding_get(fake_port)

    results = await asyncio.gather(service.restore(session_id), service.restore(session_id), return_exceptions=True)

    assert fake_port.count("create") == 1
    conflicts = [r for r in results if isinstance(r, SessionConflict)]
    assert len(conflicts) == 1
    assert "changed before its replace began" in str(conflicts[0])  # lost the guarded update, not a later check
    assert repo.get(session_id).state == SessionState.WORK


async def test_restore_of_suspended_session_with_missing_actor_replaces_from_newest_ready_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, old = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    await snapshots.checkpoint_done(old)
    assert repo.get(session_id).state == SessionState.SUSPENDED
    suspend_row = repo.latest_snapshot(session_id, reason=SnapshotReason.SUSPEND)
    fake_port.set_snapshot_readiness(suspend_row.tag_name, Readiness.READY)
    del fake_port.actors[old]
    _clear(fake_port, fake_host)

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK
    assert view.actor_name != old
    assert fake_port.count("create") == 1
    assert fake_port.actors[view.actor_name].source_snapshot == suspend_row.tag_name
    open_bindings = [b for b in _bindings(engine, session_id) if b.ended_at is None]
    assert [b.actor_name for b in open_bindings] == [view.actor_name]


async def test_restore_returns_the_replace_its_settle_finished(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    session = repo.get(session_id)
    assert repo.transition(session.id, session.version, [SessionState.WORK], SessionState.RESUMING)
    in_flight = "cm-in-flight-actor"
    repo.insert_binding(session_id, in_flight)
    await fake_port.create(in_flight, "tpl-a", "tag-src")
    past = utcnow() - timedelta(seconds=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S + 60)
    _set_session(engine, session_id, state_since=past)
    _clear(fake_port, fake_host)

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK
    assert view.actor_name == in_flight
    assert repo.open_binding(session_id).actor_uid == fake_port.actors[in_flight].uid
    assert fake_port.count("create") == 0
    assert fake_port.egress_policies[in_flight] == egress_policy_from_config()


async def _failed_continue(service, repo, snapshots, engine, fake_port, fake_host, stopped=None) -> str:
    """A stopped session whose continue create failed: ``failed`` with ``stop_reason`` set."""
    session_id = await (stopped or _stopped)(service, repo, snapshots, fake_port, fake_host)
    fake_port.fail("create", ProviderError("boom"))
    view = await service.continue_session(session_id)
    assert view.state == SessionState.FAILED
    assert repo.get(session_id).stop_reason is not None
    _clear(fake_port, fake_host)
    return session_id


async def _suspend_stopped(service, repo, snapshots, fake_port, fake_host) -> str:
    """A session stopped while suspended: its suspend row relabelled ``stop``, ``ready``, with no stop position."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    await snapshots.checkpoint_done(actor)
    suspend_row = repo.latest_snapshot(session_id, reason=SnapshotReason.SUSPEND)
    fake_port.set_snapshot_readiness(suspend_row.tag_name, Readiness.READY)
    view = await service.stop(session_id)
    assert view.state == SessionState.STOPPED
    relabelled = repo.newest_stop_row(session_id)
    assert relabelled.id == suspend_row.id
    assert relabelled.state == SnapshotRowState.READY
    assert relabelled.transcript_generation is None
    _clear(fake_port, fake_host)
    return session_id


async def test_restore_of_failed_continue_of_a_suspend_stop_retries_from_the_relabelled_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id = await _failed_continue(
        service, repo, snapshots, engine, fake_port, fake_host, stopped=_suspend_stopped
    )
    relabelled = repo.newest_stop_row(session_id)

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK
    assert fake_port.count("create") == 1
    assert fake_port.actors[view.actor_name].source_snapshot == relabelled.tag_name
    assert ("hello", UUID(session_id)) in fake_host.calls
    kinds = {call[2] for call in fake_host.calls if call[0] in ("send", "send_unrecorded")}
    assert not kinds & {"session.start", "session.resume"}


async def test_restore_of_failed_continue_of_a_suspend_stop_past_retention_is_409(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id = await _failed_continue(
        service, repo, snapshots, engine, fake_port, fake_host, stopped=_suspend_stopped
    )
    _set_row(engine, repo.newest_stop_row(session_id).id, retain_until=utcnow() - timedelta(seconds=1))

    with pytest.raises(SessionConflict):
        await service.restore(session_id)

    assert fake_port.count("create") == 0
    assert repo.get(session_id).state == SessionState.FAILED


async def test_a_failed_stop_snapshot_continues_from_the_older_ready_row_and_restore_is_409(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """AR3-1 / AC2: a failed pre-stop snapshot still ends the stop (``stopped``, sandbox deleted). AC7 (4g; was: no
    window, the failed stop row bounding the sources): the window comes from the older ready ``phase_switch`` row,
    which continue restores; restore does not admit ``stopped``."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    fake_port.fail("snapshot", ProviderError("tag failed"))
    await snapshots.checkpoint_done(actor)  # the pre-stop snapshot's tag fails
    session = repo.get(session_id)
    assert repo.record_hello(repo.open_binding(session_id).id, session.version, supports_files=False)
    await snapshots.session_stopped(actor)
    session = repo.get(session_id)
    assert session.state == SessionState.STOPPED
    assert session.stop_reason is not None
    assert repo.newest_stop_row(session_id).state == SnapshotRowState.FAILED
    phase_switch = repo.latest_snapshot(session_id, reason=SnapshotReason.PHASE_SWITCH)
    assert repo.continue_source(session_id).id == phase_switch.id
    _clear(fake_port, fake_host)

    with pytest.raises(SessionConflict):
        await service.restore(session_id)
    assert fake_port.count("create") == 0
    assert repo.get(session_id).state == SessionState.STOPPED

    view = await service.continue_session(session_id)

    assert view.state == SessionState.WORK
    assert fake_port.actors[view.actor_name].source_snapshot == phase_switch.tag_name


async def test_restore_takes_a_ready_row_after_the_stop_row(service, repo, snapshots, engine, fake_port, fake_host):
    """A row taken after the latest stop row (a continued incarnation) is the newest ready row, so it is the source."""
    session_id = await _failed_continue(service, repo, snapshots, engine, fake_port, fake_host)
    stop_row = repo.newest_stop_row(session_id)
    with Session(engine) as db:
        after = CodeMinionsSessionSnapshot(
            session_id=session_id,
            tag_name="tag-after-stop",
            reason=SnapshotReason.PHASE_SWITCH,
            state=SnapshotRowState.READY,
            taken_at=stop_row.taken_at + timedelta(seconds=1),
        )
        db.add(after)
        db.commit()
    _set_session(engine, session_id, phase=SessionPhase.WORK)  # the continued incarnation had reached work

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK
    assert fake_port.actors[view.actor_name].source_snapshot == "tag-after-stop"


def _add_row(engine, session_id: str, reason: str, tag: str, seconds_after: int, base) -> str:
    with Session(engine) as db:
        row = CodeMinionsSessionSnapshot(
            session_id=session_id,
            tag_name=tag,
            reason=reason,
            state=SnapshotRowState.READY,
            taken_at=base + timedelta(seconds=seconds_after),
        )
        db.add(row)
        db.commit()
        return row.id


# --- continue: same-session restore from the stop row (4d AC3, AC4) -------------------------------------------------


def _open_binding_ids(engine, session_id: str) -> list[str]:
    return [b.id for b in _bindings(engine, session_id) if b.ended_at is None]


async def _stopped_leaving_its_actor(service, repo, snapshots, engine, fake_port, fake_host) -> tuple[str, str]:
    """A stop whose delete was never confirmed past its deadline (stand fix 1): ``stopped`` with ``continue_until``,
    the binding still open and naming the live actor (here: re-opened and the actor put back)."""
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)
    [binding] = _bindings(engine, session_id)
    _set_binding(engine, binding.id, ended_at=None)
    fake_port.actors[binding.actor_name] = Actor(
        name=binding.actor_name,
        uid=binding.actor_uid,
        state=SandboxState.RUNNING,
        create_time=None,
        template="tpl-a",
        source_snapshot=None,
    )
    fake_port.calls.clear()
    return session_id, binding.actor_name


def _set_binding(engine, binding_id: str, **fields) -> None:
    with Session(engine) as db:
        stored = db.get(CodeMinionsBinding, binding_id)
        for key, value in fields.items():
            setattr(stored, key, value)
        db.add(stored)
        db.commit()


async def test_continue_deletes_the_actor_a_stop_left_behind_first(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, leftover = await _stopped_leaving_its_actor(service, repo, snapshots, engine, fake_port, fake_host)

    view = await service.continue_session(session_id)

    assert view.state == SessionState.WORK
    assert leftover not in fake_port.actors
    assert fake_port.calls[0] == ("delete", leftover)
    assert _open_binding_ids(engine, session_id) == [repo.open_binding(session_id).id]
    assert repo.open_binding(session_id).actor_name == view.actor_name != leftover


async def test_continue_whose_leftover_delete_fails_is_503_with_nothing_changed(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, leftover = await _stopped_leaving_its_actor(service, repo, snapshots, engine, fake_port, fake_host)
    before = repo.get(session_id)
    fake_port.fail("delete", ProviderError("still down"), always=True)

    with pytest.raises(CodeMinionsUnavailable):
        await service.continue_session(session_id)

    after = repo.get(session_id)
    assert (after.state, after.version) == (SessionState.STOPPED, before.version)
    assert repo.open_binding(session_id).actor_name == leftover
    assert fake_port.count("create") == 0


async def test_continue_of_a_work_stop_replaces_from_the_stop_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """4d AC3: the same session is restored from its stop row (its tag), with no ``session.start`` and no resume."""
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)
    stop_row = repo.newest_stop_row(session_id)
    seen = watch_policy(fake_port, fake_host)

    view = await service.continue_session(session_id)

    assert (view.id, view.state, view.continue_until) == (session_id, SessionState.WORK, None)
    assert fake_port.actors[view.actor_name].source_snapshot == stop_row.tag_name
    binding = repo.open_binding(session_id)
    assert binding.source_snapshot_id == stop_row.id
    assert binding.contract_version == repo.get_snapshot(stop_row.id).contract_version
    assert _open_binding_ids(engine, session_id) == [binding.id]
    assert seen == [(view.actor_name, [])]
    assert ("hello", UUID(session_id)) in fake_host.calls
    kinds = {call[2] for call in fake_host.calls if call[0] in ("send", "send_unrecorded")}
    assert not kinds & {"session.start", "session.resume"}


async def test_continue_of_a_work_stop_whose_tag_is_gone_falls_back_to_the_newest_ready_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """AC7 (4g; was: 409): a continue source that is gone falls back to the newest ready row."""
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)
    row = repo.newest_stop_row(session_id)
    _set_row(engine, row.id, state=SnapshotRowState.DELETED)
    del fake_port.snapshots[row.tag_name]
    phase_switch = repo.latest_snapshot(session_id, reason=SnapshotReason.PHASE_SWITCH)

    view = await service.continue_session(session_id)

    assert (view.state, view.continue_until) == (SessionState.WORK, None)
    assert fake_port.actors[view.actor_name].source_snapshot == phase_switch.tag_name


@pytest.mark.parametrize("tag", ["pending", "past_retention"])
async def test_continue_of_a_work_stop_whose_tag_is_unusable_is_409_with_nothing_changed(
    service, repo, snapshots, engine, fake_port, fake_host, tag
):
    """4d AC3: the stop tag gates continue again: still ``pending``, or past its ``retain_until``, is 409 at
    admission."""
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)
    row = repo.newest_stop_row(session_id)
    if tag == "pending":
        fake_port.set_snapshot_readiness(row.tag_name, Readiness.PENDING)
    else:  # the window and the source's stamp are one value (``_stamp_stop``)
        past = utcnow() - timedelta(seconds=1)
        _set_row(engine, row.id, retain_until=past)
        _set_session(engine, session_id, continue_until=past)
    before = repo.get(session_id)

    with pytest.raises((SessionConflict, RetentionOver)):
        await service.continue_session(session_id)

    after = repo.get(session_id)
    assert (after.state, after.version, after.continue_until) == (
        SessionState.STOPPED,
        before.version,
        before.continue_until,
    )
    assert fake_port.count("create") == 0


async def test_continue_past_continue_until_is_410_with_no_port_call(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)
    _set_session(engine, session_id, continue_until=utcnow() - timedelta(seconds=1))

    with pytest.raises(RetentionOver):
        await service.continue_session(session_id)

    assert fake_port.calls == []
    assert repo.get(session_id).state == SessionState.STOPPED


async def test_continue_without_continue_until_is_410_with_no_port_call(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)
    _set_session(engine, session_id, continue_until=None)

    with pytest.raises(RetentionOver):
        await service.continue_session(session_id)

    assert fake_port.calls == []


async def test_continue_from_work_is_409(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)

    with pytest.raises(SessionConflict):
        await service.continue_session(session_id)


async def test_continue_of_a_failed_session_without_stop_reason_is_409(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    session = repo.get(session_id)
    assert repo.transition(session.id, session.version, [SessionState.WORK], SessionState.FAILED)
    _set_session(engine, session_id, continue_until=utcnow() + timedelta(hours=1))

    with pytest.raises(SessionConflict):
        await service.continue_session(session_id)

    assert fake_port.count("create") == 0
    assert repo.get(session_id).state == SessionState.FAILED


async def test_two_concurrent_continues_make_one_create(service, repo, snapshots, engine, fake_port, fake_host):
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)

    results = await asyncio.gather(
        service.continue_session(session_id), service.continue_session(session_id), return_exceptions=True
    )

    assert fake_port.count("create") == 1
    conflicts = [r for r in results if isinstance(r, SessionConflict)]
    assert len(conflicts) == 1
    [winner] = [r for r in results if not isinstance(r, BaseException)]
    assert repo.get(session_id).state == SessionState.WORK
    assert fake_port.count("delete") == 0  # the loser deleted no sandbox
    assert winner.actor_name in fake_port.actors  # the winner's actor and binding survive
    assert repo.open_binding(session_id).actor_name == winner.actor_name
    assert _open_binding_ids(engine, session_id) == [repo.open_binding(session_id).id]


async def test_failed_session_continue_409_then_restore_uses_stop_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """AC3: a failed continue of a work stop answers 409 to continue, and restore retries it from its stop row."""
    session_id = await _failed_continue(service, repo, snapshots, engine, fake_port, fake_host)
    stop_row = repo.newest_stop_row(session_id)
    before = repo.get(session_id)

    with pytest.raises(SessionConflict):
        await service.continue_session(session_id)

    after = repo.get(session_id)
    assert (after.state, after.version) == (SessionState.FAILED, before.version)
    assert fake_port.count("create") == 0

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK
    assert fake_port.count("create") == 1
    assert fake_port.actors[view.actor_name].source_snapshot == stop_row.tag_name
    kinds = {call[2] for call in fake_host.calls if call[0] in ("send", "send_unrecorded")}
    assert not kinds & {"session.start", "session.resume"}


async def test_continue_of_a_failed_continue_is_one_409_not_stopped(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """AR3-7 and S1-3 AC9: continue admits only ``stopped``; a ``failed`` session gets 409 ``not_stopped``."""
    session_id = await _failed_continue(service, repo, snapshots, engine, fake_port, fake_host)

    with pytest.raises(NotStopped):
        await service.continue_session(session_id)

    assert fake_port.count("create") == 0


async def _failed_continue_undeleted(service, repo, snapshots, engine, fake_port, fake_host) -> tuple[str, str]:
    """A continue whose resume failed and whose delete of the new actor failed too: ``failed`` with ``stop_reason``,
    its open binding naming the live, suspended actor of the failed attempt."""
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)
    fake_port.fail("resume", ProviderError("boom"))
    fake_port.fail("delete", ProviderError("boom"))
    view = await service.continue_session(session_id)
    assert view.state == SessionState.FAILED
    assert repo.get(session_id).stop_reason is not None
    binding = repo.open_binding(session_id)
    assert binding is not None and binding.actor_name in fake_port.actors
    _clear(fake_port, fake_host)
    return session_id, binding.actor_name


async def test_restore_of_a_failed_continue_deletes_its_undeleted_actor_first(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """AR3-1: restore of a failed continue first deletes the failed attempt's actor by uid and ends its binding, then
    restores from the stop row."""
    session_id, attempt = await _failed_continue_undeleted(service, repo, snapshots, engine, fake_port, fake_host)
    attempt_uid = fake_port.actors[attempt].uid
    stop_row = repo.newest_stop_row(session_id)

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK
    assert attempt not in fake_port.actors
    assert ("delete", attempt) in fake_port.calls
    assert view.actor_name != attempt
    assert fake_port.count("create") == 1
    assert fake_port.actors[view.actor_name].source_snapshot == stop_row.tag_name
    assert _open_binding_ids(engine, session_id) == [repo.open_binding(session_id).id]
    assert attempt_uid is not None


async def test_restore_of_a_failed_continue_whose_delete_fails_is_503_with_nothing_changed(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """AR3-1: when the failed attempt's actor cannot be deleted, restore answers 503 and changes nothing."""
    session_id, attempt = await _failed_continue_undeleted(service, repo, snapshots, engine, fake_port, fake_host)
    before = repo.get(session_id)
    binding_id = repo.open_binding(session_id).id
    fake_port.fail("delete", ProviderError("still down"), always=True)

    with pytest.raises(CodeMinionsUnavailable):
        await service.restore(session_id)

    after = repo.get(session_id)
    assert (after.state, after.version) == (SessionState.FAILED, before.version)
    assert repo.open_binding(session_id).id == binding_id
    assert attempt in fake_port.actors
    assert fake_port.count("create") == 0


async def test_delete_stop_tag_clears_continue_until(service, repo, snapshots, fake_port, fake_host):
    """AC3: deleting a work stop's tag clears ``continue_until``, so the session can no longer be continued."""
    from codemie.service.codeminions.sessions.stop_tags import delete_stop_tag

    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)
    row = repo.newest_stop_row(session_id)

    assert await delete_stop_tag(repo, snapshots, row) is not None

    assert repo.get(session_id).continue_until is None
    with pytest.raises(RetentionOver):
        await service.continue_session(session_id)
    assert fake_port.count("create") == 0


# --- continue of a stop taken while suspended takes the same path (4d AC3) ------------------------------------------


async def test_continue_of_a_suspend_stop_replaces_from_the_relabelled_row(
    service, repo, snapshots, fake_port, fake_host
):
    session_id = await _suspend_stopped(service, repo, snapshots, fake_port, fake_host)
    relabelled = repo.newest_stop_row(session_id)

    view = await service.continue_session(session_id)

    assert view.state == SessionState.WORK
    assert view.continue_until is None
    assert fake_port.actors[view.actor_name].source_snapshot == relabelled.tag_name
    assert ("hello", UUID(session_id)) in fake_host.calls
    kinds = {call[2] for call in fake_host.calls if call[0] in ("send", "send_unrecorded")}
    assert not kinds & {"session.start", "session.resume"}


async def test_continue_of_a_suspend_stop_with_its_row_not_ready_is_409(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id = await _suspend_stopped(service, repo, snapshots, fake_port, fake_host)
    row = repo.newest_stop_row(session_id)
    _set_row(engine, row.id, state=SnapshotRowState.PENDING)
    fake_port.set_snapshot_readiness(row.tag_name, Readiness.PENDING)

    with pytest.raises(SessionConflict):
        await service.continue_session(session_id)

    assert fake_port.count("create") == 0
    assert repo.get(session_id).state == SessionState.STOPPED


async def test_continue_of_a_suspend_stop_past_retention_is_409(service, repo, snapshots, engine, fake_port, fake_host):
    session_id = await _suspend_stopped(service, repo, snapshots, fake_port, fake_host)
    past = utcnow() - timedelta(seconds=1)  # the window and the source's stamp are one value (``_stamp_stop``)
    _set_row(engine, repo.newest_stop_row(session_id).id, retain_until=past)
    _set_session(engine, session_id, continue_until=past)

    with pytest.raises(RetentionOver):
        await service.continue_session(session_id)

    assert fake_port.count("create") == 0
    assert repo.get(session_id).state == SessionState.STOPPED


UNSERVED_VERSION = 9999


async def test_continue_refuses_unserved_contract_version(service, repo, snapshots, engine, fake_port, fake_host):
    session_id = await _suspend_stopped(service, repo, snapshots, fake_port, fake_host)
    _set_row(engine, repo.newest_stop_row(session_id).id, contract_version=UNSERVED_VERSION)
    before = repo.get(session_id)

    with pytest.raises(SessionConflict):
        await service.continue_session(session_id)

    after = repo.get(session_id)
    assert (after.state, after.version) == (SessionState.STOPPED, before.version)
    assert fake_port.count("create") == 0


async def test_restore_from_stop_row_refuses_unserved_version(service, repo, snapshots, engine, fake_port, fake_host):
    session_id = await _failed_continue(
        service, repo, snapshots, engine, fake_port, fake_host, stopped=_suspend_stopped
    )
    _set_row(engine, repo.newest_stop_row(session_id).id, contract_version=UNSERVED_VERSION)
    before = repo.get(session_id)

    with pytest.raises(SessionConflict):
        await service.restore(session_id)

    after = repo.get(session_id)
    assert (after.state, after.version) == (SessionState.FAILED, before.version)
    assert fake_port.count("create") == 0


async def test_restore_from_an_expired_stop_row_is_409(service, repo, snapshots, engine, fake_port, fake_host):
    session_id = await _failed_continue(
        service, repo, snapshots, engine, fake_port, fake_host, stopped=_suspend_stopped
    )
    _set_row(engine, repo.newest_stop_row(session_id).id, retain_until=utcnow() - timedelta(seconds=1))

    with pytest.raises(SessionConflict):
        await service.restore(session_id)

    assert fake_port.count("create") == 0


async def test_restore_with_an_unready_stop_row_takes_the_older_ready_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """D3 (AC8): a stop row that is not ready is no floor; restore takes the newest ready row of any reason."""
    session_id = await _failed_continue(
        service, repo, snapshots, engine, fake_port, fake_host, stopped=_suspend_stopped
    )
    row = repo.newest_stop_row(session_id)
    _set_row(engine, row.id, state=SnapshotRowState.PENDING)
    fake_port.set_snapshot_readiness(row.tag_name, Readiness.PENDING)
    older = repo.newest_restorable(session_id)
    assert older is not None and older.id != row.id

    view = await service.restore(session_id)

    assert fake_port.actors[view.actor_name].source_snapshot == older.tag_name


async def test_restore_of_a_continued_session_from_its_stop_row_past_the_old_window(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """CR-004 / AC8: a continued session that lost its actor with no newer snapshot has its stop row as the restore
    source; the continue ended the window, so past the row's old ``retain_until`` the restore still takes it."""
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)
    view = await service.continue_session(session_id)
    del fake_port.actors[view.actor_name]
    stop_row = repo.newest_stop_row(session_id)
    _set_row(engine, stop_row.id, retain_until=utcnow() - timedelta(seconds=1))
    _clear(fake_port, fake_host)

    restored = await service.restore(session_id)

    assert restored.state == SessionState.WORK
    assert fake_port.actors[restored.actor_name].source_snapshot == stop_row.tag_name


# --- 4g AC7, AC8: the restore check reads the continue source of any reason ----------------------------------------


async def _continued_from_a_fallback(
    service, repo, snapshots, fake_port, fake_host
) -> tuple[str, CodeMinionsSessionSnapshot]:
    """A stop whose snapshot failed, so the stop stamped the older ``phase_switch`` row as the continue source;
    continued from it, then the actor is lost before any newer snapshot: that row is the newest ready row."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    fake_port.fail("snapshot", ProviderError("tag failed"))
    await snapshots.checkpoint_done(actor)
    session = repo.get(session_id)
    assert repo.record_hello(repo.open_binding(session_id).id, session.version, supports_files=False)
    await snapshots.session_stopped(actor)
    source = repo.continue_source(session_id)
    assert source.reason == SnapshotReason.PHASE_SWITCH
    view = await service.continue_session(session_id)
    del fake_port.actors[view.actor_name]
    assert repo.newest_restorable(session_id).id == source.id
    _clear(fake_port, fake_host)
    return session_id, repo.get_snapshot(source.id)


async def test_restore_inside_the_window_accepts_the_stamped_fallback_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, source = await _continued_from_a_fallback(service, repo, snapshots, fake_port, fake_host)
    assert source.retain_until > utcnow()

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK
    assert fake_port.actors[view.actor_name].source_snapshot == source.tag_name


async def test_restore_of_a_continued_session_takes_the_row_its_stop_stamped_past_that_old_window(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """CR-004 / AC8: a continue ends the window, so the stamp the stop left on its source no longer binds a session
    in ``work``: past it, a lost actor still restores from that newest ready row."""
    session_id, source = await _continued_from_a_fallback(service, repo, snapshots, fake_port, fake_host)
    _set_row(engine, source.id, retain_until=utcnow() - timedelta(seconds=1))

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK
    assert fake_port.actors[view.actor_name].source_snapshot == source.tag_name


async def test_restore_takes_an_unstamped_stop_row_that_turned_ready_after_its_stop(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """CR-002: a stop row that was still uncertain at the ``-> stopped`` write was never stamped; once it reads
    ``ready`` it is no continue source, so restore takes it rather than refusing it as past retention."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = repo.latest_snapshot(session_id, reason=SnapshotReason.PHASE_SWITCH)
    _set_row(engine, row.id, reason=SnapshotReason.STOP, retain_until=None)
    del fake_port.actors[actor]

    view = await service.restore(session_id)

    assert view.state == SessionState.WORK
    assert fake_port.actors[view.actor_name].source_snapshot == row.tag_name


async def test_continue_rereads_an_uncertain_source_and_restores_from_it(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """CR-003: the continue source is re-read when ``uncertain`` too; its tag reads ready, so continue restores from
    it and not from an older ready row."""
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)
    source = repo.continue_source(session_id)
    _set_row(engine, source.id, state=SnapshotRowState.UNCERTAIN)

    view = await service.continue_session(session_id)

    assert view.state == SessionState.WORK
    assert fake_port.actors[view.actor_name].source_snapshot == source.tag_name
    assert repo.get_snapshot(source.id).state == SnapshotRowState.READY


async def test_continue_whose_source_stays_uncertain_is_409_with_nothing_changed(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """CR-003: a source whose re-read fails stays ``uncertain`` and is treated like ``pending`` (409), never
    replaced by an older ready row."""
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)
    source = repo.continue_source(session_id)
    _set_row(engine, source.id, state=SnapshotRowState.UNCERTAIN)
    fake_port.fail("get_snapshot", ProviderError("read failed"), always=True)
    before = repo.get(session_id)

    with pytest.raises(SessionConflict):
        await service.continue_session(session_id)

    after = repo.get(session_id)
    assert (after.state, after.version, after.continue_until) == (
        SessionState.STOPPED,
        before.version,
        before.continue_until,
    )
    assert fake_port.count("create") == 0


async def test_restore_from_a_non_stop_row_refuses_unserved_version_with_nothing_changed(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """The served-version check applies to any restore source, not only a stop row."""
    session_id, source = await _continued_from_a_fallback(service, repo, snapshots, fake_port, fake_host)
    _set_row(engine, source.id, contract_version=UNSERVED_VERSION)
    before = repo.get(session_id)

    with pytest.raises(SessionConflict):
        await service.restore(session_id)

    after = repo.get(session_id)
    assert (after.state, after.version) == (SessionState.WORK, before.version)
    assert fake_port.count("create") == 0


# --- off the event loop (AR-8) --------------------------------------------------------------------------------------


async def test_restore_keeps_db_work_off_the_loop(service, repo, snapshots, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    del fake_port.actors[actor]

    with watch_loop() as guard:
        view = await service.restore(session_id)

    guard.assert_clean()
    assert view.state == SessionState.WORK


async def test_continue_keeps_db_work_off_the_loop(service, repo, snapshots, fake_port, fake_host):
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)

    with watch_loop() as guard:
        view = await service.continue_session(session_id)

    guard.assert_clean()
    assert view.state == SessionState.WORK


# --- egress policy admission (AC8) ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("CODEMINIONS_GATEWAY_BASE_URL", "https://10.0.0.5"),
        ("CODEMINIONS_LLM_BASE_URL", "https://gateway.example.invalid"),
    ],
)
async def test_restore_with_an_invalid_egress_policy_is_503_with_no_create_and_no_change(
    service, repo, snapshots, fake_port, fake_host, monkeypatch, setting, value
):
    session_id, old = await _in_work(service, repo, snapshots, fake_port, fake_host)
    del fake_port.actors[old]
    version = repo.get(session_id).version
    monkeypatch.setattr(config, setting, value)

    with pytest.raises(CodeMinionsUnavailable):
        await service.restore(session_id)

    assert fake_port.count("create") == 0
    assert fake_host.calls == []
    assert repo.get(session_id).version == version


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("CODEMINIONS_GATEWAY_BASE_URL", ""),
        ("CODEMINIONS_LLM_BASE_URL", "https://gateway.example.invalid"),
    ],
)
async def test_continue_with_an_invalid_egress_policy_is_503_with_no_create_and_stays_stopped(
    service, repo, snapshots, fake_port, fake_host, monkeypatch, setting, value
):
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)
    monkeypatch.setattr(config, setting, value)

    with pytest.raises(CodeMinionsUnavailable):
        await service.continue_session(session_id)

    assert fake_port.count("create") == 0
    assert fake_host.calls == []
    assert repo.get(session_id).state == SessionState.STOPPED
    assert repo.get(session_id).continue_until is not None


async def test_start_continue_restore_answer_503_for_http(service, repo, snapshots, fake_port, fake_host, monkeypatch):
    """AC7: with the allow-http setting off, an http egress URL refuses start, continue and restore (503)."""
    session_id, old = await _in_work(service, repo, snapshots, fake_port, fake_host)
    stopped_id = await _stopped(service, repo, snapshots, fake_port, fake_host)
    del fake_port.actors[old]
    monkeypatch.setattr(config, "CODEMINIONS_GATEWAY_BASE_URL", "http://gateway.example.invalid")
    monkeypatch.setattr(config, "CODEMINIONS_ALLOW_HTTP_EGRESS", False)
    creates = fake_port.count("create")

    with pytest.raises(CodeMinionsUnavailable):
        await service.start(USER, StartRequest("task", {}))
    with pytest.raises(CodeMinionsUnavailable):
        await service.continue_session(stopped_id)
    with pytest.raises(CodeMinionsUnavailable):
        await service.restore(session_id)

    assert fake_port.count("create") == creates
