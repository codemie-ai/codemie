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

"""The ``stop_requested_at`` clock of a stop intent (EPMCDME-19131): written with the reason (set once), kept by
``stopping``, ended by ``stopped``/``failed``/``resuming`` and by a stop given up (``stopping`` -> ``work``); stamped on
first sight for a legacy intent; and the stored ``session.interrupt`` row read by ``has_interrupt``."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel

from codemie.repository.codeminions_session_repository import (
    CodeMinionsSessionRepository,
    RowEnd,
    SnapshotStart,
)
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    utcnow,
)
from codemie.service.codeminions.channel.outbox import CHECKPOINT_KIND, ControlMessage
from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
]
EARLIER = utcnow() - timedelta(hours=1)


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine)


def _work(repo) -> CodeMinionsSession:
    created = repo.insert_session(user_id="u1", task="t", configuration={}, actor_name="cm-a")
    assert repo.transition(created.id, created.version, [SessionState.STARTING], SessionState.WORK, phase="work")
    return repo.get(created.id)


def _stamp(engine, session_id: str, **columns) -> None:
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(**columns))
        db.commit()


def _stopping_with_clock(repo) -> CodeMinionsSession:
    """A work session with a limit intent, checkpointing towards ``stopping`` (a live checkpoint step)."""
    stored = _work(repo)
    assert repo.request_stop(stored.id, LIMIT_REASON, at=EARLIER)
    return stored


def _same_instant(left, right) -> bool:
    return left.replace(tzinfo=None) == right.replace(tzinfo=None)


def test_request_stop_writes_the_clock_with_the_reason(repo):
    stored = _work(repo)
    before = utcnow()

    assert repo.request_stop(stored.id, LIMIT_REASON)

    session = repo.get(stored.id)
    assert session.stop_requested_reason == LIMIT_REASON
    assert session.stop_requested_at.replace(tzinfo=None) >= before.replace(tzinfo=None)
    assert session.version == stored.version


def test_request_stop_takes_the_given_instant(repo):
    stored = _work(repo)

    assert repo.request_stop(stored.id, LIMIT_REASON, at=EARLIER)

    assert _same_instant(repo.get(stored.id).stop_requested_at, EARLIER)


def test_the_clock_is_set_once(repo):
    stored = _work(repo)
    assert repo.request_stop(stored.id, LIMIT_REASON, at=EARLIER)

    assert not repo.request_stop(stored.id, "user", at=utcnow())

    session = repo.get(stored.id)
    assert (session.stop_requested_reason, _same_instant(session.stop_requested_at, EARLIER)) == (LIMIT_REASON, True)


def test_a_reason_keeps_an_existing_clock(repo, engine):
    stored = _work(repo)
    _stamp(engine, stored.id, stop_requested_at=EARLIER)

    assert repo.request_stop(stored.id, LIMIT_REASON, at=utcnow())

    assert _same_instant(repo.get(stored.id).stop_requested_at, EARLIER)


def test_stopping_keeps_the_clock_and_ends_the_reason(repo):
    stored = _stopping_with_clock(repo)

    assert repo.transition(stored.id, stored.version, [SessionState.WORK], SessionState.STOPPING)

    session = repo.get(stored.id)
    assert session.stop_requested_reason is None
    assert _same_instant(session.stop_requested_at, EARLIER)


@pytest.mark.parametrize("to", [SessionState.STOPPED, SessionState.FAILED])
def test_stopped_and_failed_clear_the_clock(repo, engine, to):
    stored = _stopping_with_clock(repo)
    _stamp(engine, stored.id, state=SessionState.STOPPING)

    assert repo.transition(stored.id, stored.version, [SessionState.STOPPING], to)

    assert repo.get(stored.id).stop_requested_at is None


def test_resuming_clears_the_clock(repo, engine):
    stored = _work(repo)
    _stamp(engine, stored.id, state=SessionState.SUSPENDED, stop_requested_at=EARLIER)

    assert repo.transition(stored.id, stored.version, [SessionState.SUSPENDED], SessionState.RESUMING)

    assert repo.get(stored.id).stop_requested_at is None


def _stop_checkpoint(repo, session: CodeMinionsSession, **kwargs) -> str:
    snapshot_id = repo.begin_snapshot(
        session.id,
        session.version,
        SnapshotReason.STOP,
        "tag-stop",
        SnapshotStart(to_state=SessionState.STOPPING),
        message=ControlMessage(CHECKPOINT_KIND, {"reason": "stop"}),
        **kwargs,
    )
    assert snapshot_id
    return snapshot_id


def test_a_checkpoint_into_stopping_keeps_the_clock(repo):
    stored = _stopping_with_clock(repo)

    _stop_checkpoint(repo, stored, stop_reason=LIMIT_REASON)

    session = repo.get(stored.id)
    assert (session.state, session.stop_requested_reason) == (SessionState.STOPPING, None)
    assert _same_instant(session.stop_requested_at, EARLIER)


def test_a_step_ending_in_failed_clears_the_clock(repo):
    stored = _stopping_with_clock(repo)
    snapshot_id = _stop_checkpoint(repo, stored)
    live = repo.get(stored.id)

    assert repo.end_step(
        stored.id, live.step_message_id, SessionState.FAILED, RowEnd(snapshot_id, SnapshotRowState.FAILED)
    )

    assert repo.get(stored.id).stop_requested_at is None


def test_a_stop_given_up_clears_the_clock(repo):
    stored = _stopping_with_clock(repo)
    snapshot_id = _stop_checkpoint(repo, stored)
    live = repo.get(stored.id)
    assert _same_instant(live.stop_requested_at, EARLIER)

    assert repo.end_step(
        stored.id, live.step_message_id, SessionState.WORK, RowEnd(snapshot_id, SnapshotRowState.FAILED)
    )

    assert repo.get(stored.id).stop_requested_at is None


def test_a_limit_stop_after_a_given_up_stop_stamps_now_not_the_old_value(repo):
    stored = _stopping_with_clock(repo)
    snapshot_id = _stop_checkpoint(repo, stored)
    live = repo.get(stored.id)
    assert repo.end_step(
        stored.id, live.step_message_id, SessionState.WORK, RowEnd(snapshot_id, SnapshotRowState.FAILED)
    )
    before = utcnow()

    assert repo.request_stop(stored.id, LIMIT_REASON)

    assert repo.get(stored.id).stop_requested_at.replace(tzinfo=None) >= before.replace(tzinfo=None)


def test_stamp_on_first_sight_stamps_a_legacy_intent_once(repo, engine):
    stored = _work(repo)
    _stamp(engine, stored.id, stop_requested_reason=LIMIT_REASON)
    first = utcnow()

    assert repo.stamp_stop_requested_at(stored.id, first)
    assert not repo.stamp_stop_requested_at(stored.id, first + timedelta(minutes=5))

    assert _same_instant(repo.get(stored.id).stop_requested_at, first)


def test_stamp_on_first_sight_needs_a_reason(repo):
    stored = _work(repo)

    assert not repo.stamp_stop_requested_at(stored.id, utcnow())

    assert repo.get(stored.id).stop_requested_at is None


def test_clear_limit_intent_clears_both_columns_of_a_limit_intent(repo):
    stored = _stopping_with_clock(repo)

    assert repo.clear_limit_intent(stored.id)

    session = repo.get(stored.id)
    assert (session.stop_requested_reason, session.stop_requested_at) == (None, None)
    assert session.version == stored.version


def test_clear_limit_intent_leaves_a_user_intent(repo):
    stored = _work(repo)
    assert repo.request_stop(stored.id, "user")

    assert not repo.clear_limit_intent(stored.id)

    assert repo.get(stored.id).stop_requested_reason == "user"


def test_has_interrupt_reads_the_stored_interrupt_row(repo):
    stored = _work(repo)
    snapshot_id = _stop_checkpoint(repo, stored, interrupt=True)
    live = repo.get(stored.id)

    assert repo.has_interrupt(stored.id, live.step_message_id)
    assert snapshot_id


def test_has_interrupt_is_false_without_an_interrupt_row(repo):
    stored = _work(repo)
    _stop_checkpoint(repo, stored)

    assert not repo.has_interrupt(stored.id, repo.get(stored.id).step_message_id)
