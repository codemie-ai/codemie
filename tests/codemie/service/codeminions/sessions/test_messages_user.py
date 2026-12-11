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

"""Recorded user messages and answers (``SessionMessages`` with ``record=True``) against a real (sqlite) database.

The ``user.*`` event and the outbox row are written in one transaction, under the event counter lock, and delivered
after the commit; an answer re-reads the open question inside that transaction. The bodies and the fixtures other
than ``engine`` are reused by ``test_messages_user_pg.py``.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import delete
from sqlmodel import Session, SQLModel, select

from codemie.service.codeminions.channel.content import MessageContent
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBinding,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    utcnow,
)
from codemie.service.codeminions.channel.errors import MessageTooLarge
from codemie.service.codeminions.channel.host_channel import OutboxHostChannel
from codemie.service.codeminions.sessions.events import record_user_input_in
from codemie.service.codeminions.sessions.messages import MessageTooBig, SessionMessages
from codemie.service.codeminions.sessions.refusals import Busy, QuestionClosed
from tests.codemie.service.codeminions.channel.fake_host import FakeRouter
from tests.codemie.service.codeminions.sessions import test_service_restore as restore
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsOwnerLease.__table__,
    CodeMinionsOutboxMessage.__table__,
]
TIME = "2026-11-22T10:00:00Z"

repo = restore.repo
service = restore.service
snapshots = restore.snapshots


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def events(engine):
    return CodeMinionsEventRepository(engine=engine)


@pytest.fixture
def sessions(engine):
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def sid(engine):
    """A ``work`` session with a claimed open binding."""
    with Session(engine) as db:
        session = CodeMinionsSession(user_id="u1", task="t", state=SessionState.WORK, phase=SessionPhase.WORK)
        db.add(session)
        db.flush()
        db.add(CodeMinionsBinding(session_id=session.id, actor_name=f"actor-{uuid4().hex[:12]}", claimed_at=utcnow()))
        db.commit()
        session_id = session.id
    yield session_id
    with Session(engine) as db:  # bindings, events, the counter and the outbox go with the session (ON DELETE CASCADE)
        db.exec(delete(CodeMinionsOutboxMessage).where(CodeMinionsOutboxMessage.session_id == session_id))
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == session_id))
        db.commit()


class IngestingChannel(OutboxHostChannel):
    """The real outbox writes; ``deliver`` stores one host ``agent.update`` instead of contacting a host, as an
    owner's poll that ingests the agent's next event while the message is being delivered would."""

    def __init__(self, engine, events: CodeMinionsEventRepository) -> None:
        router = FakeRouter()
        super().__init__(router.client(), router.address_of, engine=engine)
        self._events = events
        self.delivered: list[str] = []

    async def deliver(self, session_id, /):
        sid = str(session_id)
        self.delivered.append(sid)
        position = await asyncio.to_thread(self._events.position, sid)
        if position is None:
            await asyncio.to_thread(self._events.open_generation, sid, 0, "st-1", 0)
            position = await asyncio.to_thread(self._events.position, sid)
        seq = position.stored_seq + 1
        event = {"seq": seq, "time": TIME, "kind": "agent.update", "source": "agent", "payload": {}}
        await asyncio.to_thread(self._events.store_events, sid, position.generation, [event])


def _messages(sessions, events, host) -> SessionMessages:
    service = MagicMock()
    service.resume = AsyncMock()
    return SessionMessages(sessions, events, service, host)


def _events(engine, sid: str) -> list[CodeMinionsSessionEvent]:
    statement = (
        select(CodeMinionsSessionEvent)
        .where(CodeMinionsSessionEvent.session_id == sid)
        .order_by(CodeMinionsSessionEvent.ordinal)
    )
    with Session(engine) as db:
        return list(db.exec(statement).all())


def _outbox(engine, sid: str) -> list[CodeMinionsOutboxMessage]:
    statement = (
        select(CodeMinionsOutboxMessage)
        .where(CodeMinionsOutboxMessage.session_id == sid)
        .order_by(CodeMinionsOutboxMessage.ordinal)
    )
    with Session(engine) as db:
        return list(db.exec(statement).all())


def _snapshot(events, sid: str, seq: int, *question_ids: str) -> None:
    """Store a host ``agent.state`` snapshot of the current generation listing ``question_ids`` as open."""
    snapshot = {
        "seq": seq,
        "time": TIME,
        "kind": "agent.state",
        "source": "agent",
        "payload": {"state": "work", "turn": "awaiting_reply", "open_question_ids": list(question_ids)},
    }
    events.store_events(sid, events.position(sid).generation, [snapshot])


def _ask(events, sid: str, *question_ids: str) -> None:
    """Open a generation and store the host's ``agent.state`` snapshot that lists ``question_ids`` as open."""
    events.open_generation(sid, 0, "st-1", 0)
    _snapshot(events, sid, 1, *question_ids)


async def test_user_message_ordinal_below_agent_event_during_deliver(engine, events, sessions, sid):
    host = IngestingChannel(engine, events)

    await _messages(sessions, events, host).send_message(
        sid, MessageContent.of_text("look at the failing test"), record=True
    )

    assert host.delivered == [sid]
    stored = _events(engine, sid)
    [outbox] = _outbox(engine, sid)
    assert [(r.kind, r.source, r.payload) for r in stored] == [
        (
            "user.message",
            "user",
            {
                "text": "look at the failing test",
                "content": [{"type": "text", "text": "look at the failing test"}],
                "message_id": outbox.message_id,  # the event names its outbox message
            },
        ),
        ("agent.update", "agent", {}),
    ]
    assert stored[0].ordinal < stored[1].ordinal
    assert [(r.kind, r.payload) for r in _outbox(engine, sid)] == [
        ("session.message", {"content": [{"type": "text", "text": "look at the failing test"}], "options": {}})
    ]


async def test_concurrent_answers_one_question_closed(engine, events, sessions, sid):
    _ask(events, sid, "q-1")
    messages = _messages(sessions, events, IngestingChannel(engine, events))

    results = await asyncio.gather(
        messages.send_answer(sid, "q-1", "yes", record=True),
        messages.send_answer(sid, "q-1", "no", record=True),
        return_exceptions=True,
    )

    refused = [r for r in results if isinstance(r, BaseException)]
    assert len(refused) == 1 and isinstance(refused[0], QuestionClosed), results
    answers = [r for r in _events(engine, sid) if r.kind == "user.answer"]
    assert len(answers) == 1 and answers[0].payload["question_id"] == "q-1"
    assert [r.kind for r in _outbox(engine, sid)] == ["session.answer"]


async def test_answer_to_another_question_closed_and_writes_nothing(engine, events, sessions, sid):
    _ask(events, sid, "q-1")
    messages = _messages(sessions, events, IngestingChannel(engine, events))

    with pytest.raises(QuestionClosed):
        await messages.send_answer(sid, "q-2", "yes", record=True)

    assert [r.kind for r in _events(engine, sid)] == ["agent.state"]
    assert _outbox(engine, sid) == []


async def test_an_answer_naming_any_open_id_is_admitted(engine, events, sessions, sid):
    _ask(events, sid, "q-1", "q-2")
    messages = _messages(sessions, events, IngestingChannel(engine, events))

    await messages.send_answer(sid, "q-2", "yes", record=True)

    answers = [r for r in _events(engine, sid) if r.kind == "user.answer"]
    assert [a.payload["question_id"] for a in answers] == ["q-2"]


async def test_a_snapshot_listing_an_answered_id_does_not_reopen_it(engine, events, sessions, sid):
    _ask(events, sid, "q-1")
    messages = _messages(sessions, events, IngestingChannel(engine, events))
    await messages.send_answer(sid, "q-1", "yes", record=True)
    _snapshot(events, sid, 5, "q-1")  # stored after the answer, still lists the id

    with pytest.raises(QuestionClosed):
        await messages.send_answer(sid, "q-1", "again", record=True)

    assert len([r for r in _events(engine, sid) if r.kind == "user.answer"]) == 1


async def test_the_check_under_the_lock_refuses_a_closed_id(engine, events, sessions, sid):
    _ask(events, sid, "q-1")
    host = IngestingChannel(engine, events)
    with events.unit_of_work() as db:
        with pytest.raises(QuestionClosed):
            record_user_input_in(
                db, host, sid, ("user.answer", {"question_id": "q-9"}), ("session.answer", {}), question_id="q-9"
            )


async def test_busy_judged_before_the_wake(engine, events, sessions, sid):
    with Session(engine) as db:
        session = db.get(CodeMinionsSession, sid)
        session.state = SessionState.SUSPENDING
        db.add(session)
        db.commit()
    messages = _messages(sessions, events, IngestingChannel(engine, events))

    with pytest.raises(Busy):
        await messages.send_message(sid, MessageContent.of_text("hi"), record=True)

    messages._sessions.resume.assert_not_called()
    assert _events(engine, sid) == []
    assert _outbox(engine, sid) == []


async def test_unrecorded_message_writes_no_user_event(engine, events, sessions, sid):
    host = IngestingChannel(engine, events)

    await _messages(sessions, events, host).send_message(sid, MessageContent.of_text("hi"))

    assert [r.kind for r in _events(engine, sid)] == ["agent.update"]
    assert [r.kind for r in _outbox(engine, sid)] == ["session.message"]


async def test_continue_text_stored_and_enqueued_after_the_transition(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id = await restore._stopped(service, repo, snapshots, fake_port, fake_host)

    view = await service.continue_session(session_id, MessageContent.of_text("carry on"))

    assert view.state == SessionState.WORK
    enqueued = [c for c in fake_host.calls if c[0] == "enqueue"]
    assert enqueued == [
        ("enqueue", session_id, "session.message", {"content": [{"type": "text", "text": "carry on"}], "options": {}})
    ]
    assert fake_host.calls[-1][0] == "deliver"
    users = [(r.kind, r.source, r.payload) for r in _events(engine, session_id) if r.source == "user"]
    content = [{"type": "text", "text": "carry on"}]
    message_id = f"fake-{fake_host.calls.index(enqueued[0]) + 1}"  # the fake host's id of that enqueue
    assert users == [("user.message", "user", {"text": "carry on", "content": content, "message_id": message_id})]


async def test_continue_text_too_large_changes_nothing(service, repo, snapshots, engine, fake_port, fake_host):
    session_id = await restore._stopped(service, repo, snapshots, fake_port, fake_host)

    def too_large(kind, payload):
        raise MessageTooLarge("too large")

    fake_host.check = too_large
    with pytest.raises(MessageTooBig):
        await service.continue_session(session_id, MessageContent.of_text("x"))

    assert repo.get(session_id).state == SessionState.STOPPED
    assert fake_port.count("create") == 0
