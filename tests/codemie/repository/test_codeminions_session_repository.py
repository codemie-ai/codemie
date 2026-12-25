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

"""The guarded CodeMinions session repository against a real (sqlite) database.

After every repository call the marker invariant is checked: ``snapshot_in_progress`` is set iff the session has a
``taking`` row, it points at that row, and ``snapshot_step``/``step_since`` are set iff the marker is, except in the
``session.stop`` step, which has no marker; the four step fields are set together, never in ``stopped``/``failed``,
and ``step_message_id`` is the live control row's id.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.dialects import postgresql
from sqlmodel import Session, SQLModel, select

from codemie.repository.caller_snapshot import CallerRows, caller_snapshot_statement
from codemie.repository.codeminions_session_repository import BindActor, Cutoffs, RowEnd, SnapshotStart
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository, restart_step_clock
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
    SnapshotStep,
    OutboxState,
    utcnow,
)
from codemie.rest_api.models.settings import CredentialValues, Settings
from codemie.rest_api.models.user_management import UserDB
from codemie_tools.base.models import CredentialTypes
from codemie.service.codeminions.channel.outbox import (
    AGENT_KIND,
    CHECKPOINT_KIND,
    CONTROL_KINDS,
    INTERRUPT_KIND,
    STOP_KIND,
    ControlMessage,
    agent_message,
    agent_message_id,
    checkpoint_retry_message_id,
    control_message_id,
    interrupt_message_id,
    stop_step_message_id,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.service.codeminions._support.admission import no_admit

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
]


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine, admit=no_admit)


def assert_marker_invariant(engine) -> None:
    with Session(engine) as db:
        for row in db.exec(select(CodeMinionsSession)).all():
            taking = db.exec(
                select(CodeMinionsSessionSnapshot).where(
                    CodeMinionsSessionSnapshot.session_id == row.id,
                    CodeMinionsSessionSnapshot.state == SnapshotRowState.TAKING,
                )
            ).all()
            assert (row.snapshot_in_progress is not None) == bool(taking), row
            if taking:
                assert row.snapshot_in_progress == taking[0].id
            if row.step_kind != STOP_KIND:  # the stop step is the one step without a marker
                assert (row.snapshot_step is not None) == (row.snapshot_in_progress is not None)
                assert (row.step_since is not None) == (row.snapshot_in_progress is not None)
            _assert_step_invariant(db, row, taking[0] if taking else None)


def _assert_step_invariant(db, row: CodeMinionsSession, marker_row: CodeMinionsSessionSnapshot | None) -> None:
    """The four step fields are all set or all null, never in ``stopped``/``failed``; ``step_kind`` names the marker
    row's step and ``step_message_id`` is its live control row (the newest one, or the derived id before any)."""
    step = (row.step_kind, row.step_message_id, row.step_since, row.snapshot_step)
    assert all(v is None for v in step) or all(v is not None for v in step), row
    if row.state in (SessionState.STOPPED, SessionState.FAILED):
        assert row.step_kind is None, row
    if row.step_kind == STOP_KIND:
        # The stop step has no marker and no row: its control row is the session.stop row without a snapshot.
        assert marker_row is None, row
        control = db.exec(
            select(CodeMinionsOutboxMessage).where(
                CodeMinionsOutboxMessage.session_id == row.id,
                CodeMinionsOutboxMessage.message_id == row.step_message_id,
            )
        ).one()
        assert (control.kind, control.snapshot_id) == (STOP_KIND, None), row
        return
    if marker_row is None:
        assert row.step_kind is None, row
        return
    assert row.step_kind == CHECKPOINT_KIND, row
    control = db.exec(
        select(CodeMinionsOutboxMessage)
        .where(
            CodeMinionsOutboxMessage.session_id == row.id,
            CodeMinionsOutboxMessage.snapshot_id == marker_row.id,
            CodeMinionsOutboxMessage.kind.in_(CONTROL_KINDS),
        )
        .order_by(CodeMinionsOutboxMessage.ordinal.desc())
    ).first()
    live_id = control.message_id if control is not None else control_message_id(marker_row.id)
    assert row.step_message_id == live_id, row


def _outbox(engine) -> list[CodeMinionsOutboxMessage]:
    with Session(engine) as db:
        return list(db.exec(select(CodeMinionsOutboxMessage).order_by(CodeMinionsOutboxMessage.ordinal)).all())


def _raw(engine, model, row_id):
    with Session(engine) as db:
        return db.get(model, row_id)


def _age(engine, session_id: str, **columns) -> None:
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(**columns))
        db.commit()


def _new(repo, engine, actor_name: str = "cm-a") -> CodeMinionsSession:
    created = repo.insert_session(user_id="u1", task="do it", configuration={"k": "v"}, actor_name=actor_name)
    assert_marker_invariant(engine)
    return created


def _in_work(repo, engine, actor_name: str = "cm-a") -> CodeMinionsSession:
    created = _new(repo, engine, actor_name)
    assert repo.transition(created.id, created.version, [SessionState.STARTING], SessionState.WORK, phase="work")
    assert_marker_invariant(engine)
    return repo.get(created.id)


# --- insert, reads and bindings -------------------------------------------------------------------------------------


def test_insert_session_writes_session_and_binding(repo, engine):
    created = _new(repo, engine)

    assert created.state == SessionState.STARTING
    assert created.phase == SessionPhase.SETUP
    assert created.version == 1
    binding = repo.binding(created.id)
    assert binding.actor_name == "cm-a"
    assert binding.actor_uid is None
    assert repo.binding_by_actor("cm-a").session_id == created.id
    assert repo.binding_by_actor("cm-missing") is None
    assert repo.get(created.id).task == "do it"
    assert repo.get("missing") is None


def test_insert_binding_alone(repo, engine):
    created = repo.insert_session(user_id="u1", task="t", configuration={})
    assert repo.binding(created.id) is None

    repo.insert_binding(created.id, "cm-b")
    assert_marker_invariant(engine)

    assert repo.binding(created.id).actor_name == "cm-b"


def test_list_filters_by_user(repo, engine):
    first = repo.insert_session(user_id="u1", task="t1", configuration={})
    repo.insert_session(user_id="u2", task="t2", configuration={})

    assert {s.task for s in repo.list()} == {"t1", "t2"}
    assert [s.id for s in repo.list(user_id="u1")] == [first.id]


def _bind(repo, created, uid="uid-1", template="tpl", state=SessionState.STARTING, version=None, binding_id=None):
    binding_id = binding_id or repo.binding(created.id).id
    version = created.version if version is None else version
    return repo.bind_actor(created.id, BindActor(version, state, binding_id, uid, template))


def _add_snapshot(engine, session_id, state, reason=SnapshotReason.PHASE_SWITCH, taken_at=None, **fields):
    with Session(engine) as db:
        row = CodeMinionsSessionSnapshot(
            session_id=session_id,
            tag_name=f"tag-{uuid.uuid4().hex}",
            reason=reason,
            state=state,
            taken_at=taken_at or utcnow(),
            **fields,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id


def test_bind_actor_is_guarded_on_state_and_version(repo, engine):
    created = _new(repo, engine)

    assert _bind(repo, created) is True
    assert_marker_invariant(engine)
    assert _bind(repo, created, uid="uid-2", template="tpl2") is False

    stored = repo.get(created.id)
    assert stored.template == "tpl"
    assert stored.version == created.version + 1
    assert repo.binding(created.id).actor_uid == "uid-1"


def test_bind_actor_loses_outside_expected_state(repo, engine):
    created = _new(repo, engine)
    binding_id = repo.binding(created.id).id
    assert repo.transition(created.id, 1, [SessionState.STARTING], SessionState.STOPPING)

    assert _bind(repo, created, version=2, binding_id=binding_id) is False
    assert _bind(repo, created, version=2, binding_id=binding_id, state=SessionState.RESUMING) is False
    assert_marker_invariant(engine)
    assert repo.binding(created.id).actor_uid is None


def test_bind_actor_in_resuming_binds_new_binding_and_ends_the_others(repo, engine):
    created = _in_work(repo, engine)
    assert repo.transition(created.id, created.version, [SessionState.WORK], SessionState.RESUMING)
    resuming = repo.get(created.id)
    new_binding = repo.insert_binding(created.id, "cm-new")

    assert _bind(repo, resuming, uid="uid-new", template="t2", state=SessionState.RESUMING, binding_id=new_binding.id)

    assert repo.binding_by_actor("cm-a") is None
    assert repo.binding_by_actor("cm-new").actor_uid == "uid-new"
    assert repo.open_binding(created.id).id == new_binding.id
    stored = repo.get(created.id)
    assert stored.template == "t2"
    assert stored.version == resuming.version + 1


def test_bind_actor_with_a_losing_version_leaves_other_bindings_open(repo, engine):
    created = _in_work(repo, engine)
    assert repo.transition(created.id, created.version, [SessionState.WORK], SessionState.RESUMING)
    resuming = repo.get(created.id)
    new_binding = repo.insert_binding(created.id, "cm-new")

    assert not _bind(
        repo, resuming, state=SessionState.RESUMING, version=resuming.version - 1, binding_id=new_binding.id
    )

    assert repo.binding_by_actor("cm-a") is not None
    assert repo.binding_by_actor("cm-new").actor_uid is None


def test_bind_actor_with_a_foreign_binding_writes_nothing(repo, engine):
    created = _new(repo, engine)
    other = _new(repo, engine, actor_name="cm-other")

    assert _bind(repo, created, binding_id=repo.binding(other.id).id) is False

    assert repo.get(created.id).version == created.version
    assert repo.binding(other.id).actor_uid is None


def test_binding_by_actor_ignores_an_ended_binding(repo, engine):
    created = _new(repo, engine)
    assert repo.binding_by_actor("cm-a") is not None

    repo.end_binding(created.id)

    assert repo.binding_by_actor("cm-a") is None


def test_open_binding_and_end_binding_by_id(repo, engine):
    created = _new(repo, engine)
    first = repo.binding(created.id)
    assert repo.open_binding(created.id).id == first.id
    assert repo.open_binding("missing") is None

    assert repo.end_binding_by_id(first.id) is True
    assert repo.end_binding_by_id(first.id) is False
    assert repo.open_binding(created.id) is None


def test_newest_restorable_and_newest_stop_row(repo, engine):
    created = _new(repo, engine)
    t0 = utcnow()
    _add_snapshot(engine, created.id, SnapshotRowState.READY, taken_at=t0 - timedelta(minutes=3))
    newest = _add_snapshot(engine, created.id, SnapshotRowState.READY, taken_at=t0 - timedelta(minutes=2))
    _add_snapshot(engine, created.id, SnapshotRowState.UNCERTAIN, taken_at=t0 - timedelta(minutes=1))
    old_stop = _add_snapshot(
        engine, created.id, SnapshotRowState.READY, SnapshotReason.STOP, taken_at=t0 - timedelta(minutes=4)
    )
    assert repo.newest_restorable(created.id).id == newest
    assert repo.newest_stop_row(created.id).id == old_stop
    new_stop = _add_snapshot(
        engine, created.id, SnapshotRowState.UNCERTAIN, SnapshotReason.STOP, taken_at=t0 - timedelta(seconds=5)
    )
    assert repo.newest_stop_row(created.id).id == new_stop
    assert repo.newest_restorable("missing") is None
    assert repo.newest_stop_row("missing") is None


# --- restore source (AC9) -------------------------------------------------------------------------------------------

_STOP_POSITION = {"transcript_generation": 2, "transcript_seq": 41}


def test_holds_transcript_position():
    row = CodeMinionsSessionSnapshot(session_id="s", tag_name="t", reason="interval")
    assert row.holds_transcript_position() is False
    row.transcript_generation, row.transcript_seq = 2, 41
    assert row.holds_transcript_position() is True


def test_newest_restorable_without_a_stop_row_is_the_newest_ready_row(repo, engine):
    created = _new(repo, engine)
    t0 = utcnow()
    _add_snapshot(engine, created.id, SnapshotRowState.READY, taken_at=t0 - timedelta(minutes=3))
    newest = _add_snapshot(engine, created.id, SnapshotRowState.READY, taken_at=t0 - timedelta(minutes=2))
    _add_snapshot(engine, created.id, SnapshotRowState.UNCERTAIN, taken_at=t0 - timedelta(minutes=1))

    assert repo.newest_restorable(created.id).id == newest
    assert repo.newest_restorable("missing") is None


def test_newest_restorable_takes_the_newest_ready_row_of_any_reason(repo, engine):
    """D3: a stop row does not bound restore; the newest ready row wins whatever its reason."""
    created = _new(repo, engine)
    t0 = utcnow()
    _add_snapshot(engine, created.id, SnapshotRowState.READY, SnapshotReason.PHASE_SWITCH, t0 - timedelta(minutes=5))
    _add_snapshot(engine, created.id, SnapshotRowState.READY, SnapshotReason.STOP, t0 - timedelta(minutes=4))
    stop = _add_snapshot(
        engine, created.id, SnapshotRowState.READY, SnapshotReason.STOP, t0 - timedelta(minutes=3), **_STOP_POSITION
    )

    assert repo.newest_restorable(created.id).id == stop

    after = _add_snapshot(engine, created.id, SnapshotRowState.READY, SnapshotReason.PHASE_SWITCH, t0)
    _add_snapshot(engine, created.id, SnapshotRowState.FAILED, taken_at=t0 + timedelta(minutes=1))

    assert repo.newest_restorable(created.id).id == after


def test_newest_restorable_after_a_failed_stop_row_is_the_older_ready_row(repo, engine):
    """D3 (AC8): a failed or forced stop row no longer bounds restore; an older ready row stays restorable."""
    created = _new(repo, engine)
    t0 = utcnow()
    _add_snapshot(engine, created.id, SnapshotRowState.READY, SnapshotReason.PHASE_SWITCH, t0 - timedelta(minutes=2))
    older = _add_snapshot(engine, created.id, SnapshotRowState.READY, taken_at=t0 - timedelta(minutes=1))
    _add_snapshot(engine, created.id, SnapshotRowState.FAILED, SnapshotReason.STOP, t0)

    assert repo.newest_restorable(created.id).id == older


def test_newest_restorable_falls_back_to_an_older_ready_row_once_newer_ones_are_deleted(repo, engine):
    created = _new(repo, engine)
    t0 = utcnow()
    oldest = _add_snapshot(
        engine, created.id, SnapshotRowState.READY, SnapshotReason.PHASE_SWITCH, t0 - timedelta(minutes=5)
    )
    middle = _add_snapshot(engine, created.id, SnapshotRowState.READY, SnapshotReason.STOP, t0 - timedelta(minutes=2))
    newest = _add_snapshot(engine, created.id, SnapshotRowState.READY, SnapshotReason.STOP, t0 - timedelta(minutes=1))

    assert repo.newest_restorable(created.id).id == newest
    with Session(engine) as db:
        db.delete(db.get(CodeMinionsSessionSnapshot, newest))
        db.commit()
    assert repo.newest_restorable(created.id).id == middle
    with Session(engine) as db:
        db.delete(db.get(CodeMinionsSessionSnapshot, middle))
        db.commit()
    assert repo.newest_restorable(created.id).id == oldest


def test_newest_restorable_breaks_a_taken_at_tie_by_id(repo, engine):
    created = _new(repo, engine)
    t0 = utcnow()
    stop = _add_snapshot(engine, created.id, SnapshotRowState.READY, SnapshotReason.STOP, t0, **_STOP_POSITION)
    same_instant = [_add_snapshot(engine, created.id, SnapshotRowState.READY, taken_at=t0) for _ in range(4)]

    assert repo.newest_restorable(created.id).id == max([stop, *same_instant])


def test_list_snapshots_filters_by_session_and_state(repo, engine):
    first = _new(repo, engine)
    second = _new(repo, engine, actor_name="cm-b")
    ready = _add_snapshot(engine, first.id, SnapshotRowState.READY)
    uncertain = _add_snapshot(engine, first.id, SnapshotRowState.UNCERTAIN)
    other = _add_snapshot(engine, second.id, SnapshotRowState.READY)

    assert {r.id for r in repo.list_snapshots()} == {ready, uncertain, other}
    assert {r.id for r in repo.list_snapshots(session_id=first.id)} == {ready, uncertain}
    assert {r.id for r in repo.list_snapshots(state=SnapshotRowState.READY)} == {ready, other}
    assert [r.id for r in repo.list_snapshots(session_id=first.id, state=SnapshotRowState.UNCERTAIN)] == [uncertain]


def test_end_binding_stamps_ended_at_once(repo, engine):
    created = _new(repo, engine)

    assert repo.end_binding(created.id) is True
    assert repo.end_binding(created.id) is False
    assert_marker_invariant(engine)
    assert repo.binding(created.id).ended_at is not None


# --- transition -----------------------------------------------------------------------------------------------------


def test_two_transitions_with_the_same_version_exactly_one_wins(repo, engine):
    created = _new(repo, engine)

    results = [
        repo.transition(created.id, created.version, [SessionState.STARTING], SessionState.STOPPING),
        repo.transition(created.id, created.version, [SessionState.STARTING], SessionState.FAILED),
    ]
    assert_marker_invariant(engine)

    assert results == [True, False]
    stored = repo.get(created.id)
    assert stored.state == SessionState.STOPPING
    assert stored.version == created.version + 1


def test_transition_stamps_state_since_and_applies_fields(repo, engine):
    created = _new(repo, engine)
    _age(engine, created.id, state_since=utcnow() - timedelta(hours=1))

    assert repo.transition(created.id, 1, [SessionState.STARTING], SessionState.STOPPING, stop_reason="admin")
    assert_marker_invariant(engine)

    stored = repo.get(created.id)
    assert stored.stop_reason == "admin"
    assert stored.state_since > utcnow() - timedelta(minutes=1)


def test_transition_loses_when_state_not_in_from_states(repo, engine):
    stored = _in_work(repo, engine)

    assert repo.transition(stored.id, stored.version, [SessionState.SUSPENDED], SessionState.STOPPING) is False
    assert_marker_invariant(engine)
    assert repo.get(stored.id).state == SessionState.WORK


def test_transition_loses_while_a_step_is_live(repo, engine):
    stored = _in_work(repo, engine)
    assert repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1")
    fresh = repo.get(stored.id)

    assert repo.transition(fresh.id, fresh.version, [SessionState.WORK], SessionState.STOPPING) is False
    assert_marker_invariant(engine)
    assert repo.get(fresh.id).state == SessionState.WORK


@pytest.mark.parametrize("from_state", [SessionState.SUSPENDED, SessionState.STOPPED, SessionState.FAILED])
def test_transition_refuses_resuming_and_resuming_to_work_for_revoked_row(repo, engine, from_state):
    created = _in_work(repo, engine)
    _age(engine, created.id, state=from_state, version=5)
    assert repo.revoke(created.id)

    # A revoked row is never revived: entering resuming loses like a version race.
    assert repo.transition(created.id, 5, [from_state], SessionState.RESUMING) is False
    stored = repo.get(created.id)
    assert (stored.state, stored.version) == (from_state, 5)

    # A revoked row already in resuming cannot go back to work, but may still fail.
    _age(engine, created.id, state=SessionState.RESUMING)
    assert repo.transition(created.id, 5, [SessionState.RESUMING], SessionState.WORK) is False
    assert repo.get(created.id).state == SessionState.RESUMING
    assert repo.transition(created.id, 5, [SessionState.RESUMING], SessionState.FAILED) is True
    assert repo.get(created.id).state == SessionState.FAILED


def test_transition_still_revives_a_row_that_is_not_revoked(repo, engine):
    created = _in_work(repo, engine)
    _age(engine, created.id, state=SessionState.SUSPENDED, version=5)

    assert repo.transition(created.id, 5, [SessionState.SUSPENDED], SessionState.RESUMING) is True
    assert repo.transition(created.id, 6, [SessionState.RESUMING], SessionState.WORK) is True
    assert repo.get(created.id).state == SessionState.WORK


def _seed_position(engine, session_id: str, generation: int = 3, stored_seq: int = 41) -> None:
    with Session(engine) as db:
        db.add(
            CodeMinionsChannelPosition(
                session_id=session_id, generation=generation, stream="s", stored_seq=stored_seq, acked_seq=0
            )
        )
        db.commit()


def _position(engine, session_id: str) -> CodeMinionsChannelPosition:
    with Session(engine) as db:
        return db.exec(
            select(CodeMinionsChannelPosition).where(CodeMinionsChannelPosition.session_id == session_id)
        ).one()


@pytest.mark.parametrize("from_state", [SessionState.SUSPENDED, SessionState.WORK])
def test_transition_into_resuming_retires_the_channel_position(repo, engine, from_state):
    created = _in_work(repo, engine)
    _seed_position(engine, created.id)
    _age(engine, created.id, state=from_state, version=5)

    assert repo.transition(created.id, 5, [from_state], SessionState.RESUMING) is True

    position = _position(engine, created.id)
    assert (position.retired_generation, position.retired_seq) == (3, 41)


def test_leaving_resuming_does_not_move_the_retire_mark(repo, engine):
    created = _in_work(repo, engine)
    _seed_position(engine, created.id)
    _age(engine, created.id, state=SessionState.SUSPENDED, version=5)
    assert repo.transition(created.id, 5, [SessionState.SUSPENDED], SessionState.RESUMING) is True
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsChannelPosition)
            .where(CodeMinionsChannelPosition.session_id == created.id)
            .values(generation=4, stored_seq=99)
        )
        db.commit()

    assert repo.transition(created.id, 6, [SessionState.RESUMING], SessionState.WORK) is True

    position = _position(engine, created.id)
    assert (position.retired_generation, position.retired_seq) == (3, 41)


def test_transition_refuses_an_edge_outside_the_state_machine(repo, engine):
    created = _new(repo, engine)

    with pytest.raises(ValueError):
        repo.transition(created.id, 1, [SessionState.STARTING], SessionState.SUSPENDED)
    assert repo.get(created.id).state == SessionState.STARTING


# --- begin_snapshot / accept_reply / end_snapshot -------------------------------------------------------------------


def test_two_begin_snapshots_leave_one_taking_row(repo, engine):
    stored = _in_work(repo, engine)

    first = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1")
    assert_marker_invariant(engine)
    second = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-2")
    assert_marker_invariant(engine)

    assert first is not None
    assert second is None
    with Session(engine) as db:
        rows = db.exec(select(CodeMinionsSessionSnapshot)).all()
    assert [(r.id, r.state, r.tag_name) for r in rows] == [(first, SnapshotRowState.TAKING, "tag-1")]


def test_begin_snapshot_loses_while_a_marker_is_set_even_with_a_fresh_version(repo, engine):
    stored = _in_work(repo, engine)
    assert repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1")

    fresh = repo.get(stored.id)
    assert repo.begin_snapshot(fresh.id, fresh.version, SnapshotReason.SUSPEND, "tag-2") is None
    assert_marker_invariant(engine)


def test_begin_snapshot_sets_marker_host(repo, engine):
    stored = _in_work(repo, engine)

    snapshot_id = repo.begin_snapshot(
        stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1", SnapshotStart(template_name="tpl")
    )
    assert_marker_invariant(engine)

    session = repo.get(stored.id)
    assert session.snapshot_in_progress == snapshot_id
    assert session.snapshot_step == SnapshotStep.HOST
    assert session.version == stored.version + 1
    row = _raw(engine, CodeMinionsSessionSnapshot, snapshot_id)
    assert row.reason == SnapshotReason.PHASE_SWITCH
    assert row.template_name == "tpl"


def test_begin_snapshot_moves_state_and_phase_at_setup_done(repo, engine):
    created = _new(repo, engine)

    snapshot_id = repo.begin_snapshot(
        created.id,
        created.version,
        SnapshotReason.PHASE_SWITCH,
        "tag-1",
        SnapshotStart(to_state=SessionState.WORK, phase=SessionPhase.WORK),
    )
    assert_marker_invariant(engine)

    session = repo.get(created.id)
    assert snapshot_id is not None
    assert (session.state, session.phase) == (SessionState.WORK, SessionPhase.WORK)


def test_begin_snapshot_applies_extra_fields_in_the_same_guarded_update(repo, engine):
    stored = _in_work(repo, engine)

    snapshot_id = repo.begin_snapshot(
        stored.id,
        stored.version,
        SnapshotReason.STOP,
        "tag-1",
        SnapshotStart(to_state=SessionState.STOPPING),
        stop_reason="admin",
    )
    assert_marker_invariant(engine)

    session = repo.get(stored.id)
    assert snapshot_id is not None
    assert (session.state, session.stop_reason) == (SessionState.STOPPING, "admin")


def test_begin_snapshot_lost_guard_leaves_extra_fields_unwritten(repo, engine):
    stored = _in_work(repo, engine)

    assert repo.begin_snapshot(stored.id, stored.version + 7, SnapshotReason.STOP, "tag-1", stop_reason="admin") is None

    assert repo.get(stored.id).stop_reason is None


def test_begin_snapshot_refuses_a_state_move_outside_the_state_machine(repo, engine):
    created = _new(repo, engine)

    with pytest.raises(ValueError):
        repo.begin_snapshot(
            created.id, created.version, SnapshotReason.SUSPEND, "tag-1", SnapshotStart(to_state="suspended")
        )
    assert_marker_invariant(engine)


def test_accept_reply_moves_host_to_backend_once(repo, engine):
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1")
    _age(engine, stored.id, step_since=utcnow() - timedelta(hours=1))

    assert repo.accept_reply(stored.id, snapshot_id) is True
    assert_marker_invariant(engine)
    assert repo.accept_reply(stored.id, snapshot_id) is False
    assert repo.accept_reply(stored.id, "other") is False

    session = repo.get(stored.id)
    assert session.snapshot_step == SnapshotStep.BACKEND
    assert session.step_since > utcnow() - timedelta(minutes=1)


def test_end_snapshot_clears_marker_and_records_row_and_state(repo, engine):
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(
        stored.id, stored.version, SnapshotReason.SUSPEND, "tag-1", SnapshotStart(to_state=SessionState.SUSPENDING)
    )
    assert repo.accept_reply(stored.id, snapshot_id)

    assert repo.end_step(
        stored.id,
        control_message_id(snapshot_id),
        SessionState.SUSPENDED,
        RowEnd(snapshot_id, SnapshotRowState.READY, "uid-1"),
    )
    assert_marker_invariant(engine)
    assert (
        repo.end_step(
            stored.id,
            control_message_id(snapshot_id),
            SessionState.SUSPENDED,
            RowEnd(snapshot_id, SnapshotRowState.FAILED, None),
        )
        is False
    )

    session = repo.get(stored.id)
    assert session.state == SessionState.SUSPENDED
    assert session.snapshot_in_progress is None
    row = _raw(engine, CodeMinionsSessionSnapshot, snapshot_id)
    assert (row.state, row.uid) == (SnapshotRowState.READY, "uid-1")


def test_end_snapshot_may_keep_the_state(repo, engine):
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1")
    before = repo.get(stored.id)

    assert repo.end_step(
        stored.id,
        control_message_id(snapshot_id),
        SessionState.WORK,
        RowEnd(snapshot_id, SnapshotRowState.FAILED, None),
    )
    assert_marker_invariant(engine)

    session = repo.get(stored.id)
    assert session.state == SessionState.WORK
    assert session.state_since == before.state_since
    assert session.version == before.version + 1
    assert _raw(engine, CodeMinionsSessionSnapshot, snapshot_id).uid is None


def test_end_snapshot_refuses_an_edge_outside_the_state_machine(repo, engine):
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1")

    with pytest.raises(ValueError):
        repo.end_step(
            stored.id,
            control_message_id(snapshot_id),
            SessionState.STARTING,
            RowEnd(snapshot_id, SnapshotRowState.READY, "u"),
        )
    assert_marker_invariant(engine)
    assert repo.get(stored.id).snapshot_in_progress == snapshot_id


# --- take_over ------------------------------------------------------------------------------------------------------


def _both(cutoff) -> Cutoffs:
    return Cutoffs(step=cutoff, start=cutoff)


def test_take_over_wins_once_on_an_expired_marker(repo, engine):
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1")
    _age(engine, stored.id, step_since=utcnow() - timedelta(minutes=10))
    before = repo.get(stored.id)
    cutoff = utcnow() - timedelta(minutes=5)

    assert repo.take_over(stored.id, _both(cutoff)) is True
    assert_marker_invariant(engine)
    assert repo.take_over(stored.id, _both(cutoff)) is False

    session = repo.get(stored.id)
    assert session.snapshot_in_progress == snapshot_id
    assert session.step_since > cutoff
    assert session.version == before.version + 1


def test_take_over_leaves_a_live_marker(repo, engine):
    stored = _in_work(repo, engine)
    repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1")

    assert repo.take_over(stored.id, _both(utcnow() - timedelta(minutes=5))) is False
    assert_marker_invariant(engine)


@pytest.mark.parametrize("state", [SessionState.RESUMING, SessionState.STOPPING])
def test_take_over_wins_once_on_an_expired_unmarked_state(repo, engine, state):
    stored = _in_work(repo, engine)
    _age(engine, stored.id, state=state, state_since=utcnow() - timedelta(minutes=10))
    cutoff = utcnow() - timedelta(minutes=5)

    assert repo.take_over(stored.id, _both(cutoff)) is True
    assert_marker_invariant(engine)
    assert repo.take_over(stored.id, _both(cutoff)) is False
    assert repo.get(stored.id).state_since > cutoff


def test_take_over_expires_starting_on_the_start_cutoff_only(repo, engine):
    stored = _new(repo, engine)
    _age(engine, stored.id, state_since=utcnow() - timedelta(minutes=10))
    step = utcnow() - timedelta(minutes=5)

    assert repo.take_over(stored.id, Cutoffs(step=step, start=utcnow() - timedelta(minutes=30))) is False
    assert repo.take_over(stored.id, Cutoffs(step=utcnow() + timedelta(minutes=5), start=step)) is True
    assert_marker_invariant(engine)
    assert repo.get(stored.id).state_since > step


@pytest.mark.parametrize("state", [SessionState.RESUMING, SessionState.STOPPING])
def test_take_over_expires_resuming_and_stopping_on_the_step_cutoff_only(repo, engine, state):
    stored = _in_work(repo, engine)
    _age(engine, stored.id, state=state, state_since=utcnow() - timedelta(minutes=10))

    assert repo.take_over(stored.id, Cutoffs(step=utcnow() - timedelta(minutes=30), start=utcnow())) is False
    assert repo.take_over(stored.id, Cutoffs(step=utcnow() - timedelta(minutes=5), start=utcnow())) is True


def test_take_over_ignores_an_old_work_state_without_marker(repo, engine):
    stored = _in_work(repo, engine)
    _age(engine, stored.id, state_since=utcnow() - timedelta(minutes=10))

    assert repo.take_over(stored.id, _both(utcnow() - timedelta(minutes=5))) is False
    assert_marker_invariant(engine)


# --- stop_suspended -------------------------------------------------------------------------------------------------


def _suspended(repo, engine) -> tuple[CodeMinionsSession, str]:
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(
        stored.id, stored.version, SnapshotReason.SUSPEND, "tag-s", SnapshotStart(to_state=SessionState.SUSPENDING)
    )
    assert repo.end_step(
        stored.id,
        control_message_id(snapshot_id),
        SessionState.SUSPENDED,
        RowEnd(snapshot_id, SnapshotRowState.READY, "uid-s"),
    )
    return repo.get(stored.id), snapshot_id


def test_stop_suspended_moves_to_stopping_and_rewrites_the_reason(repo, engine):
    session, snapshot_id = _suspended(repo, engine)

    assert repo.stop_suspended(session.id, session.version, snapshot_id, stop_reason="admin") is True
    assert_marker_invariant(engine)

    stored = repo.get(session.id)
    assert (stored.state, stored.stop_reason) == (SessionState.STOPPING, "admin")
    assert _raw(engine, CodeMinionsSessionSnapshot, snapshot_id).reason == SnapshotReason.STOP


def test_stop_suspended_lost_guard_writes_nothing(repo, engine):
    session, snapshot_id = _suspended(repo, engine)

    assert repo.stop_suspended(session.id, session.version - 1, snapshot_id) is False
    assert_marker_invariant(engine)

    assert repo.get(session.id).state == SessionState.SUSPENDED
    assert _raw(engine, CodeMinionsSessionSnapshot, snapshot_id).reason == SnapshotReason.SUSPEND


def test_stop_suspended_with_a_foreign_row_writes_nothing(repo, engine):
    session, _ = _suspended(repo, engine)

    assert repo.stop_suspended(session.id, session.version, "not-a-row") is False
    assert_marker_invariant(engine)
    assert repo.get(session.id).state == SessionState.SUSPENDED


# --- snapshot rows --------------------------------------------------------------------------------------------------


def _row(engine, session_id, tag, state, minutes_ago, uid=None) -> str:
    with Session(engine) as db:
        row = CodeMinionsSessionSnapshot(
            session_id=session_id,
            tag_name=tag,
            reason=SnapshotReason.PHASE_SWITCH,
            state=state,
            uid=uid,
            taken_at=utcnow() - timedelta(minutes=minutes_ago),
        )
        db.add(row)
        db.commit()
        return row.id


def test_snapshot_reads(repo, engine):
    stored = _in_work(repo, engine)
    assert repo.latest_snapshot(stored.id) is None

    old_ready = _row(engine, stored.id, "t1", SnapshotRowState.READY, 50)
    old_pending = _row(engine, stored.id, "t2", SnapshotRowState.PENDING, 40)
    _row(engine, stored.id, "t3", SnapshotRowState.DELETED, 35)
    _row(engine, stored.id, "t4", SnapshotRowState.FAILED, 32)
    old_uncertain = _row(engine, stored.id, "t5", SnapshotRowState.UNCERTAIN, 31)
    old_delete_failed = _row(engine, stored.id, "t6", SnapshotRowState.DELETE_FAILED, 30)
    newest = _row(engine, stored.id, "t7", SnapshotRowState.READY, 10)
    assert_marker_invariant(engine)

    assert repo.latest_snapshot(stored.id).id == newest
    cutoff = _raw(engine, CodeMinionsSessionSnapshot, newest).taken_at
    assert {r.id for r in repo.rows_holding_tag(stored.id, cutoff)} == {
        old_ready,
        old_pending,
        old_uncertain,
        old_delete_failed,
    }
    assert [r.id for r in repo.pending_rows(stored.id)] == [old_pending]


def test_set_row_state(repo, engine):
    stored = _in_work(repo, engine)
    row_id = _row(engine, stored.id, "t1", SnapshotRowState.PENDING, 5)

    assert repo.set_row_state(row_id, SnapshotRowState.READY, uid="uid-1") is True
    assert_marker_invariant(engine)
    row = _raw(engine, CodeMinionsSessionSnapshot, row_id)
    assert (row.state, row.uid) == (SnapshotRowState.READY, "uid-1")

    assert repo.set_row_state(row_id, SnapshotRowState.DELETED) is True
    assert _raw(engine, CodeMinionsSessionSnapshot, row_id).uid == "uid-1"


def test_set_row_state_never_touches_a_taking_row(repo, engine):
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1")
    pending = _row(engine, stored.id, "t2", SnapshotRowState.PENDING, 5)

    assert repo.set_row_state(snapshot_id, SnapshotRowState.READY) is False
    with pytest.raises(ValueError):
        repo.set_row_state(pending, SnapshotRowState.TAKING)
    assert_marker_invariant(engine)


# --- review fixes ---------------------------------------------------------------------------------------------------


def test_begin_snapshot_loses_to_a_concurrent_taking_row_on_the_unique_index(repo, engine):
    stored = _in_work(repo, engine)
    with Session(engine) as db:
        # A concurrent caller's taking row, inserted before its own guarded update ran (marker still NULL).
        db.add(
            CodeMinionsSessionSnapshot(
                session_id=stored.id,
                tag_name="tag-other",
                reason=SnapshotReason.PHASE_SWITCH,
                state=SnapshotRowState.TAKING,
            )
        )
        db.commit()

    assert repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1") is None

    with Session(engine) as db:
        rows = db.exec(select(CodeMinionsSessionSnapshot)).all()
    assert [r.tag_name for r in rows] == ["tag-other"]
    after = repo.get(stored.id)
    assert after.version == stored.version
    assert after.snapshot_in_progress is None


def test_take_over_of_a_host_marker_moves_it_to_backend_and_fences_a_late_reply(repo, engine):
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1")
    _age(engine, stored.id, step_since=utcnow() - timedelta(minutes=10))

    assert repo.take_over(stored.id, _both(utcnow() - timedelta(minutes=5))) is True
    assert_marker_invariant(engine)

    assert repo.get(stored.id).snapshot_step == SnapshotStep.BACKEND
    assert repo.accept_reply(stored.id, snapshot_id) is False


def test_take_over_guarded_on_version_loses_to_a_newer_version(repo, engine):
    stored = _in_work(repo, engine)
    repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1")
    _age(engine, stored.id, step_since=utcnow() - timedelta(minutes=10))
    seen = repo.get(stored.id)
    cutoff = utcnow() - timedelta(minutes=5)

    assert repo.take_over(stored.id, _both(cutoff), version=seen.version - 1) is False
    assert repo.take_over(stored.id, _both(cutoff), version=seen.version) is True


def test_snapshot_lookup_by_id_and_by_reason_with_an_id_tie_break(repo, engine):
    stored = _in_work(repo, engine)
    first = _row(engine, stored.id, "t1", SnapshotRowState.READY, 5)
    taken_at = _raw(engine, CodeMinionsSessionSnapshot, first).taken_at
    with Session(engine) as db:
        tied = CodeMinionsSessionSnapshot(
            session_id=stored.id,
            tag_name="t2",
            reason=SnapshotReason.SUSPEND,
            state=SnapshotRowState.READY,
            taken_at=taken_at,
        )
        db.add(tied)
        db.commit()
        tied_id = tied.id

    assert repo.get_snapshot(first).tag_name == "t1"
    assert repo.get_snapshot("not-a-row") is None
    assert repo.latest_snapshot(stored.id, reason=SnapshotReason.SUSPEND).id == tied_id
    assert repo.latest_snapshot(stored.id, reason=SnapshotReason.PHASE_SWITCH).id == first
    assert repo.latest_snapshot(stored.id).id == max(first, tied_id)
    # A same-timestamp row is older than the row it is compared with when that row is excluded by id.
    assert [r.id for r in repo.rows_holding_tag(stored.id, taken_at, exclude_id=tied_id)] == [first]
    assert repo.rows_holding_tag(stored.id, taken_at) == []


# --- stamps into stopped, clear_continue_until -----------------------------------------------------------------------


def _stopping_with_row(repo, engine, actor_name: str = "cm-a", tag: str = "tag-stop") -> tuple[CodeMinionsSession, str]:
    stored = _in_work(repo, engine, actor_name)
    snapshot_id = repo.begin_snapshot(
        stored.id, stored.version, SnapshotReason.STOP, tag, SnapshotStart(to_state=SessionState.STOPPING)
    )
    return repo.get(stored.id), snapshot_id


def _retention() -> timedelta:
    from codemie.configs import config

    return timedelta(seconds=config.CODEMINIONS_RETENTION_S)


def test_end_snapshot_into_stopped_with_a_ready_row_stamps_both_the_same(repo, engine):
    session, snapshot_id = _stopping_with_row(repo, engine)
    before = utcnow()

    assert repo.end_step(
        session.id,
        control_message_id(snapshot_id),
        SessionState.STOPPED,
        RowEnd(snapshot_id, SnapshotRowState.READY, "uid-x"),
    )

    stored = repo.get(session.id)
    row = _raw(engine, CodeMinionsSessionSnapshot, snapshot_id)
    assert stored.continue_until == row.retain_until
    assert before + _retention() <= stored.continue_until <= utcnow() + _retention()


def test_end_snapshot_into_stopped_with_a_failed_row_stamps_nothing(repo, engine):
    session, snapshot_id = _stopping_with_row(repo, engine)

    assert repo.end_step(
        session.id,
        control_message_id(snapshot_id),
        SessionState.STOPPED,
        RowEnd(snapshot_id, SnapshotRowState.FAILED, None),
    )

    assert repo.get(session.id).continue_until is None
    assert _raw(engine, CodeMinionsSessionSnapshot, snapshot_id).retain_until is None


def test_transition_into_stopped_without_a_stop_row_leaves_both_null(repo, engine):
    stored = _in_work(repo, engine)

    assert repo.transition(stored.id, stored.version, [SessionState.WORK], SessionState.STOPPING)
    current = repo.get(stored.id)
    assert repo.transition(current.id, current.version, [SessionState.STOPPING], SessionState.STOPPED)

    assert repo.get(stored.id).continue_until is None
    assert repo.list_snapshots(stored.id) == []


def test_transition_into_stopped_stamps_a_ready_stop_row(repo, engine):
    session, snapshot_id = _stopping_with_row(repo, engine)
    assert repo.end_step(
        session.id,
        control_message_id(snapshot_id),
        SessionState.STOPPING,
        RowEnd(snapshot_id, SnapshotRowState.READY, "uid-x"),
    )
    current = repo.get(session.id)

    assert repo.transition(current.id, current.version, [SessionState.STOPPING], SessionState.STOPPED)

    stored = repo.get(session.id)
    assert stored.continue_until is not None
    assert _raw(engine, CodeMinionsSessionSnapshot, snapshot_id).retain_until == stored.continue_until


def test_stop_from_suspended_stamps_from_the_stop_time_not_taken_at(repo, engine):
    session, snapshot_id = _suspended(repo, engine)
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSessionSnapshot)
            .where(CodeMinionsSessionSnapshot.id == snapshot_id)
            .values(taken_at=utcnow() - timedelta(days=2))
        )
        db.commit()
    assert repo.stop_suspended(session.id, session.version, snapshot_id)
    stopping = repo.get(session.id)
    assert repo.transition(stopping.id, stopping.version, [SessionState.STOPPING], SessionState.STOPPED)

    stored = repo.get(session.id)
    row = _raw(engine, CodeMinionsSessionSnapshot, snapshot_id)
    assert stored.continue_until == row.retain_until
    assert stored.continue_until > utcnow() + _retention() - timedelta(minutes=1)


def test_clear_continue_until_is_version_guarded_and_bumps_the_version(repo, engine):
    session, snapshot_id = _stopping_with_row(repo, engine)
    assert repo.end_step(
        session.id,
        control_message_id(snapshot_id),
        SessionState.STOPPED,
        RowEnd(snapshot_id, SnapshotRowState.READY, "uid-x"),
    )
    stopped = repo.get(session.id)
    assert stopped.continue_until is not None

    assert repo.clear_continue_until(session.id, stopped.version - 1) is False
    assert repo.get(session.id).continue_until is not None
    assert repo.clear_continue_until(session.id, stopped.version) is True

    cleared = repo.get(session.id)
    assert cleared.continue_until is None
    assert cleared.version == stopped.version + 1
    assert _raw(engine, CodeMinionsSessionSnapshot, snapshot_id).retain_until is not None


# --- reconcile reads --------------------------------------------------------------------------------------------------


def _session(repo, name: str, state: str | None = None, minutes_ago: int = 0, **columns) -> CodeMinionsSession:
    created = repo.insert_session(user_id="u1", task="t", configuration={}, actor_name=name)
    values = dict(columns)
    if state is not None:
        values["state"] = state
        values["phase"] = SessionPhase.WORK  # the phase check allows setup only on a starting-born path
        values["state_since"] = utcnow() - timedelta(minutes=minutes_ago)
    if values:
        _age(repo._engine, created.id, **values)
    return created


def _stop_row(engine, session_id, tag, state, retain_minutes_from_now) -> str:
    row_id = _row(engine, session_id, tag, state, 5)
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSessionSnapshot)
            .where(CodeMinionsSessionSnapshot.id == row_id)
            .values(reason=SnapshotReason.STOP, retain_until=utcnow() + timedelta(minutes=retain_minutes_from_now))
        )
        db.commit()
    return row_id


def test_known_tag_names_excludes_deleted_and_failed_rows(repo, engine):
    stored = _in_work(repo, engine)
    for state in SnapshotRowState:
        _row(engine, stored.id, f"tag-{state.value}", state, 5)

    assert repo.known_tag_names() == {
        "tag-taking",
        "tag-pending",
        "tag-ready",
        "tag-uncertain",
        "tag-delete_failed",
    }


def test_open_bindings_lists_open_session_bindings_with_and_without_uid(repo, engine):
    with_uid = _new(repo, engine, "cm-uid")
    _new(repo, engine, "cm-nouid")
    ended = _new(repo, engine, "cm-ended")
    uid_binding = repo.open_binding(with_uid.id)
    with Session(engine) as db:
        db.exec(update(CodeMinionsBinding).where(CodeMinionsBinding.id == uid_binding.id).values(actor_uid="uid-1"))
        db.commit()
    assert repo.end_binding(ended.id)

    found = {b.actor_name: b.actor_uid for b in repo.open_bindings()}

    assert found == {"cm-uid": "uid-1", "cm-nouid": None}


def test_open_bindings_excludes_other_kinds(repo, engine):
    created = _new(repo, engine, "cm-session")
    with Session(engine) as db:
        db.add(CodeMinionsBinding(session_id=created.id, actor_name="cm-other", kind="other"))
        db.commit()

    assert [b.actor_name for b in repo.open_bindings()] == ["cm-session"]


def test_settle_candidate_ids_picks_marked_and_unmarked_deadline_states(repo, engine):
    marked = _in_work(repo, engine)
    assert repo.begin_snapshot(marked.id, marked.version, SnapshotReason.PHASE_SWITCH, "tag-m")
    resuming = _session(repo, "cm-r", SessionState.RESUMING, 1)
    stopping = _session(repo, "cm-s", SessionState.STOPPING, 1)
    starting = _new(repo, engine, "cm-st")
    _session(repo, "cm-w", SessionState.WORK, 1)
    _session(repo, "cm-f", SessionState.FAILED, 1)
    _session(repo, "cm-z", SessionState.STOPPED, 1)

    assert set(repo.settle_candidate_ids()) == {marked.id, resuming.id, stopping.id, starting.id}


def test_failed_with_open_binding_returns_old_failed_sessions_open_binding(repo, engine):
    old = _session(repo, "cm-old", SessionState.FAILED, 120)
    _session(repo, "cm-recent", SessionState.FAILED, 1)
    _session(repo, "cm-work", SessionState.WORK, 120)
    already_ended = _session(repo, "cm-ended", SessionState.FAILED, 120)
    assert repo.end_binding(already_ended.id)

    found = repo.failed_with_open_binding(utcnow() - timedelta(minutes=60))

    assert [b.session_id for b in found] == [old.id]
    assert found[0].actor_name == "cm-old"
    assert found[0].id == repo.open_binding(old.id).id


def test_stopped_with_open_binding_returns_stopped_sessions_open_binding(repo, engine):
    stopped = _session(repo, "cm-stopped", SessionState.STOPPED, 1)
    _session(repo, "cm-failed", SessionState.FAILED, 1)
    _session(repo, "cm-stopping", SessionState.STOPPING, 1)
    already_ended = _session(repo, "cm-ended", SessionState.STOPPED, 1)
    assert repo.end_binding(already_ended.id)

    found = repo.stopped_with_open_binding()

    assert [b.session_id for b in found] == [stopped.id]
    assert found[0].id == repo.open_binding(stopped.id).id


def _stamp(engine, row_id: str, minutes_from_now: int, reason: str | None = None) -> None:
    values = {"retain_until": utcnow() + timedelta(minutes=minutes_from_now)}
    if reason is not None:
        values["reason"] = reason
    _age_row(engine, row_id, **values)


def _as_source(engine, session_id: str, row_id: str) -> None:
    """Make ``row_id`` the session's continue source as ``_stamp_stop`` does: one ``retain_until`` on both."""
    until = _raw(engine, CodeMinionsSessionSnapshot, row_id).retain_until
    _age(engine, session_id, continue_until=until)


def test_expired_stop_rows_selects_every_tag_of_a_retained_session_whose_continue_source_passed(repo, engine):
    """CR-001/CR-002: retention reads the continue source. Once a ``stopped`` session's window (or a failed
    continue's source stamp) passes, every tag it still holds expires: the source last, a stop row that turned
    ``ready`` after the stop unstamped, and a stale stamp of an earlier stop. A continued (``work``) session's
    stale stamp, a source inside its window and a ``failed`` session without a ``stop_reason`` keep their tags."""
    stopped = _session(repo, "cm-1", SessionState.STOPPED, 1)
    source = _stop_row(engine, stopped.id, "a-source", SnapshotRowState.READY, -5)
    _as_source(engine, stopped.id, source)
    late = _row(engine, stopped.id, "b-late-stop", SnapshotRowState.READY, 1)
    _age_row(engine, late, reason=SnapshotReason.STOP)
    stale = _stop_row(engine, stopped.id, "c-stale-stamp", SnapshotRowState.DELETE_FAILED, -500)
    _stop_row(engine, stopped.id, "d-deleted", SnapshotRowState.DELETED, -5)
    _stop_row(engine, stopped.id, "e-uncertain", SnapshotRowState.UNCERTAIN, -5)

    live = _session(repo, "cm-2", SessionState.STOPPED, 1)
    live_source = _stop_row(engine, live.id, "f-live-source", SnapshotRowState.READY, 5)
    _as_source(engine, live.id, live_source)

    failed_reason = _session(repo, "cm-3", SessionState.FAILED, 1, stop_reason="user")
    failed_source = _stop_row(engine, failed_reason.id, "g-failed-source", SnapshotRowState.PENDING, -5)
    failed_other = _row(engine, failed_reason.id, "h-failed-other", SnapshotRowState.READY, 1)
    failed_live = _session(repo, "cm-4", SessionState.FAILED, 1, stop_reason="user")
    _stop_row(engine, failed_live.id, "i-failed-live", SnapshotRowState.READY, 5)
    failed_plain = _session(repo, "cm-5", SessionState.FAILED, 1)
    _stop_row(engine, failed_plain.id, "j-plain", SnapshotRowState.READY, -5)
    working = _session(repo, "cm-6", SessionState.WORK, 1)
    _stop_row(engine, working.id, "k-continued-stale", SnapshotRowState.READY, -5)

    expired = repo.expired_stop_rows(utcnow())

    assert {r.id for r in expired} == {source, late, stale, failed_source, failed_other}
    of_stopped = [r.id for r in expired if r.session_id == stopped.id]
    assert of_stopped[-1] == source  # the fenced source goes last, so its clear cannot strand the others


def test_expired_stop_rows_selects_every_tag_holding_row_of_revoked_ended_session(repo, engine):
    """A revoked ended session gets no window and no ``stop_reason``: every tag-holding row of it, ``uncertain``
    included, is selected at once. A revoked session still running (``work``) or an unrevoked failed one without a
    ``stop_reason`` keeps its tags."""
    stopped = _session(repo, "cm-1", SessionState.STOPPED, 1, revoked=True)
    stopped_rows = {
        _row(engine, stopped.id, f"s-{state}", state, 1)
        for state in (
            SnapshotRowState.READY,
            SnapshotRowState.PENDING,
            SnapshotRowState.UNCERTAIN,
            SnapshotRowState.DELETE_FAILED,
        )
    }
    _row(engine, stopped.id, "s-deleted", SnapshotRowState.DELETED, 1)
    failed = _session(repo, "cm-2", SessionState.FAILED, 1, revoked=True)
    failed_row = _row(engine, failed.id, "f-ready", SnapshotRowState.READY, 1)
    working = _session(repo, "cm-3", SessionState.WORK, 1, revoked=True)
    _row(engine, working.id, "w-ready", SnapshotRowState.READY, 1)
    plain = _session(repo, "cm-4", SessionState.FAILED, 1)
    _row(engine, plain.id, "p-ready", SnapshotRowState.READY, 1)

    expired = repo.expired_stop_rows(utcnow())

    assert {r.id for r in expired} == stopped_rows | {failed_row}


def test_expired_stop_rows_of_a_stopped_session_without_a_window_wait_for_retention_from_the_stop(repo, engine):
    """CR-002: a stop that chose no source (or whose source an admin deleted) has no window; a tag that turned
    ``ready`` after it expires once the session has been ``stopped`` for the retention period."""
    retention_minutes = int(_retention().total_seconds() // 60)
    old = _session(repo, "cm-old", SessionState.STOPPED, retention_minutes + 5)
    old_row = _row(engine, old.id, "a-old", SnapshotRowState.READY, 1)
    recent = _session(repo, "cm-new", SessionState.STOPPED, 1)
    _row(engine, recent.id, "b-new", SnapshotRowState.READY, 1)

    assert [r.id for r in repo.expired_stop_rows(utcnow())] == [old_row]


def test_continue_source_is_the_window_row_or_a_failed_continue_s_newest_stamp(repo, engine):
    """CR-001/CR-004: one reader. ``stopped``: the row stamped with ``continue_until``. A failed continue (``failed``
    with a ``stop_reason``, window cleared): the newest stamp. A continued session, or a stop with no window, has
    none, whatever stale stamps its rows carry."""
    stopped = _session(repo, "cm-1", SessionState.STOPPED, 1)
    _stop_row(engine, stopped.id, "a-older", SnapshotRowState.READY, 30)
    chosen = _stop_row(engine, stopped.id, "b-chosen", SnapshotRowState.READY, 60)
    _as_source(engine, stopped.id, chosen)
    _stamp(engine, _stop_row(engine, stopped.id, "c-newer", SnapshotRowState.READY, 90), 90)

    failed = _session(repo, "cm-2", SessionState.FAILED, 1, stop_reason="user")
    _stop_row(engine, failed.id, "d-old-stamp", SnapshotRowState.READY, 10)
    newest = _stop_row(engine, failed.id, "e-new-stamp", SnapshotRowState.READY, 20)

    working = _session(repo, "cm-3", SessionState.WORK, 1)
    _stop_row(engine, working.id, "f-stale", SnapshotRowState.READY, -5)
    windowless = _session(repo, "cm-4", SessionState.STOPPED, 1)
    _stop_row(engine, windowless.id, "g-stale", SnapshotRowState.READY, 5)
    failed_plain = _session(repo, "cm-5", SessionState.FAILED, 1)
    _stop_row(engine, failed_plain.id, "h-plain", SnapshotRowState.READY, 5)

    assert repo.continue_source(stopped.id).id == chosen
    assert repo.continue_source(stopped.id, session=repo.get(stopped.id)).id == chosen
    assert repo.continue_source(failed.id).id == newest
    assert repo.continue_source(working.id) is None
    assert repo.continue_source(windowless.id) is None
    assert repo.continue_source(failed_plain.id) is None
    assert repo.continue_source("missing") is None


def test_session_ids_with_rows_and_rows_in_state(repo, engine):
    first = _in_work(repo, engine)
    second = _new(repo, engine, "cm-b")
    pending_a = _row(engine, first.id, "t-a", SnapshotRowState.PENDING, 5)
    pending_b = _row(engine, first.id, "t-b", SnapshotRowState.PENDING, 4)
    _row(engine, second.id, "t-c", SnapshotRowState.READY, 3)

    assert repo.session_ids_with_rows(SnapshotRowState.PENDING) == [first.id]
    assert {r.id for r in repo.rows_in_state(SnapshotRowState.PENDING)} == {pending_a, pending_b}
    assert repo.rows_in_state(SnapshotRowState.UNCERTAIN) == []
    assert repo.session_ids_with_rows(SnapshotRowState.UNCERTAIN) == []


# --- outbox rows written in the guarded updates ---------------------------------------------------------------------

_CHECKPOINT = ControlMessage(kind="session.checkpoint", payload={"reason": "interval"})


def test_begin_snapshot_writes_control_row_with_marker_or_nothing(repo, engine):
    stored = _in_work(repo, engine)

    lost = repo.begin_snapshot(stored.id, stored.version + 7, SnapshotReason.PHASE_SWITCH, "tag-0", message=_CHECKPOINT)
    assert lost is None
    assert _outbox(engine) == []
    with Session(engine) as db:
        assert db.exec(select(CodeMinionsSessionSnapshot)).all() == []

    snapshot_id = repo.begin_snapshot(
        stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1", message=_CHECKPOINT
    )
    assert_marker_invariant(engine)

    assert repo.get(stored.id).snapshot_in_progress == snapshot_id
    [row] = _outbox(engine)
    assert (row.session_id, row.message_id, row.snapshot_id) == (
        stored.id,
        control_message_id(snapshot_id),
        snapshot_id,
    )
    assert (row.kind, row.payload, row.state) == ("session.checkpoint", {"reason": "interval"}, OutboxState.PENDING)


def test_begin_snapshot_at_setup_done_also_writes_the_binding_agent_row(repo, engine):
    created = _new(repo, engine)
    binding_id = repo.binding(created.id).id

    snapshot_id = repo.begin_snapshot(
        created.id,
        created.version,
        SnapshotReason.PHASE_SWITCH,
        "tag-1",
        SnapshotStart(to_state=SessionState.WORK, phase=SessionPhase.WORK),
        message=_CHECKPOINT,
        agent_binding_id=binding_id,
        agent_task="fix the build",
    )

    control, agent = _outbox(engine)
    assert (control.message_id, control.snapshot_id) == (control_message_id(snapshot_id), snapshot_id)
    assert (agent.kind, agent.message_id, agent.snapshot_id) == (AGENT_KIND, agent_message_id(binding_id), None)
    assert agent.payload == {"content": [{"type": "text", "text": "fix the build"}], "options": {}}
    assert agent.state == OutboxState.PENDING


def test_begin_snapshot_agent_row_carries_the_reset_epoch_of_a_clear_during_setup(repo, engine):
    created = _new(repo, engine)
    binding_id = repo.binding(created.id).id
    _age(engine, created.id, reset_epoch=2)

    repo.begin_snapshot(
        created.id,
        created.version,
        SnapshotReason.PHASE_SWITCH,
        "tag-1",
        SnapshotStart(to_state=SessionState.WORK, phase=SessionPhase.WORK),
        message=_CHECKPOINT,
        agent_binding_id=binding_id,
        agent_task="fix the build",
    )

    agent = [row for row in _outbox(engine) if row.kind == AGENT_KIND][0]
    assert agent.message_id == agent_message_id(binding_id, 2)


@pytest.mark.parametrize("owed", ["reset", "start"])
def test_begin_snapshot_writes_no_agent_row_while_a_clear_of_setup_is_owed(repo, engine, owed):
    created = _new(repo, engine)
    binding_id = repo.binding(created.id).id
    _age(engine, created.id, reset_epoch=1, reset_owed=owed)

    snapshot_id = repo.begin_snapshot(
        created.id,
        created.version,
        SnapshotReason.PHASE_SWITCH,
        "tag-1",
        SnapshotStart(to_state=SessionState.WORK, phase=SessionPhase.WORK),
        message=_CHECKPOINT,
        agent_binding_id=binding_id,
        agent_task="the cleared prompt",
    )

    assert snapshot_id is not None
    assert [row.kind for row in _outbox(engine) if row.kind == AGENT_KIND] == []


def test_begin_snapshot_refuses_an_agent_binding_without_its_task(repo, engine):
    created = _new(repo, engine)
    binding_id = repo.binding(created.id).id

    with pytest.raises(ValueError, match="agent_task"):
        repo.begin_snapshot(
            created.id,
            created.version,
            SnapshotReason.PHASE_SWITCH,
            "tag-1",
            SnapshotStart(to_state=SessionState.WORK, phase=SessionPhase.WORK),
            message=_CHECKPOINT,
            agent_binding_id=binding_id,
        )
    assert _outbox(engine) == []
    assert repo.get(created.id).version == created.version


def test_begin_snapshot_lost_guard_writes_no_agent_row(repo, engine):
    created = _new(repo, engine)
    binding_id = repo.binding(created.id).id

    assert (
        repo.begin_snapshot(
            created.id,
            created.version + 3,
            SnapshotReason.PHASE_SWITCH,
            "tag-1",
            SnapshotStart(to_state=SessionState.WORK, phase=SessionPhase.WORK),
            message=_CHECKPOINT,
            agent_binding_id=binding_id,
            agent_task="t",
        )
        is None
    )
    assert _outbox(engine) == []


def test_begin_snapshot_records_the_open_binding_token_on_the_row(repo, engine):
    token_enc = secrets.token_hex(16)
    created = repo.insert_session(user_id="u1", task="t", configuration={}, actor_name="cm-a", token_enc=token_enc)

    snapshot_id = repo.begin_snapshot(created.id, created.version, SnapshotReason.PHASE_SWITCH, "tag-1")

    assert _raw(engine, CodeMinionsSessionSnapshot, snapshot_id).claimed_token_enc == token_enc


def test_begin_snapshot_without_a_binding_leaves_the_claimed_token_empty(repo, engine):
    created = repo.insert_session(user_id="u1", task="t", configuration={})

    snapshot_id = repo.begin_snapshot(created.id, created.version, SnapshotReason.PHASE_SWITCH, "tag-1")

    assert _raw(engine, CodeMinionsSessionSnapshot, snapshot_id).claimed_token_enc is None


def test_transition_with_a_message_writes_the_row_or_nothing(repo, engine):
    stored = _new(repo, engine)
    binding_id = repo.binding(stored.id).id
    message = agent_message(binding_id, "fix the build", 0)

    stale = stored.version + 5
    to_work = ([SessionState.STARTING], SessionState.WORK)
    assert repo.transition(stored.id, stale, *to_work, message=message, phase="work") is False
    assert _outbox(engine) == []

    assert repo.transition(stored.id, stored.version, *to_work, message=message, phase="work")
    [row] = _outbox(engine)
    assert (row.kind, row.message_id, row.snapshot_id, row.payload) == (
        AGENT_KIND,
        agent_message_id(binding_id),
        None,
        {"content": [{"type": "text", "text": "fix the build"}], "options": {}},
    )
    assert repo.get(stored.id).state == SessionState.WORK


def test_transition_refuses_a_message_without_an_id(repo, engine):
    created = _new(repo, engine)

    with pytest.raises(ValueError):
        repo.transition(created.id, 1, [SessionState.STARTING], SessionState.WORK, message=_CHECKPOINT)
    assert repo.get(created.id).state == SessionState.STARTING


def test_accept_reply_records_the_checkpoint_position(repo, engine):
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1")

    assert repo.accept_reply(stored.id, "other", position=(9, 99)) is False
    assert repo.accept_reply(stored.id, snapshot_id, position=(3, 2**40)) is True
    assert repo.accept_reply(stored.id, snapshot_id, position=(4, 1)) is False

    row = _raw(engine, CodeMinionsSessionSnapshot, snapshot_id)
    assert (row.checkpoint_generation, row.checkpoint_seq) == (3, 2**40)


def test_accept_reply_without_position_leaves_it_empty(repo, engine):
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-1")

    assert repo.accept_reply(stored.id, snapshot_id) is True

    row = _raw(engine, CodeMinionsSessionSnapshot, snapshot_id)
    assert (row.checkpoint_generation, row.checkpoint_seq) == (None, None)


def test_record_hello_keeps_the_first_claim_and_clears_hello_due(repo, engine):
    created = _new(repo, engine)
    binding = repo.open_binding(created.id)
    assert repo.mark_hello_due(binding.id)
    assert repo.open_binding(created.id).hello_due

    assert repo.record_hello(binding.id, 1, supports_files=False)
    first = repo.open_binding(created.id)
    assert first.claimed_at is not None and not first.hello_due
    assert repo.mark_hello_due(binding.id)
    assert repo.record_hello(binding.id, 1, supports_files=False)
    assert repo.open_binding(created.id).claimed_at == first.claimed_at
    assert not repo.record_hello("no-such-binding", 1, supports_files=False)


def test_the_first_hello_is_the_mirror_baseline_and_a_later_start_id_differs_until_mirrored(repo, engine):
    created = _new(repo, engine)
    binding = repo.open_binding(created.id)

    assert repo.record_hello(binding.id, 1, supports_files=True, start_id="host-1")
    first = repo.open_binding(created.id)
    assert (first.start_id, first.mirrored_start_id) == ("host-1", "host-1")

    assert repo.record_hello(binding.id, 1, supports_files=True, start_id="host-2")  # the host restarted
    restarted = repo.open_binding(created.id)
    assert (restarted.start_id, restarted.mirrored_start_id) == ("host-2", "host-1")

    assert repo.mark_mirrored(binding.id)
    assert repo.open_binding(created.id).mirrored_start_id == "host-2"


def test_a_hello_without_a_start_id_keeps_what_was_stored(repo, engine):
    created = _new(repo, engine)
    binding = repo.open_binding(created.id)
    assert repo.record_hello(binding.id, 1, supports_files=True, start_id="host-1")

    assert repo.record_hello(binding.id, 1, supports_files=True)  # a host that predates the start id

    assert repo.open_binding(created.id).start_id == "host-1"


# --- contract version on binding and snapshot ----------------------------------------------------------------------


def test_record_hello_stores_the_answered_version_on_the_binding(repo, engine):
    created = _new(repo, engine)
    binding = repo.open_binding(created.id)
    assert binding.contract_version is None

    assert repo.record_hello(binding.id, 7, supports_files=False)

    assert repo.open_binding(created.id).contract_version == 7


def test_record_hello_stores_the_supports_files_of_the_latest_hello(repo, engine):
    created = _new(repo, engine)
    binding = repo.open_binding(created.id)
    assert binding.supports_files is False

    assert repo.record_hello(binding.id, 1, supports_files=True)
    assert repo.open_binding(created.id).supports_files is True

    assert repo.record_hello(binding.id, 1, supports_files=False)
    assert repo.open_binding(created.id).supports_files is False


def test_a_first_start_binding_has_no_version_and_a_given_one_is_stored(repo, engine):
    created = _new(repo, engine)
    assert repo.open_binding(created.id).contract_version is None

    forked = repo.insert_session(user_id="u1", task="t", configuration={}, actor_name="cm-f", contract_version=7)
    assert repo.open_binding(forked.id).contract_version == 7

    replaced = repo.insert_binding(created.id, "cm-r", contract_version=6)
    assert _raw(engine, CodeMinionsBinding, replaced.id).contract_version == 6


def test_begin_snapshot_records_the_open_bindings_version(repo, engine):
    stored = _in_work(repo, engine)
    assert repo.record_hello(repo.open_binding(stored.id).id, 7, supports_files=False)

    snapshot_id = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-v")

    assert _raw(engine, CodeMinionsSessionSnapshot, snapshot_id).contract_version == 7


def test_record_snapshot_version_takes_the_bindings_version_recorded_after_the_begin(repo, engine):
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-v")
    assert _raw(engine, CodeMinionsSessionSnapshot, snapshot_id).contract_version is None
    assert repo.record_hello(repo.open_binding(stored.id).id, 7, supports_files=False)

    assert repo.record_snapshot_version(stored.id, snapshot_id)

    assert _raw(engine, CodeMinionsSessionSnapshot, snapshot_id).contract_version == 7


def test_record_snapshot_version_keeps_the_begin_version_when_no_open_binding_has_one(repo, engine):
    stored = _in_work(repo, engine)
    binding = repo.open_binding(stored.id)
    assert repo.record_hello(binding.id, 7, supports_files=False)
    snapshot_id = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.PHASE_SWITCH, "tag-v")
    assert repo.end_binding_by_id(binding.id)

    assert repo.record_snapshot_version(stored.id, snapshot_id)

    assert _raw(engine, CodeMinionsSessionSnapshot, snapshot_id).contract_version == 7


def test_accept_reply_records_the_stop_position_beside_the_checkpoint(repo, engine):
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.STOP, "tag-1")

    assert repo.accept_reply(stored.id, "other", stop_position=(9, 99)) is False
    assert repo.accept_reply(stored.id, snapshot_id, stop_position=(3, 2**40)) is True
    assert repo.accept_reply(stored.id, snapshot_id, stop_position=(4, 1)) is False

    row = _raw(engine, CodeMinionsSessionSnapshot, snapshot_id)
    assert (row.transcript_generation, row.transcript_seq) == (3, 2**40)
    assert (row.checkpoint_generation, row.checkpoint_seq) == (None, None)


def test_accept_reply_without_stop_position_leaves_it_empty(repo, engine):
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(stored.id, stored.version, SnapshotReason.STOP, "tag-1")

    assert repo.accept_reply(stored.id, snapshot_id) is True

    row = _raw(engine, CodeMinionsSessionSnapshot, snapshot_id)
    assert (row.transcript_generation, row.transcript_seq) == (None, None)


# --- lifecycle step fields -----------------------------------------------------------------------------------------


def _stop_snapshot_with_control(repo, engine, actor_name: str = "cm-a") -> tuple[CodeMinionsSession, str]:
    stored = _in_work(repo, engine, actor_name)
    snapshot_id = repo.begin_snapshot(
        stored.id,
        stored.version,
        SnapshotReason.STOP,
        f"tag-stop-{actor_name}",
        SnapshotStart(to_state=SessionState.STOPPING),
        message=ControlMessage(CHECKPOINT_KIND, {"reason": "stop"}),
    )
    assert_marker_invariant(engine)
    return repo.get(stored.id), snapshot_id


def test_begin_snapshot_writes_the_checkpoint_step(repo, engine):
    session, snapshot_id = _stop_snapshot_with_control(repo, engine)

    assert session.step_kind == CHECKPOINT_KIND
    assert session.step_message_id == control_message_id(snapshot_id)


def test_retry_checkpoint_moves_the_step_to_the_new_control_row(repo, engine):
    session, snapshot_id = _stop_snapshot_with_control(repo, engine)
    refused_id = control_message_id(snapshot_id)

    retry_id = repo.retry_checkpoint(session.id, snapshot_id, refused_id, utcnow() - timedelta(minutes=1))

    assert retry_id == checkpoint_retry_message_id(refused_id)
    assert retry_id != refused_id
    assert_marker_invariant(engine)
    stored = repo.get(session.id)
    assert stored.step_message_id == retry_id
    assert stored.step_since == session.step_since  # the deadline keeps counting from work -> stopping
    assert stored.version == session.version + 1  # the step's identity changed
    first, retry = [r for r in _outbox(engine) if r.kind == CHECKPOINT_KIND]
    assert (retry.message_id, retry.snapshot_id, retry.payload) == (retry_id, snapshot_id, first.payload)


def test_begin_snapshot_with_interrupt_writes_it_before_the_checkpoint(repo, engine):
    stored = _in_work(repo, engine)
    snapshot_id = repo.begin_snapshot(
        stored.id,
        stored.version,
        SnapshotReason.STOP,
        "tag-stop-interrupt",
        SnapshotStart(to_state=SessionState.STOPPING),
        message=ControlMessage(CHECKPOINT_KIND, {"reason": "stop"}),
        interrupt=True,
    )

    interrupt, checkpoint = [r for r in _outbox(engine) if r.snapshot_id == snapshot_id]
    assert (checkpoint.kind, checkpoint.message_id) == (CHECKPOINT_KIND, control_message_id(snapshot_id))
    assert (interrupt.kind, interrupt.payload, interrupt.snapshot_id) == (INTERRUPT_KIND, {}, snapshot_id)
    assert interrupt.message_id == interrupt_message_id(checkpoint.message_id)
    assert interrupt.ordinal < checkpoint.ordinal


def test_begin_snapshot_without_interrupt_writes_none(repo, engine):
    _session, snapshot_id = _stop_snapshot_with_control(repo, engine)

    assert [r.kind for r in _outbox(engine) if r.snapshot_id == snapshot_id] == [CHECKPOINT_KIND]


def test_retry_checkpoint_writes_the_interrupt_of_the_new_attempt_before_it(repo, engine):
    session, snapshot_id = _stop_snapshot_with_control(repo, engine)
    refused_id = control_message_id(snapshot_id)

    retry_id = repo.retry_checkpoint(session.id, snapshot_id, refused_id, utcnow() - timedelta(minutes=1))

    rows = [r for r in _outbox(engine) if r.snapshot_id == snapshot_id]
    assert [(r.kind, r.message_id) for r in rows] == [
        (CHECKPOINT_KIND, refused_id),
        (INTERRUPT_KIND, interrupt_message_id(retry_id)),
        (CHECKPOINT_KIND, retry_id),
    ]
    assert (rows[1].payload, rows[1].snapshot_id) == ({}, snapshot_id)


def test_retry_checkpoint_that_loses_after_moving_the_step_leaves_nothing_in_a_joined_transaction(
    repo, engine, monkeypatch
):
    """The step move runs in a SAVEPOINT: when the retry row cannot be written inside a caller's
    ``transactional_session()``, the outer commit records nothing."""
    from codemie.clients import postgres
    from codemie.repository import codeminions_session_repository as module

    session, snapshot_id = _stop_snapshot_with_control(repo, engine)
    refused_id = control_message_id(snapshot_id)
    rows = len(_outbox(engine))
    monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(lambda cls: engine))
    monkeypatch.setattr(module, "insert_message", lambda *args, **kwargs: False)

    with postgres.transactional_session():
        assert repo.retry_checkpoint(session.id, snapshot_id, refused_id, utcnow() - timedelta(minutes=1)) is None

    stored = repo.get(session.id)
    assert (stored.step_message_id, stored.version) == (refused_id, session.version)
    assert len(_outbox(engine)) == rows


def test_retry_checkpoint_of_a_message_that_is_not_the_step_message_writes_nothing(repo, engine):
    session, snapshot_id = _stop_snapshot_with_control(repo, engine)
    refused_id = control_message_id(snapshot_id)
    since = utcnow() - timedelta(minutes=1)
    retry_id = repo.retry_checkpoint(session.id, snapshot_id, refused_id, since)
    moved = repo.get(session.id)
    rows = len(_outbox(engine))

    assert repo.retry_checkpoint(session.id, snapshot_id, refused_id, since) is None  # the older attempt
    assert repo.retry_checkpoint(session.id, snapshot_id, "m-other", since) is None

    stored = repo.get(session.id)
    assert (stored.step_message_id, stored.version) == (retry_id, moved.version)
    assert len(_outbox(engine)) == rows
    assert_marker_invariant(engine)


def test_checkpoint_step_session_ids_picks_sessions_in_the_state_with_a_checkpoint_step_in_host(repo, engine):
    stopping, _ = _stop_snapshot_with_control(repo, engine)
    in_work = _in_work(repo, engine, "cm-w")
    assert repo.begin_snapshot(in_work.id, in_work.version, SnapshotReason.PHASE_SWITCH, "tag-w")
    backend, _ = _stop_snapshot_with_control(repo, engine, "cm-b")
    _age(engine, backend.id, snapshot_step=SnapshotStep.BACKEND)

    assert repo.checkpoint_step_session_ids(SessionState.STOPPING) == [stopping.id]
    assert repo.checkpoint_step_session_ids(SessionState.WORK) == [in_work.id]
    assert repo.checkpoint_step_session_ids(SessionState.STOPPING, SessionState.WORK) == sorted(
        [stopping.id, in_work.id]
    )


def test_begin_stop_step_writes_the_row_less_stop_step(repo, engine):
    session, snapshot_id = _stop_snapshot_with_control(repo, engine)

    step_message_id = repo.begin_stop_step(
        session.id, snapshot_id, SnapshotRowState.READY, "uid-s", ControlMessage(STOP_KIND)
    )

    assert step_message_id == stop_step_message_id(snapshot_id)
    assert step_message_id != control_message_id(snapshot_id)
    assert len(step_message_id.encode("utf-8")) <= 128
    assert_marker_invariant(engine)
    stored = repo.get(session.id)
    assert (stored.state, stored.step_kind, stored.step_message_id) == (
        SessionState.STOPPING,
        STOP_KIND,
        step_message_id,
    )
    assert (stored.snapshot_in_progress, stored.snapshot_step) == (None, SnapshotStep.HOST)
    assert [(r.id, r.state, r.uid) for r in repo.list_snapshots(session.id)] == [
        (snapshot_id, SnapshotRowState.READY, "uid-s")
    ]
    [stop] = [r for r in _outbox(engine) if r.kind == STOP_KIND]
    assert (stop.message_id, stop.snapshot_id) == (step_message_id, None)
    assert stop.created_at == stored.step_since  # one ``now`` for the step's start and its control row
    assert repo.open_binding(session.id).hello_due


def test_begin_stop_step_only_swaps_a_live_checkpoint_step_of_its_stop_row(repo, engine):
    session, snapshot_id = _stop_snapshot_with_control(repo, engine)
    message = ControlMessage(STOP_KIND)

    assert repo.begin_stop_step(session.id, "other-row", SnapshotRowState.READY, None, message) is None
    assert repo.begin_stop_step(session.id, snapshot_id, SnapshotRowState.READY, None, message) is not None
    assert repo.begin_stop_step(session.id, snapshot_id, SnapshotRowState.READY, None, message) is None

    assert len([r for r in _outbox(engine) if r.kind == STOP_KIND]) == 1
    assert_marker_invariant(engine)


def _age_row(engine, snapshot_id: str, **columns) -> None:
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSessionSnapshot).where(CodeMinionsSessionSnapshot.id == snapshot_id).values(**columns)
        )
        db.commit()


def _restart(engine, session_id: str, message_id: str) -> None:
    with Session(engine) as db:
        restart_step_clock(db, session_id, message_id)
        db.commit()


def test_restart_step_clock_restarts_only_the_live_step_message_in_phase_host(repo, engine):
    session, snapshot_id = _stop_snapshot_with_control(repo, engine)
    step_message_id = repo.begin_stop_step(
        session.id, snapshot_id, SnapshotRowState.READY, "uid-s", ControlMessage(STOP_KIND)
    )
    old = utcnow() - timedelta(minutes=5)
    _age(engine, session.id, step_since=old)
    version = repo.get(session.id).version

    _restart(engine, session.id, "not-the-step-message")
    assert (repo.get(session.id).step_since, repo.get(session.id).version) == (old, version)

    _restart(engine, session.id, step_message_id)
    stored = repo.get(session.id)
    assert stored.step_since > old
    assert stored.version == version + 1
    assert_marker_invariant(engine)

    _age(engine, session.id, step_since=old, snapshot_step=SnapshotStep.BACKEND)
    _restart(engine, session.id, step_message_id)
    assert (repo.get(session.id).step_since, repo.get(session.id).version) == (old, version + 1)


# --- a revoked session ends without a window ------------------------------------------------------------------------


def _recording_repo(engine) -> CodeMinionsSessionRepository:
    from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
    from codemie.service.codeminions.sessions.events import make_status_recorder

    return CodeMinionsSessionRepository(
        engine=engine, recorder=make_status_recorder(CodeMinionsEventRepository(engine=engine)), admit=no_admit
    )


def _statuses(engine, session_id: str) -> list[dict]:
    with Session(engine) as db:
        rows = db.exec(
            select(CodeMinionsSessionEvent)
            .where(CodeMinionsSessionEvent.session_id == session_id, CodeMinionsSessionEvent.kind == "session.status")
            .order_by(CodeMinionsSessionEvent.ordinal)
        ).all()
        return [row.payload for row in rows]


REVOKED_EVENT = {"status": "stopped", "reason": "revoked"}


def test_revoked_stop_has_no_window_and_status_event_says_revoked(engine):
    repo = _recording_repo(engine)

    # transition: a revoked stopping row with a ready stop row reaches stopped without a window.
    session, snapshot_id = _stopping_with_row(repo, engine)
    assert repo.end_step(
        session.id,
        control_message_id(snapshot_id),
        SessionState.STOPPING,
        RowEnd(snapshot_id, SnapshotRowState.READY, "uid-x"),
    )
    current = repo.get(session.id)
    assert repo.revoke(session.id)
    before = _statuses(engine, session.id)
    assert repo.transition(current.id, current.version, [SessionState.STOPPING], SessionState.STOPPED)
    assert repo.get(session.id).continue_until is None
    assert _raw(engine, CodeMinionsSessionSnapshot, snapshot_id).retain_until is None
    assert _statuses(engine, session.id)[len(before) :] == [REVOKED_EVENT]

    # end_step: the same through the step end.
    other, other_snapshot = _stopping_with_row(repo, engine, actor_name="cm-b", tag="tag-stop-b")
    assert repo.revoke(other.id)
    before = _statuses(engine, other.id)
    assert repo.end_step(
        other.id,
        control_message_id(other_snapshot),
        SessionState.STOPPED,
        RowEnd(other_snapshot, SnapshotRowState.READY, "uid-y"),
    )
    assert repo.get(other.id).continue_until is None
    assert _raw(engine, CodeMinionsSessionSnapshot, other_snapshot).retain_until is None
    assert _statuses(engine, other.id)[len(before) :] == [REVOKED_EVENT]


def test_revoke_appends_one_revoked_status_and_keeps_the_version(engine):
    repo = _recording_repo(engine)
    stored = _in_work(repo, engine)
    before = _statuses(engine, stored.id)

    assert repo.revoke(stored.id)
    after = repo.get(stored.id)
    assert (after.state, after.version, after.revoked) == (SessionState.WORK, stored.version, True)
    assert _statuses(engine, stored.id)[len(before) :] == [REVOKED_EVENT]

    # a repeat revoke writes nothing and appends nothing
    assert repo.revoke(stored.id) is False
    assert repo.get(stored.id).version == stored.version
    assert _statuses(engine, stored.id)[len(before) :] == [REVOKED_EVENT]


def test_live_revoked_selects_revoked_rows_not_stopped_or_failed_oldest_first(repo, engine):
    def add(state: str, revoked: bool) -> str:
        row = CodeMinionsSession(
            user_id="u", task="t", state=state, phase=SessionPhase.WORK, revoked=revoked, size="standard"
        )
        with Session(engine) as db:
            db.add(row)
            db.commit()
            return row.id

    first = add(SessionState.WORK, True)
    second = add(SessionState.SUSPENDED, True)
    add(SessionState.WORK, False)
    add(SessionState.STOPPED, True)
    add(SessionState.FAILED, True)

    assert [s.id for s in repo.live_revoked()] == [first, second]


# --- current_caller_snapshot: the statement (its PostgreSQL behaviour is in the _pg module) ------------------------


def test_caller_snapshot_statement_is_one_select_with_aggregated_memberships_and_the_phase_settings():
    sql = str(caller_snapshot_statement("actor", "uid").compile(dialect=postgresql.dialect()))

    assert sql.count("json_agg(") == 1  # project memberships as one value; knowledge bases are never read here
    assert "user_knowledge_bases" not in sql
    assert "LEFT OUTER JOIN users" in sql
    assert "idp_user_snapshots" not in sql  # main has no IDP snapshot model to join
    assert "LEFT OUTER JOIN jsonb_array_elements_text" in sql
    assert "WITH ORDINALITY AS phase_setting(value, position)" in sql
    assert "LEFT OUTER JOIN settings ON settings.id = phase_setting.value" in sql


def test_caller_rows_repr_never_shows_a_credential_or_password():
    setting = Settings(
        id="w1",
        project_name="proj",
        credential_type=CredentialTypes.GIT,
        credential_values=[CredentialValues(key="token", value="do-not-print")],
    )
    rows = CallerRows(
        binding=CodeMinionsBinding(id="b", session_id="s", actor_name="a", actor_uid="u"),
        session=CodeMinionsSession(id="s", user_id="owner", task="t"),
        user=UserDB(id="owner", username="o", email="o@example.com", password_hash="hash-do-not-print"),
        has_user_row=True,
        memberships=(),
        settings=(setting,),
    )

    assert "do-not-print" not in repr(rows)
    assert "w1" in repr(rows)


def test_releasing_a_first_task_marks_the_configuration_and_replaces_the_task_without_a_new_version(repo, engine):
    created = _new(repo, engine)
    before = repo.get(created.id)

    assert repo.release_first_task(created.id, "task with files")

    after = repo.get(created.id)
    assert after.configuration["files_released"] is True
    assert (after.task, after.version) == ("task with files", before.version)
    assert not repo.release_first_task("no-such-session")


def test_request_stop_explicit_replaces_limit_reason_and_limit_never_overwrites_explicit(repo, engine):
    from codemie.service.codeminions.sessions.snapshots import SnapshotEngine
    from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON

    session = _in_work(repo, engine)
    t1 = utcnow() - timedelta(minutes=5)
    t2 = utcnow() - timedelta(minutes=1)
    t3 = utcnow()

    # (a) Record LIMIT_REASON; default replace_limit=False preserves the EPMCDME-19131 first-reason-holds contract.
    assert repo.request_stop(session.id, LIMIT_REASON, at=t1) is True
    with_limit = repo.get(session.id)
    assert with_limit.stop_requested_reason == LIMIT_REASON
    assert with_limit.stop_requested_at == t1
    assert SnapshotEngine._has_pending_stop_or_revoke(with_limit) is False

    assert repo.request_stop(session.id, "admin", at=t2) is False
    still_limit = repo.get(session.id)
    assert still_limit.stop_requested_reason == LIMIT_REASON
    assert still_limit.stop_requested_at == t1

    # (b) Explicit replace_limit=True atomically replaces LIMIT_REASON while preserving the initial clock.
    assert repo.request_stop(session.id, "admin", at=t2, replace_limit=True) is True
    with_admin = repo.get(session.id)
    assert with_admin.stop_requested_reason == "admin"
    assert with_admin.stop_requested_at == t1
    assert SnapshotEngine._has_pending_stop_or_revoke(with_admin) is True

    # (c) Quota warning (LIMIT_REASON) must never overwrite an explicit stop, even with replace_limit=True.
    assert repo.request_stop(session.id, LIMIT_REASON, at=t3) is False
    assert repo.request_stop(session.id, LIMIT_REASON, at=t3, replace_limit=True) is False
    still_admin = repo.get(session.id)
    assert still_admin.stop_requested_reason == "admin"
    assert still_admin.stop_requested_at == t1

    # First explicit stop reason continues to hold against another explicit stop.
    assert repo.request_stop(session.id, "user", at=t3, replace_limit=True) is False
    assert repo.get(session.id).stop_requested_reason == "admin"
