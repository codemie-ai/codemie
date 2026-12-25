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

"""The backend-only append (`append_user_event_in`): user.message, user.answer and session.status, no E3 validation.

Reuses the fixtures of ``test_events_append.py``.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import update
from sqlmodel import Session

from codemie.rest_api.models.codeminions import (
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    EventOrigin,
    SessionState,
    utcnow,
)
from codemie.service.codeminions.sessions.events import (
    BackendEventRefused,
    append_llm_refused,
    append_user_event_in,
)
from codemie.service.codeminions.sessions.user_kinds import (
    BACKEND_SOURCES,
    LLM_REFUSED,
    SESSION_STATUS,
    USER_ANSWER,
    USER_MESSAGE,
    VISIBLE_KINDS,
    status_of,
)
from tests.codemie.service.codeminions.sessions import test_events_append as cases

engine = cases.engine
events = cases.events
sessions = cases.sessions
sid = cases.sid
_rows = cases._rows

TIME = "2026-11-22T10:00:00Z"


def _append(engine, events, sid, kind, payload):
    with events.unit_of_work() as db:
        row = append_user_event_in(db, sid, kind, payload, time=TIME, events=events)
        db.commit()
    return row


def test_user_message_stored_with_source_user(engine, events, sid):
    row = _append(engine, events, sid, USER_MESSAGE, {"text": "hi"})

    assert (row.origin, row.source, row.generation, row.seq, row.kind) == (
        EventOrigin.GATEWAY,
        "user",
        0,
        1,
        "user.message",
    )
    stored = _rows(engine, sid)
    assert [(r.origin, r.source, r.generation, r.kind, r.payload, r.time) for r in stored] == [
        (EventOrigin.GATEWAY, "user", 0, "user.message", {"text": "hi"}, TIME)
    ]


def test_user_answer_stored_with_source_user(engine, events, sid):
    _append(engine, events, sid, USER_ANSWER, {"question_id": "q1", "answer": "yes"})

    assert [(r.source, r.kind) for r in _rows(engine, sid)] == [("user", "user.answer")]


def test_session_status_stored_with_source_platform(engine, events, sid):
    _append(engine, events, sid, SESSION_STATUS, {"status": "working"})

    assert [(r.source, r.kind) for r in _rows(engine, sid)] == [("platform", "session.status")]


def test_backend_kinds_share_the_gateway_seq(engine, events, sid):
    _append(engine, events, sid, USER_MESSAGE, {"text": "a"})
    second = _append(engine, events, sid, SESSION_STATUS, {"status": "working"})

    assert second.seq == 2


@pytest.mark.parametrize("kind", ["agent.message", "approval.requested", "event.rejected", "no.such.kind"])
def test_non_backend_kinds_refused(engine, events, sid, kind):
    with events.unit_of_work() as db:
        with pytest.raises(BackendEventRefused):
            append_user_event_in(db, sid, kind, {}, time=TIME, events=events)

    assert _rows(engine, sid) == []


def test_non_strict_json_refused(engine, events, sid):
    with events.unit_of_work() as db:
        with pytest.raises(BackendEventRefused, match="strict JSON"):
            append_user_event_in(db, sid, USER_MESSAGE, {"text": float("nan")}, time=TIME, events=events)


def test_over_event_max_bytes_refused(engine, events, sid):
    with events.unit_of_work() as db:
        with pytest.raises(BackendEventRefused, match="event_max_bytes"):
            append_user_event_in(db, sid, USER_MESSAGE, {"text": "x" * 2_000_000}, time=TIME, events=events)


def test_backend_sources_map():
    assert BACKEND_SOURCES == {
        USER_MESSAGE: "user",
        USER_ANSWER: "user",
        SESSION_STATUS: "platform",
        LLM_REFUSED: "gateway",
        "message.refused": "platform",
        "quota.warning": "platform",
    }


def test_visible_kinds_are_the_twenty_three():
    assert {
        "user.message",
        "user.answer",
        "agent.update",
        "agent.turn_end",
        "agent.question",
        "setup.log",
        "setup.done",
        "setup.phase",
        "session.phase",
        "message.refused",
        "approval.requested",
        "approval.decided",
        "gateway.decision",
        "gateway.summary",
        "agent.start",
        "background.task.started",
        "background.task.event",
        "background.task.ended",
        "background.turn.started",
        "background.turn.ended",
        "session.status",
        "llm.refused",
        "quota.warning",
    } == VISIBLE_KINDS


@pytest.mark.parametrize(
    ("state", "status"),
    [
        (SessionState.STARTING, "starting"),
        (SessionState.WORK, "working"),
        (SessionState.SUSPENDING, "falling_asleep"),
        (SessionState.SUSPENDED, "sleeping"),
        (SessionState.RESUMING, "waking"),
        (SessionState.STOPPING, "stopping"),
        (SessionState.STOPPED, "stopped"),
        (SessionState.FAILED, "failed"),
    ],
)
def test_status_of(state, status):
    assert status_of(state) == status
    assert status_of(state.value) == status


REFUSAL = {"reason": "budget_exceeded", "scope": "project", "model": "m1"}


def _backdate(engine, sid, minutes):
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSessionEvent)
            .where(CodeMinionsSessionEvent.session_id == sid, CodeMinionsSessionEvent.kind == LLM_REFUSED)
            .values(stored_at=utcnow() - timedelta(minutes=minutes))
        )
        db.commit()


@pytest.mark.asyncio
async def test_append_llm_refused_throttle(engine, events, sid):
    state_before = _state(engine, sid)

    assert await append_llm_refused(sid, REFUSAL, events=events) is True
    assert [(r.source, r.kind, r.payload) for r in _rows(engine, sid)] == [("gateway", LLM_REFUSED, REFUSAL)]

    assert await append_llm_refused(sid, REFUSAL, events=events) is False
    assert len(_rows(engine, sid)) == 1

    _backdate(engine, sid, 2)
    assert await append_llm_refused(sid, REFUSAL, events=events) is True
    assert len(_rows(engine, sid)) == 2
    assert _state(engine, sid) == state_before


@pytest.mark.asyncio
async def test_llm_refused_throttle_is_per_turn(engine, events, sid):
    def boundary(kind, source):
        with events.unit_of_work() as db:
            events.insert_gateway_event_in(db, sid, kind, {}, "2026-11-25T10:00:00Z", source=source)
            db.commit()

    assert await append_llm_refused(sid, REFUSAL, events=events) is True
    assert await append_llm_refused(sid, REFUSAL, events=events) is False  # same turn, within 60 s
    boundary("agent.turn_end", "agent")
    assert await append_llm_refused(sid, REFUSAL, events=events) is True  # new turn, within 60 s of the last
    assert await append_llm_refused(sid, REFUSAL, events=events) is False
    boundary("user.message", "user")  # a user message closes the turn with no agent.turn_end
    assert await append_llm_refused(sid, REFUSAL, events=events) is True
    assert len([r for r in _rows(engine, sid) if r.kind == LLM_REFUSED]) == 3


@pytest.mark.asyncio
async def test_append_llm_refused_ignores_an_agent_source_event(engine, events, sid):
    with events.unit_of_work() as db:
        events.insert_gateway_event_in(db, sid, LLM_REFUSED, REFUSAL, "2026-11-24T10:00:00Z", source="agent")
        db.commit()

    assert await append_llm_refused(sid, REFUSAL, events=events) is True
    assert [r.source for r in _rows(engine, sid)] == ["agent", "gateway"]


def _state(engine, sid):
    with Session(engine) as db:
        row = db.get(CodeMinionsSession, sid)
        return (row.state, row.updated_at, row.state_since)
