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

"""The one fenced delete of a stop-tag row shared by the admin delete and the loop."""

from __future__ import annotations

from datetime import timedelta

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
    utcnow,
)
from codemie.service.codeminions.sessions.snapshots import SnapshotEngine
from codemie.service.codeminions.sessions.stop_tags import delete_stop_tag
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
]


@pytest.fixture
def db_engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(db_engine):
    return CodeMinionsSessionRepository(engine=db_engine)


@pytest.fixture
def snapshots(repo, fake_runtime, fake_host):
    return SnapshotEngine(repo, fake_runtime, fake_host)


def _session(repo, db_engine, continue_until=True, state: str | None = None) -> CodeMinionsSession:
    session = repo.insert_session(user_id="u-1", task="t", configuration={})
    if continue_until or state is not None:
        with Session(db_engine) as db:
            stored = db.get(CodeMinionsSession, session.id)
            if continue_until:
                stored.continue_until = utcnow() + timedelta(hours=1)
            if state is not None:
                stored.state = state
                stored.phase = SessionPhase.WORK
            db.add(stored)
            db.commit()
    return repo.get(session.id)


def _set_state(db_engine, session_id: str, state: str) -> None:
    """A concurrent writer (a continue or a restore) moving the session after the loop listed its rows."""
    with Session(db_engine) as db:
        stored = db.get(CodeMinionsSession, session_id)
        stored.state = state
        stored.version += 1
        db.add(stored)
        db.commit()


def _row(
    db_engine,
    session_id: str,
    tag: str,
    position: tuple[int, int] | None = None,
    *,
    source: bool = True,
    reason: str = SnapshotReason.STOP,
) -> CodeMinionsSessionSnapshot:
    """A ``ready`` row (a stop row by default); without ``position`` it is a stop taken while suspended (the
    relabelled suspend row). With ``source`` it is stamped as ``_stamp_stop`` stamps the continue source: its
    ``retain_until`` is the session's ``continue_until`` (a fresh stamp later than any earlier one when unset)."""
    generation, seq = position if position is not None else (None, None)
    with Session(db_engine) as db:
        stamp = None
        if source:
            stamp = db.get(CodeMinionsSession, session_id).continue_until or utcnow() + timedelta(hours=1)
        row = CodeMinionsSessionSnapshot(
            session_id=session_id,
            tag_name=tag,
            reason=reason,
            state=SnapshotRowState.READY,
            uid=f"uid-{tag}",
            transcript_generation=generation,
            transcript_seq=seq,
            retain_until=stamp,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row


async def test_newest_stop_row_without_continue_until_makes_no_write(repo, db_engine, snapshots, fake_port):
    """CR-012: with no open window there is no continue source to fence, so no guarded clear and no version bump."""
    session = _session(repo, db_engine, continue_until=False)
    row = _row(db_engine, session.id, "tag-stop")

    state = await delete_stop_tag(repo, snapshots, row)

    assert state == SnapshotRowState.DELETED
    assert repo.get(session.id).version == session.version
    assert fake_port.count("delete_snapshot") == 1


async def test_newest_stop_row_clears_continue_until(repo, db_engine, snapshots):
    session = _session(repo, db_engine)
    row = _row(db_engine, session.id, "tag-stop")

    assert await delete_stop_tag(repo, snapshots, row) == SnapshotRowState.DELETED
    assert repo.get(session.id).continue_until is None


async def test_lost_guard_returns_none_and_deletes_nothing(repo, db_engine, snapshots, fake_port, monkeypatch):
    session = _session(repo, db_engine)
    row = _row(db_engine, session.id, "tag-stop")
    monkeypatch.setattr(repo, "clear_continue_until", lambda *_args: False)

    assert await delete_stop_tag(repo, snapshots, row) is None
    assert repo.get_snapshot(row.id).state == SnapshotRowState.READY
    assert fake_port.count("delete_snapshot") == 0


async def test_version_change_before_the_clear_leaves_the_tag(repo, db_engine, snapshots, fake_port, monkeypatch):
    session = _session(repo, db_engine)
    row = _row(db_engine, session.id, "tag-stop")
    real_clear = repo.clear_continue_until

    def racing(session_id: str, version: int) -> bool:
        real_clear(session_id, version)  # a concurrent writer wins the fence first
        return real_clear(session_id, version)

    monkeypatch.setattr(repo, "clear_continue_until", racing)

    assert await delete_stop_tag(repo, snapshots, row) is None
    assert fake_port.count("delete_snapshot") == 0


async def test_older_stop_row_is_deleted_without_touching_the_session(repo, db_engine, snapshots, fake_port):
    session = _session(repo, db_engine)
    old = _row(db_engine, session.id, "tag-old", source=False)
    _row(db_engine, session.id, "tag-new")
    before = repo.get(session.id)

    assert await delete_stop_tag(repo, snapshots, old) == SnapshotRowState.DELETED
    after = repo.get(session.id)
    assert after.continue_until == before.continue_until
    assert after.version == before.version
    assert fake_port.count("delete_snapshot") == 1


async def test_retained_only_deletes_newest_row_of_a_still_stopped_session(repo, db_engine, snapshots, fake_port):
    session = _session(repo, db_engine, state=SessionState.STOPPED)
    row = _row(db_engine, session.id, "tag-stop")

    assert await delete_stop_tag(repo, snapshots, row, retained_only=True) == SnapshotRowState.DELETED
    assert fake_port.count("delete_snapshot") == 1


@pytest.mark.parametrize("state", [SessionState.STOPPED, SessionState.FAILED])
async def test_retained_only_deletes_the_tag_of_a_revoked_ended_session_without_stop_reason(
    repo, db_engine, snapshots, fake_port, state
):
    session = _session(repo, db_engine, continue_until=False, state=state)
    with Session(db_engine) as db:
        stored = db.get(CodeMinionsSession, session.id)
        stored.revoked = True
        db.add(stored)
        db.commit()
    row = _row(db_engine, session.id, "tag-revoked", source=False)

    assert await delete_stop_tag(repo, snapshots, row, retained_only=True) == SnapshotRowState.DELETED
    assert fake_port.count("delete_snapshot") == 1


@pytest.mark.parametrize("older", [False, True])
async def test_retained_only_leaves_the_tag_of_a_session_moved_after_listing(
    repo, db_engine, snapshots, fake_port, older
):
    session = _session(repo, db_engine, state=SessionState.STOPPED)
    old = _row(db_engine, session.id, "tag-old", source=False)
    new = _row(db_engine, session.id, "tag-new")
    row = old if older else new
    _set_state(db_engine, session.id, SessionState.RESUMING)
    before = repo.get(session.id)

    assert await delete_stop_tag(repo, snapshots, row, retained_only=True) is None
    assert repo.get_snapshot(row.id).state == SnapshotRowState.READY
    assert fake_port.count("delete_snapshot") == 0
    after = repo.get(session.id)
    assert (after.version, after.continue_until) == (before.version, before.continue_until)


@pytest.mark.parametrize("retained_only", [False, True])
async def test_newest_transcript_stop_row_delete_clears_continue_until(
    repo, db_engine, snapshots, fake_port, retained_only
):
    """4d AC3: a work stop (a row with its stop position) continues from its tag too, so deleting the newest one
    clears ``continue_until`` through the fence."""
    session = _session(repo, db_engine, state=SessionState.STOPPED)
    row = _row(db_engine, session.id, "tag-stop", position=(1, 9))

    assert await delete_stop_tag(repo, snapshots, row, retained_only=retained_only) == SnapshotRowState.DELETED

    after = repo.get(session.id)
    assert (after.version, after.continue_until) == (session.version + 1, None)
    assert fake_port.count("delete_snapshot") == 1


# --- 4g AC7: the fence keys on the continue source, of any reason ---------------------------------------------------


@pytest.mark.parametrize("retained_only", [False, True])
async def test_a_non_stop_continue_source_is_fenced(repo, db_engine, snapshots, fake_port, retained_only):
    """The fallback source chosen at the stop (a suspend row here) keeps the continue fence: deleting its tag clears
    ``continue_until`` through the version-guarded write first."""
    session = _session(repo, db_engine, state=SessionState.STOPPED)
    row = _row(db_engine, session.id, "tag-suspend", reason=SnapshotReason.SUSPEND)
    assert repo.continue_source(session.id).id == row.id

    assert await delete_stop_tag(repo, snapshots, row, retained_only=retained_only) == SnapshotRowState.DELETED

    after = repo.get(session.id)
    assert (after.version, after.continue_until) == (session.version + 1, None)


async def test_a_newest_stop_row_that_is_not_the_continue_source_leaves_the_window(
    repo, db_engine, snapshots, fake_port
):
    """The newest stop row is no longer the fence's key: when the stop chose an older row as the source, deleting
    the stop row's tag leaves ``continue_until`` and the version alone."""
    session = _session(repo, db_engine)
    _row(db_engine, session.id, "tag-suspend", reason=SnapshotReason.SUSPEND)
    stop_row = _row(db_engine, session.id, "tag-stop", source=False)

    assert await delete_stop_tag(repo, snapshots, stop_row) == SnapshotRowState.DELETED

    after = repo.get(session.id)
    assert (after.version, after.continue_until) == (session.version, session.continue_until)


async def test_deleting_a_stale_stamped_row_of_a_session_with_no_window_makes_no_write(
    repo, db_engine, snapshots, fake_port
):
    """CR-001/CR-012: the fence reads ``continue_source`` alone. With no open window (a stop that chose no source,
    after an earlier stop's stamp) no row is the source: the delete makes no guarded clear and no version bump."""
    session = _session(repo, db_engine, continue_until=False, state=SessionState.STOPPED)
    row = _row(db_engine, session.id, "tag-stop")  # stamped by an earlier stop; the window was since cleared

    assert await delete_stop_tag(repo, snapshots, row, retained_only=True) == SnapshotRowState.DELETED

    after = repo.get(session.id)
    assert (after.version, after.continue_until) == (session.version, None)
    assert fake_port.count("delete_snapshot") == 1


async def test_deleting_a_failed_continue_s_source_makes_no_write(repo, db_engine, snapshots, fake_port):
    """CR-012: a failed continue already cleared its window, so deleting its source (the newest stamp) needs no
    clear: the version stays."""
    session = _session(repo, db_engine, continue_until=False, state=SessionState.FAILED)
    with Session(db_engine) as db:
        stored = db.get(CodeMinionsSession, session.id)
        stored.stop_reason = "user"
        db.add(stored)
        db.commit()
    row = _row(db_engine, session.id, "tag-stop")
    assert repo.continue_source(session.id).id == row.id
    before = repo.get(session.id)

    assert await delete_stop_tag(repo, snapshots, row, retained_only=True) == SnapshotRowState.DELETED

    assert repo.get(session.id).version == before.version


async def test_delete_stop_tag_returns_none_while_session_is_resuming(repo, db_engine, snapshots, fake_port):
    """Even when retained_only=False and continue_until is already cleared, RESUMING blocks deleting the tag."""
    session = _session(repo, db_engine, continue_until=False, state=SessionState.RESUMING)
    row = _row(db_engine, session.id, "tag-restoring")

    assert await delete_stop_tag(repo, snapshots, row, retained_only=False) is None
    assert repo.get_snapshot(row.id).state == SnapshotRowState.READY
    assert fake_port.count("delete_snapshot") == 0
