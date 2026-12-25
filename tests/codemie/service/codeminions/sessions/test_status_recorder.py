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

"""The ``session.status`` recorder: one backend-only event per real transition, inside the caller's transaction."""

from __future__ import annotations

import pytest
from sqlmodel import Session, SQLModel, select

from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionState,
)
from codemie.service.codeminions.sessions.errors import SessionNotFound
from codemie.service.codeminions.sessions.events import make_status_recorder
from codemie.service.codeminions.sessions.user_kinds import FailureReason
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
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
def sid(engine):
    return CodeMinionsSessionRepository(engine=engine).insert_session(user_id="u1", task="t", configuration={}).id


def _rows(engine, sid: str) -> list[CodeMinionsSessionEvent]:
    statement = select(CodeMinionsSessionEvent).where(CodeMinionsSessionEvent.session_id == sid)
    with Session(engine) as db:
        return list(db.exec(statement.order_by(CodeMinionsSessionEvent.ordinal)).all())


def test_status_recorder_appends_exactly_one_event_with_the_payload(engine, sid):
    recorder = make_status_recorder(CodeMinionsEventRepository(engine=engine))
    with Session(engine) as db:
        recorder(db, sid, SessionState.WORK, SessionState.FAILED, {"failure_reason": FailureReason.SETUP_FAILED})
        db.commit()
    (row,) = _rows(engine, sid)
    assert (row.kind, row.source, row.generation) == ("session.status", "platform", 0)
    assert row.payload["status"] == "failed"
    assert row.payload["reason"] == "setup_failed"


def test_status_recorder_appends_nothing_for_an_unchanged_state(engine, sid):
    recorder = make_status_recorder(CodeMinionsEventRepository(engine=engine))
    with Session(engine) as db:
        recorder(db, sid, SessionState.WORK, SessionState.WORK, {})
        db.commit()
    assert _rows(engine, sid) == []


def test_status_recorder_failure_propagates_and_rolls_back(engine, sid):
    recorder = make_status_recorder(CodeMinionsEventRepository(engine=engine))
    with Session(engine) as db:
        recorder(db, sid, SessionState.WORK, SessionState.STOPPED, {})
        with pytest.raises(SessionNotFound):  # the append's refusal is never swallowed
            recorder(db, "no-such-session", SessionState.WORK, SessionState.STOPPED, {})
        db.rollback()
    assert _rows(engine, sid) == []


def test_repository_without_a_recorder_is_unchanged(engine):
    assert CodeMinionsSessionRepository(engine=engine).recorder is None
    recorder = make_status_recorder()
    assert CodeMinionsSessionRepository(engine=engine, recorder=recorder).recorder is recorder
