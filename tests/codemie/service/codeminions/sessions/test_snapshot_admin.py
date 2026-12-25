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

"""CodeMinions snapshot admin: list, get and delete of snapshot rows (spec "Snapshot admin")."""

from __future__ import annotations

import pytest
from sqlmodel import Session, SQLModel

from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    SnapshotStep,
    utcnow,
)
from codemie.service.codeminions.channel.outbox import CHECKPOINT_KIND, control_message_id
from codemie.service.codeminions.sessions.errors import SnapshotDeleteFailed
from codemie.service.codeminions.sessions.service import CodeMinionsUnavailable, SessionConflict, SnapshotNotFound
from codemie.service.codeminions.sessions.snapshot_admin import SnapshotAdminService
from codemie.service.codeminions.sessions.snapshots import SnapshotEngine
from codemie.service.codeminions.sandbox.errors import ProviderError
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
]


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
def admin(repo, fake_runtime, fake_host):
    return SnapshotAdminService(repo, fake_runtime, SnapshotEngine(repo, fake_runtime, fake_host))


def _session(repo) -> CodeMinionsSession:
    return repo.insert_session(user_id="u-1", task="t", configuration={})


def _row(engine, session_id: str, tag: str, **fields) -> CodeMinionsSessionSnapshot:
    values = {"reason": SnapshotReason.STOP, "state": SnapshotRowState.READY, "uid": f"uid-{tag}", **fields}
    with Session(engine) as db:
        row = CodeMinionsSessionSnapshot(session_id=session_id, tag_name=tag, **values)
        db.add(row)
        db.commit()
        db.refresh(row)
        return row


def _set_session(engine, session_id: str, **fields) -> None:
    with Session(engine) as db:
        stored = db.get(CodeMinionsSession, session_id)
        for key, value in fields.items():
            setattr(stored, key, value)
        db.add(stored)
        db.commit()


def _with_continue_until(engine, repo, session_id: str) -> None:
    from datetime import timedelta

    from codemie.rest_api.models.codeminions import utcnow

    _set_session(engine, session_id, continue_until=utcnow() + timedelta(hours=1))


async def test_list_filters_by_session_and_state(admin, repo, engine):
    first, second = _session(repo), _session(repo)
    a = _row(engine, first.id, "tag-a")
    _row(engine, second.id, "tag-b")
    _row(engine, first.id, "tag-c", state=SnapshotRowState.DELETED)

    assert {v.id for v in admin.list(session_id=first.id)} == {a.id, admin.list(first.id, "deleted")[0].id}
    assert [v.id for v in admin.list(first.id, SnapshotRowState.READY)] == [a.id]
    assert len(admin.list()) == 3


async def test_get_unknown_is_not_found(admin):
    with pytest.raises(SnapshotNotFound):
        admin.get("no-such-row")


async def test_delete_unknown_is_not_found(admin):
    with pytest.raises(SnapshotNotFound):
        await admin.delete("no-such-row")


async def test_delete_of_the_continue_source_clears_continue_until_and_marks_deleted(admin, repo, engine, fake_port):
    """4g AC7: the fence keys on the continue source (the row stamped with the session's ``continue_until``)."""
    session = _session(repo)
    _with_continue_until(engine, repo, session.id)
    row = _row(engine, session.id, "tag-stop", retain_until=repo.get(session.id).continue_until)

    view = await admin.delete(row.id)

    assert view.state == SnapshotRowState.DELETED
    assert repo.get(session.id).continue_until is None
    assert repo.get_snapshot(row.id).state == SnapshotRowState.DELETED
    assert fake_port.count("delete_snapshot") == 1


async def test_delete_older_stop_row_keeps_continue_until(admin, repo, engine, fake_port):
    session = _session(repo)
    old = _row(engine, session.id, "tag-old")
    _row(engine, session.id, "tag-new")
    _with_continue_until(engine, repo, session.id)

    view = await admin.delete(old.id)

    assert view.state == SnapshotRowState.DELETED
    assert repo.get(session.id).continue_until is not None


async def test_delete_of_a_deleted_row_returns_it_without_a_port_call(admin, repo, engine, fake_port):
    session = _session(repo)
    row = _row(engine, session.id, "tag-gone", state=SnapshotRowState.DELETED)

    view = await admin.delete(row.id)

    assert view.id == row.id
    assert view.state == SnapshotRowState.DELETED
    assert fake_port.count("delete_snapshot") == 0


async def test_delete_of_a_taking_row_is_409(admin, repo, engine, fake_port):
    session = _session(repo)
    row = _row(engine, session.id, "tag-taking", state=SnapshotRowState.TAKING)

    with pytest.raises(SessionConflict):
        await admin.delete(row.id)

    assert fake_port.count("delete_snapshot") == 0


async def test_delete_of_the_marker_row_is_409(admin, repo, engine, fake_port):
    session = _session(repo)
    row = _row(engine, session.id, "tag-marker", state=SnapshotRowState.PENDING)
    _set_session(
        engine,
        session.id,
        snapshot_in_progress=row.id,
        snapshot_step=SnapshotStep.HOST,
        step_since=utcnow(),
        step_kind=CHECKPOINT_KIND,
        step_message_id=control_message_id(row.id),
    )

    with pytest.raises(SessionConflict):
        await admin.delete(row.id)

    assert fake_port.count("delete_snapshot") == 0


async def test_delete_losing_the_version_race_is_409_and_leaves_the_row(admin, repo, engine, fake_port, monkeypatch):
    session = _session(repo)
    _with_continue_until(engine, repo, session.id)
    row = _row(engine, session.id, "tag-race", retain_until=repo.get(session.id).continue_until)
    monkeypatch.setattr(repo, "clear_continue_until", lambda *_args: False)

    with pytest.raises(SessionConflict):
        await admin.delete(row.id)

    assert repo.get_snapshot(row.id).state == SnapshotRowState.READY
    assert fake_port.count("delete_snapshot") == 0


async def test_delete_failure_records_delete_failed(admin, repo, engine, fake_port):
    session = _session(repo)
    row = _row(engine, session.id, "tag-fail")
    fake_port.fail("delete_snapshot", ProviderError("boom"))

    with pytest.raises(SnapshotDeleteFailed):
        await admin.delete(row.id)

    assert repo.get_snapshot(row.id).state == SnapshotRowState.DELETE_FAILED


async def test_delete_of_the_last_source_of_a_continued_session_makes_no_guarded_clear(admin, repo, engine, fake_port):
    """CR-012: after a continue cleared ``continue_until`` and settled to WORK, the session has no continue source, so
    deleting the row a stop once stamped makes no clear write and no version bump."""
    from datetime import timedelta

    from codemie.rest_api.models.codeminions import utcnow

    session = _session(repo)
    row = _row(engine, session.id, "tag-stop", retain_until=utcnow() + timedelta(hours=1))
    _set_session(engine, session.id, state=SessionState.WORK, phase=SessionPhase.WORK, continue_until=None)
    version = repo.get(session.id).version

    view = await admin.delete(row.id)

    assert view.state == SnapshotRowState.DELETED
    assert repo.get(session.id).version == version


async def test_delete_while_session_is_resuming_is_409(admin, repo, engine, fake_port):
    """Deleting a snapshot while the owning session is actively RESUMING (Continue / restore) must return 409."""
    session = _session(repo)
    row = _row(engine, session.id, "tag-restoring")
    _set_session(engine, session.id, state=SessionState.RESUMING, phase=SessionPhase.WORK, continue_until=None)

    with pytest.raises(SessionConflict):
        await admin.delete(row.id)

    assert repo.get_snapshot(row.id).state == SnapshotRowState.READY
    assert fake_port.count("delete_snapshot") == 0


@pytest.mark.parametrize("missing", [False, True])
async def test_delete_with_runtime_unavailable_raises_before_any_write(
    repo, engine, fake_runtime, fake_port, fake_host, missing
):
    fake_runtime.available = False
    runtime = None if missing else fake_runtime
    admin = SnapshotAdminService(repo, runtime, SnapshotEngine(repo, runtime, fake_host))
    session = _session(repo)
    _with_continue_until(engine, repo, session.id)
    row = _row(engine, session.id, "tag-stop")

    with pytest.raises(CodeMinionsUnavailable):
        await admin.delete(row.id)

    assert repo.get(session.id).continue_until is not None
    assert repo.get_snapshot(row.id).state == SnapshotRowState.READY
    assert fake_port.calls == []
