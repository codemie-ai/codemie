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

"""The CodeMinions session tables enforce their invariants on a real (sqlite) database."""

from __future__ import annotations

from uuid import UUID

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel, select

from codemie.rest_api.models.codeminions import (
    ApprovalKind,
    ApprovalState,
    CodeMinionsBinding,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    SnapshotStep,
    utcnow,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from codemie.rest_api.models.conversation_decision import ConversationDecision
from tests.codemie.codeminions_approval_rows import DECISION_TABLES, approval_row

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    *DECISION_TABLES,
]


@pytest.fixture
def db():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _session(**fields) -> CodeMinionsSession:
    values = {"user_id": "u1", "task": "do it", "configuration": {"k": "v"}, "size": "standard"}
    values.update(fields)
    return CodeMinionsSession(**values)


def _snapshot(session_id: str, tag_name: str, state: SnapshotRowState) -> CodeMinionsSessionSnapshot:
    return CodeMinionsSessionSnapshot(
        session_id=session_id, tag_name=tag_name, reason=SnapshotReason.PHASE_SWITCH, state=state
    )


def test_enum_values_follow_the_spec():
    assert [s.value for s in SessionState] == [
        "starting",
        "work",
        "suspending",
        "suspended",
        "resuming",
        "stopping",
        "stopped",
        "failed",
    ]
    assert [p.value for p in SessionPhase] == ["setup", "work"]
    assert [r.value for r in SnapshotReason] == ["phase_switch", "suspend", "stop"]
    assert [s.value for s in SnapshotRowState] == [
        "taking",
        "pending",
        "ready",
        "failed",
        "uncertain",
        "delete_failed",
        "deleted",
    ]
    assert [s.value for s in SnapshotStep] == ["host", "backend"]


def test_new_session_defaults_to_starting_setup(db):
    row = _session()
    db.add(row)
    db.commit()
    db.refresh(row)

    assert row.id
    assert row.state == SessionState.STARTING
    assert row.phase == SessionPhase.SETUP
    assert row.version == 1
    assert row.configuration_version == 1
    assert row.configuration == {"k": "v"}
    assert row.created_at and row.updated_at and row.state_since
    assert row.snapshot_in_progress is None and row.snapshot_step is None and row.step_since is None


def test_work_state_in_setup_phase_fails_the_check(db):
    db.add(_session(state=SessionState.WORK, phase=SessionPhase.SETUP))

    with pytest.raises(IntegrityError):
        db.commit()


def test_starting_state_in_work_phase_fails_the_check(db):
    db.add(_session(state=SessionState.STARTING, phase=SessionPhase.WORK))

    with pytest.raises(IntegrityError):
        db.commit()


@pytest.mark.parametrize("state", [SessionState.STOPPING, SessionState.STOPPED, SessionState.FAILED])
def test_terminal_path_states_may_keep_the_setup_phase(db, state):
    db.add(_session(state=state, phase=SessionPhase.SETUP))
    db.commit()


def test_second_taking_row_for_one_session_fails_the_partial_unique_index(db):
    row = _session()
    db.add(row)
    db.commit()
    db.add(_snapshot(row.id, "tag-1", SnapshotRowState.TAKING))
    db.commit()
    db.add(_snapshot(row.id, "tag-2", SnapshotRowState.TAKING))

    with pytest.raises(IntegrityError):
        db.commit()


def test_many_non_taking_rows_for_one_session_are_allowed(db):
    row = _session()
    db.add(row)
    db.commit()
    db.add(_snapshot(row.id, "tag-1", SnapshotRowState.TAKING))
    db.add(_snapshot(row.id, "tag-2", SnapshotRowState.READY))
    db.add(_snapshot(row.id, "tag-3", SnapshotRowState.READY))
    db.commit()

    assert len(db.exec(select(CodeMinionsSessionSnapshot)).all()) == 3


def test_duplicate_snapshot_tag_name_fails(db):
    first, second = _session(), _session()
    db.add_all([first, second])
    db.commit()
    db.add(_snapshot(first.id, "same-tag", SnapshotRowState.READY))
    db.add(_snapshot(second.id, "same-tag", SnapshotRowState.READY))

    with pytest.raises(IntegrityError):
        db.commit()


def test_duplicate_binding_actor_name_fails(db):
    first, second = _session(), _session()
    db.add_all([first, second])
    db.commit()
    db.add(CodeMinionsBinding(session_id=first.id, actor_name="actor-a"))
    db.add(CodeMinionsBinding(session_id=second.id, actor_name="actor-a"))

    with pytest.raises(IntegrityError):
        db.commit()


def test_binding_defaults_and_actor_uid_index(db):
    row = _session()
    db.add(row)
    db.commit()
    binding = CodeMinionsBinding(session_id=row.id, actor_name="actor-a", actor_uid="uid-1")
    db.add(binding)
    db.commit()
    db.refresh(binding)

    assert binding.kind == "session"
    assert binding.created_at is not None and binding.ended_at is None
    indexed = {tuple(i.columns.keys()) for i in CodeMinionsBinding.__table__.indexes}
    assert ("actor_uid",) in indexed


def test_session_marker_points_at_its_taking_row(db):
    row = _session()
    db.add(row)
    db.commit()
    snap = _snapshot(row.id, "tag-1", SnapshotRowState.TAKING)
    db.add(snap)
    db.commit()
    row.snapshot_in_progress = snap.id
    row.snapshot_step = SnapshotStep.HOST
    row.step_kind, row.step_message_id, row.step_since = "session.checkpoint", "m-1", utcnow()
    db.add(row)
    db.commit()
    db.refresh(row)

    assert row.snapshot_in_progress == snap.id
    assert row.snapshot_step == SnapshotStep.HOST


def test_marker_must_reference_an_existing_snapshot(db):
    db.add(_session(snapshot_in_progress="missing"))

    with pytest.raises(IntegrityError):
        db.commit()


def test_continue_columns_default_to_none(db):
    row = _session()
    db.add(row)
    db.commit()
    snap = _snapshot(row.id, "tag-cf", SnapshotRowState.READY)
    db.add(snap)
    db.commit()
    db.refresh(row)

    assert row.continue_until is None
    assert snap.retain_until is None


def test_approval_enum_values_follow_the_spec():
    assert [s.value for s in ApprovalState] == ["pending", "approved", "denied", "expired", "cancelled", "consumed"]
    assert [k.value for k in ApprovalKind] == ["git_push", "http_write", "http_read"]


def _approval(session_id: str | None, scope_hash: str = "h1", **fields) -> ConversationDecision:
    return approval_row(
        session_id=session_id, kind=ApprovalKind.GIT_PUSH, scope={"ref": "main"}, scope_hash=scope_hash, **fields
    )


def test_approval_defaults(db):
    row = _session()
    db.add(row)
    db.commit()
    approval = _approval(row.id)
    db.add(approval)
    db.commit()
    db.refresh(approval)

    assert approval.id.startswith("apr-") and len(approval.id) == 36
    assert approval.state == ApprovalState.PENDING
    assert (approval.source, approval.group_id) == ("codeminion", approval.id)
    assert approval.subject == {"ref": "main"}
    assert approval.created_at is not None
    assert approval.decided_by is None and approval.decided_at is None
    assert approval.expires_at is None and approval.consumed_by is None


def test_only_one_pending_approval_per_session_and_scope(db):
    row = _session()
    db.add(row)
    db.commit()
    first = _approval(row.id)
    db.add(first)
    db.commit()
    db.add(_approval(row.id, scope_hash="other"))
    db.commit()

    db.add(_approval(row.id))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    first.state = ApprovalState.DENIED
    db.add(first)
    db.add(_approval(row.id))
    db.commit()


def test_a_decision_names_its_session_without_a_foreign_key(db):
    """The shared decisions table holds no key to the CodeMinion sessions table: rows go with their conversation."""
    row = _session()
    db.add(row)
    db.commit()
    db.add(_approval(row.id))
    db.commit()

    db.delete(row)
    db.commit()

    assert [decision.session_id for decision in db.exec(select(ConversationDecision)).all()] == [row.id]


# --- the single-row step invariant (ck_codeminions_sessions_step_invariant) ----------------------------------------


def _step(kind: str = "session.checkpoint", **fields) -> dict:
    values = {"step_kind": kind, "step_message_id": "m-1", "step_since": utcnow(), "snapshot_step": SnapshotStep.HOST}
    values.update(fields)
    return values


@pytest.mark.parametrize(
    "fields",
    [
        {},
        _step(),
        _step("session.stop"),
        _step(state=SessionState.STOPPING, phase=SessionPhase.WORK),
        _step("session.stop", snapshot_step=SnapshotStep.BACKEND, state=SessionState.STOPPING),
    ],
    ids=["no_step", "checkpoint_step", "stop_step", "stopping", "stop_step_backend"],
)
def test_a_whole_step_or_none_passes_the_step_check(db, fields):
    db.add(_session(**fields))
    db.commit()


@pytest.mark.parametrize(
    "fields",
    [
        _step(step_kind=None),
        _step(step_message_id=None),
        _step(step_since=None),
        _step(snapshot_step=None),
        {"step_kind": "session.checkpoint"},
        {"snapshot_step": SnapshotStep.HOST, "step_since": utcnow()},
    ],
    ids=["no_kind", "no_message_id", "no_since", "no_phase", "kind_only", "phase_and_since_only"],
)
def test_a_half_set_step_fails_the_step_check(db, fields):
    db.add(_session(**fields))

    with pytest.raises(IntegrityError):
        db.commit()


def _with_marker(db, **fields) -> None:
    row = _session()
    db.add(row)
    db.commit()
    snap = _snapshot(row.id, f"tag-{row.id}", SnapshotRowState.TAKING)
    db.add(snap)
    db.commit()
    for name, value in {"snapshot_in_progress": snap.id, **fields}.items():
        setattr(row, name, value)
    db.add(row)


def test_a_marker_with_a_checkpoint_step_passes_the_step_check(db):
    _with_marker(db, **_step())
    db.commit()


@pytest.mark.parametrize("fields", [_step("session.stop"), {}], ids=["stop_step", "no_step"])
def test_a_marker_without_a_checkpoint_step_fails_the_step_check(db, fields):
    _with_marker(db, **fields)

    with pytest.raises(IntegrityError):
        db.commit()


@pytest.mark.parametrize("state", [SessionState.STOPPED, SessionState.FAILED])
@pytest.mark.parametrize("kind", ["session.checkpoint", "session.stop"])
def test_a_step_in_stopped_or_failed_fails_the_step_check(db, state, kind):
    db.add(_session(**_step(kind, state=state, phase=SessionPhase.WORK)))

    with pytest.raises(IntegrityError):
        db.commit()


def test_approval_repr_never_shows_the_request_preview():
    row = approval_row(
        session_id="s", kind="api_write", scope={}, scope_hash="h", request_preview={"body": "preview-secret"}
    )
    assert "preview-secret" not in repr(row)
    assert "request_preview" not in repr(row)


def test_new_session_gets_a_random_uuid_current_turn_id(db):
    first, second = _session(), _session()
    db.add(first)
    db.add(second)
    db.commit()
    db.refresh(first)
    db.refresh(second)

    assert str(UUID(first.current_turn_id)) == first.current_turn_id
    assert first.current_turn_id != second.current_turn_id


def test_new_event_has_no_turn_id():
    assert CodeMinionsSessionEvent.__table__.c.turn_id.nullable is True
    assert CodeMinionsSessionEvent.__table__.c.turn_id.default is None
