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

"""The durable answer while stopped (AC9): stored without a sandbox, applied once on continue, never for approvals,
dropped by Clear."""

from __future__ import annotations

import pytest
from sqlmodel import Session, SQLModel, select

from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_quota_repository import saved_session_ids, stranded_answer_session_ids
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsOwnerLease,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    utcnow,
)
from codemie.rest_api.models.codeminions_quota import CodeMinionsPendingAnswer
from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions.event_kinds import AGENT_QUESTION, AGENT_TURN_END, USER_MESSAGE
from codemie.service.codeminions.quota import pending_answers
from codemie.service.codeminions.sessions.refusals import ApprovalNotStorable, QuestionClosed, QuestionUnknown
from tests.codemie.service.codeminions.sessions.conftest import fake_host  # noqa: F401  # fixture
from tests.codemie.service.codeminions_chat.test_turn_sender import (  # noqa: F401  # the sender's autouse fixtures
    claims,
    models,
    enabled,
    no_files_to_send,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsPendingAnswer.__table__,
]
SID = "s-1"
ASK = {"question_id": "q-1", "questions": [{"question": "Which environment?"}]}


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    with Session(engine) as db:
        db.add(
            CodeMinionsSession(id=SID, user_id="u1", task="t", state="stopped", stop_reason="limit", size="standard")
        )
        db.commit()
    yield engine
    engine.dispose()


def _event(engine, kind: str, payload: dict) -> None:
    events = CodeMinionsEventRepository(engine=engine)
    with events.unit_of_work() as db:
        events.insert_gateway_event_in(db, SID, kind, payload, "2026-01-01T00:00:00Z")
        db.commit()


def _rows(engine) -> list[CodeMinionsPendingAnswer]:
    with Session(engine) as db:
        return list(db.exec(select(CodeMinionsPendingAnswer)).all())


def _store(engine, question_id: str = "q-1", answer: str = "staging", file_names=()) -> bool:
    with Session(engine) as db:
        stored = pending_answers.store(db, SID, question_id, answer, file_names)
        db.commit()
    return stored


def test_an_answer_to_the_open_question_is_stored_with_the_text_from_the_events(engine):
    _event(engine, AGENT_QUESTION, ASK)

    assert _store(engine) is True

    [row] = _rows(engine)
    assert (row.session_id, row.question_id, row.question_text, row.answer) == (
        SID,
        "q-1",
        "Which environment?",
        "staging",
    )
    assert row.applied_at is None


def test_a_repeat_submission_replaces_the_kept_answer_until_it_is_applied(engine, fake_host):  # noqa: F811
    _event(engine, AGENT_QUESTION, ASK)
    _store(engine, answer="staging")

    assert _store(engine, answer="production") is True

    assert [row.answer for row in _rows(engine)] == ["production"]
    with Session(engine) as db:
        pending_answers.apply(db, fake_host, SID)
        db.commit()
    assert _store(engine, answer="late") is False
    assert [row.answer for row in _rows(engine)] == ["production"]


def test_an_unknown_id_is_rejected(engine):
    _event(engine, AGENT_QUESTION, ASK)

    with pytest.raises(QuestionUnknown):
        _store(engine, "q-404")

    assert _rows(engine) == []


@pytest.mark.parametrize("closer", [USER_MESSAGE, AGENT_TURN_END])
def test_a_closed_id_is_rejected(engine, closer):
    _event(engine, AGENT_QUESTION, ASK)
    _event(engine, closer, {})

    with pytest.raises(QuestionClosed):
        _store(engine)

    assert _rows(engine) == []


def test_an_older_question_is_closed_by_a_newer_one(engine):
    _event(engine, AGENT_QUESTION, ASK)
    _event(engine, AGENT_QUESTION, {"question_id": "q-2", "questions": [{"question": "And the region?"}]})

    with pytest.raises(QuestionClosed):
        _store(engine, "q-1")
    assert _store(engine, "q-2") is True


CANCELLED = {"stopReason": "cancelled", "input_message_id": "m-1"}


def _live_shutdown_sequence(engine) -> None:
    """The stand's journal: a question, the limit stop (checkpoint, sandbox SIGTERM turn end, stopped)."""
    _event(engine, AGENT_QUESTION, ASK)
    _event(engine, "agent.state", {"turn": "awaiting_reply", "open_question_ids": ["q-1"]})
    _event(engine, "session.status", {"status": "stopping", "reason": "limit"})
    _event(engine, "checkpoint.done", {})
    _event(engine, AGENT_TURN_END, CANCELLED)
    _event(engine, "agent.state", {"turn": "none", "state": "stopped", "open_questions": []})
    _event(engine, "session.stopped", {})
    _event(engine, "session.status", {"status": "stopped", "reason": "limit"})


def test_a_shutdown_turn_end_does_not_close_the_question_so_the_answer_is_stored(engine):
    _live_shutdown_sequence(engine)

    assert _store(engine) is True

    assert [row.question_id for row in _rows(engine)] == ["q-1"]


def test_the_question_of_a_limit_stopped_session_is_still_asked_after_the_shutdown_turn_end(engine):
    from codemie.service.codeminions_chat.user_sessions import _asleep_questions

    _live_shutdown_sequence(engine)

    assert _asleep_questions(CodeMinionsEventRepository(engine=engine), [SID], {}) == {SID: "q-1"}


@pytest.mark.parametrize(
    "closer, payload",
    [
        (AGENT_TURN_END, {"stopReason": "end_turn"}),
        (AGENT_TURN_END, {"stopReason": "error"}),
        (USER_MESSAGE, {}),
        ("user.answer", {}),
    ],
)
def test_a_real_closer_after_the_shutdown_turn_end_still_closes_the_question(engine, closer, payload):
    from codemie.service.codeminions_chat.user_sessions import _asleep_questions

    _live_shutdown_sequence(engine)
    _event(engine, closer, payload)

    with pytest.raises(QuestionClosed):
        _store(engine)
    assert _asleep_questions(CodeMinionsEventRepository(engine=engine), [SID], {}) == {}


def test_a_real_closer_before_the_shutdown_turn_end_still_closes_the_question(engine):
    from codemie.service.codeminions_chat.user_sessions import _asleep_questions

    _event(engine, AGENT_QUESTION, ASK)
    _event(engine, "user.answer", {})
    _event(engine, AGENT_TURN_END, CANCELLED)

    with pytest.raises(QuestionClosed):
        _store(engine)
    assert _asleep_questions(CodeMinionsEventRepository(engine=engine), [SID], {}) == {}


@pytest.mark.parametrize("question_id", ["apr-1", "gw:7"])
def test_an_approval_is_rejected_even_when_the_events_hold_it(engine, question_id):
    _event(engine, AGENT_QUESTION, {"question_id": question_id, "questions": [{"question": "Run rm?"}]})

    with pytest.raises(ApprovalNotStorable):
        _store(engine, question_id)

    assert _rows(engine) == []


def test_continue_applies_the_answer_once_through_the_user_event_and_the_outbox(engine, fake_host):  # noqa: F811
    _event(engine, AGENT_QUESTION, ASK)
    _store(engine)

    for expected in (1, 0):  # the second continue finds nothing to apply
        with Session(engine) as db:
            assert pending_answers.apply(db, fake_host, SID) == expected
            db.commit()

    enqueued = [call for call in fake_host.calls if call[0] == "enqueue"]
    assert len(enqueued) == 1
    assert enqueued[0][2] == "session.message"
    assert "Which environment?" in str(enqueued[0][3]) and "staging" in str(enqueued[0][3])
    with Session(engine) as db:
        sent = db.exec(select(CodeMinionsSessionEvent).where(CodeMinionsSessionEvent.kind == USER_MESSAGE)).all()
    assert len(sent) == 1
    assert _rows(engine)[0].applied_at is not None


def test_a_crash_before_the_commit_leaves_the_answer_unapplied_and_retried(engine, fake_host):  # noqa: F811
    _event(engine, AGENT_QUESTION, ASK)
    _store(engine)

    with Session(engine) as db:
        assert pending_answers.apply(db, fake_host, SID) == 1
        db.rollback()  # the crash

    assert _rows(engine)[0].applied_at is None
    with Session(engine) as db:
        assert pending_answers.apply(db, fake_host, SID) == 1
        db.commit()
    assert _rows(engine)[0].applied_at is not None


def test_a_missing_question_text_is_rebuilt_from_the_events(engine, fake_host):  # noqa: F811
    _event(engine, AGENT_QUESTION, ASK)
    _store(engine)
    with Session(engine) as db:
        row = db.exec(select(CodeMinionsPendingAnswer)).one()
        row.question_text = ""
        db.add(row)
        db.commit()

    with Session(engine) as db:
        pending_answers.apply(db, fake_host, SID)
        db.commit()

    [enqueued] = [call for call in fake_host.calls if call[0] == "enqueue"]
    assert "Which environment?" in str(enqueued[3])


def test_clear_drops_the_sessions_rows(engine):
    _event(engine, AGENT_QUESTION, ASK)
    _store(engine)

    with Session(engine) as db:
        assert pending_answers.drop(db, SID) == 1
        db.commit()

    assert _rows(engine) == []


# --- the chat delivery: a limit-stopped session keeps the answer and never calls continue ----------------------------


@pytest.mark.asyncio
async def test_the_chat_keeps_the_answer_of_a_limit_stopped_session_and_does_not_continue(monkeypatch):
    from tests.codemie.service.codeminions_chat import test_turn_sender as t

    async def nothing(self, *args, **kwargs):
        return None

    monkeypatch.setattr(t.TurnSync, "bind", nothing)
    monkeypatch.setattr(t.TurnSync, "settle_resume", nothing)

    class Service(t.FakeUserSessions):
        async def limit_refuses(self, user, session_id):
            return True

        async def store_pending_answer(self, user, session_id, question_id, answer, file_names=()):
            return self._go("store", session_id, question_id, answer)

    service = Service([t._view(state="stopped", status="stopped", stop_reason="limit", asleep_question_id="q-1")])
    sender = t._sender(service)
    monkeypatch.setattr(sender, "frames", lambda message, start: "stream")

    assert await sender.send(t._message()) == "stream"

    assert [call[0] for call in service.calls] == ["store"]
    assert service.calls[0][1:3] == ("s-1", "q-1")


@pytest.mark.asyncio
async def test_the_chat_continues_a_limit_stopped_session_once_the_limit_allows_a_turn(monkeypatch):
    from tests.codemie.service.codeminions_chat import test_turn_sender as t

    async def nothing(self, *args, **kwargs):
        return None

    monkeypatch.setattr(t.TurnSync, "bind", nothing)
    monkeypatch.setattr(t.TurnSync, "settle_resume", nothing)

    async def fake_delivery(user_sessions, user, session_id, conversation_id, text, **_):
        return MessageContent.of_text(text)

    monkeypatch.setattr(t.sender_module, "deliver_before_message", fake_delivery)

    class Service(t.FakeUserSessions):
        async def limit_refuses(self, user, session_id):
            return False

        async def store_pending_answer(self, user, session_id, question_id, answer, file_names=()):
            self._go("store", session_id, question_id, answer)
            return True

        async def continue_(self, user, session_id, content=None, *, epoch=None, apply_answers=True):
            return self._go("continue", session_id, apply_answers)

        async def apply_pending_answers(self, user, session_id):
            self._go("apply", session_id)

    service = Service([t._view(state="stopped", status="stopped", stop_reason="limit", asleep_question_id="q-1")])
    sender = t._sender(service)
    monkeypatch.setattr(sender, "frames", lambda message, start: "stream")

    await sender.send(t._message())

    assert [call[0] for call in service.calls] == ["store", "continue", "apply"]
    assert service.calls[1][2] is False  # the replay waits for the files


@pytest.mark.asyncio
async def test_the_chat_does_not_claim_a_saved_answer_that_was_already_applied(monkeypatch):
    from tests.codemie.service.codeminions_chat import test_turn_sender as t

    async def nothing(self, *args, **kwargs):
        return None

    monkeypatch.setattr(t.TurnSync, "bind", nothing)
    monkeypatch.setattr(t.TurnSync, "settle_resume", nothing)

    class Service(t.FakeUserSessions):
        async def limit_refuses(self, user, session_id):
            return True

        async def store_pending_answer(self, user, session_id, question_id, answer, file_names=()):
            return False

    service = Service([t._view(state="stopped", status="stopped", stop_reason="limit", asleep_question_id="q-1")])
    sender = t._sender(service)
    monkeypatch.setattr(sender, "frames", lambda message, start: "stream")

    with pytest.raises(Exception) as raised:
        await sender.send(t._message())

    assert "question_not_open" in str(getattr(raised.value, "details", ""))


def test_saved_session_ids_lists_only_sessions_with_an_unapplied_row(engine, fake_host):  # noqa: F811
    with Session(engine) as db:
        db.add(
            CodeMinionsSession(id="s-2", user_id="u1", task="t", state="stopped", stop_reason="limit", size="standard")
        )
        db.add(
            CodeMinionsSession(id="s-3", user_id="u1", task="t", state="stopped", stop_reason="limit", size="standard")
        )
        db.commit()
    _event(engine, AGENT_QUESTION, ASK)
    _store(engine)
    with Session(engine) as db:
        db.add(
            CodeMinionsPendingAnswer(
                session_id="s-2", question_id="q-1", question_text="", answer="x", applied_at=utcnow()
            )
        )
        db.commit()

    with Session(engine) as db:
        assert saved_session_ids(db, [SID, "s-2", "s-3"]) == {SID}
        assert saved_session_ids(db, []) == set()


def _kept(engine, session_id: str, state: str, answer: str | None, applied: bool = False) -> None:
    with Session(engine) as db:
        if db.get(CodeMinionsSession, session_id) is None:
            phase = "work" if state == "work" else None
            db.add(CodeMinionsSession(id=session_id, user_id="u1", task="t", state=state, phase=phase, size="standard"))
        db.add(
            CodeMinionsPendingAnswer(
                session_id=session_id,
                question_id="q-1",
                question_text="",
                answer=answer,
                applied_at=utcnow() if applied else None,
            )
        )
        db.commit()


def test_stranded_answers_are_the_unapplied_non_null_answers_of_work_sessions_only(engine):
    _kept(engine, "w-1", "work", "a")
    _kept(engine, "w-null", "work", None)
    _kept(engine, "w-done", "work", "a", applied=True)
    _kept(engine, "stopped-1", "stopped", "a")

    with Session(engine) as db:
        assert stranded_answer_session_ids(db, None, 10) == ["w-1"]


def test_stranded_answers_go_by_session_id_after_the_cursor_within_the_limit(engine):
    for name in ("w-1", "w-2", "w-3"):
        _kept(engine, name, "work", "a")

    with Session(engine) as db:
        assert stranded_answer_session_ids(db, None, 2) == ["w-1", "w-2"]
        assert stranded_answer_session_ids(db, "w-2", 2) == ["w-3"]
        assert stranded_answer_session_ids(db, "w-3", 2) == []


def test_the_event_repository_reads_the_saved_answers_in_one_session(engine):
    _event(engine, AGENT_QUESTION, ASK)
    _store(engine)

    assert CodeMinionsEventRepository(engine=engine).saved_answers([SID, "s-9"]) == {SID}


def test_the_kept_answer_stores_the_attachment_names_and_the_replay_writes_them_on_the_user_message(engine, fake_host):  # noqa: F811
    _event(engine, AGENT_QUESTION, ASK)

    assert _store(engine, file_names=["a.txt", "b.pdf"]) is True

    assert _rows(engine)[0].file_names == ["a.txt", "b.pdf"]
    with Session(engine) as db:
        assert pending_answers.apply(db, fake_host, SID) == 1
        db.commit()
    with Session(engine) as db:
        [sent] = db.exec(select(CodeMinionsSessionEvent).where(CodeMinionsSessionEvent.kind == USER_MESSAGE)).all()
    assert sent.payload["file_names"] == ["a.txt", "b.pdf"]


def test_a_repeat_submission_replaces_the_kept_attachment_names_too(engine):
    _event(engine, AGENT_QUESTION, ASK)
    _store(engine, file_names=["a.txt"])

    _store(engine, answer="prod", file_names=["b.pdf"])

    assert _rows(engine)[0].file_names == ["b.pdf"]


class _LimitService:
    """A user-sessions fake for a limit-stopped chat: what it was asked, in order."""

    def __init__(self, refuses: bool, stored: bool = True) -> None:
        self.refuses = refuses
        self.stored = stored
        self.calls: list[tuple] = []

    async def limit_refuses(self, user, session_id):
        return self.refuses

    async def store_pending_answer(self, user, session_id, question_id, answer, file_names=()):
        self.calls.append(("store", question_id, answer, list(file_names)))
        return self.stored

    async def continue_(self, user, session_id, content=None, *, epoch=None, apply_answers=True):
        self.calls.append(("continue", apply_answers))

    async def apply_pending_answers(self, user, session_id):
        self.calls.append(("apply",))

    async def message(self, user, session_id, content, epoch=None):
        self.calls.append(("message", content))


class _Turn:
    def __init__(self) -> None:
        self.notices: list[str] = []

    def add_notices(self, notes):
        self.notices.extend(notes)


async def _limit_chat(monkeypatch, service, *, saved: bool):
    from codemie.service.codeminions_chat import turn_sender as sender_module
    from tests.codemie.service.codeminions_chat import test_turn_sender as t

    async def fake_delivery(user_sessions, user, session_id, conversation_id, text, **_):
        service.calls.append(("deliver", text))
        return MessageContent.of_text(text)

    monkeypatch.setattr(sender_module, "deliver_before_message", fake_delivery)
    session = t._view(
        state="stopped", status="stopped", stop_reason="limit", asleep_question_id="q-1", answer_saved=saved
    )
    turn = _Turn()
    message = t._message("go on", file_names=["a.txt"])
    await sender_module.MinionTurnSender._answer_limit_stopped(
        service, t.USER, session, message, turn, epoch=0, options={}
    )
    return turn


@pytest.mark.asyncio
async def test_a_message_with_files_is_kept_with_their_names_and_the_files_follow_the_continue(monkeypatch):
    service = _LimitService(refuses=False)

    await _limit_chat(monkeypatch, service, saved=False)

    assert [call[0] for call in service.calls] == ["store", "continue", "deliver", "apply"]
    assert service.calls[0] == ("store", "q-1", "go on", ["a.txt"])


@pytest.mark.asyncio
async def test_a_kept_answer_is_not_overwritten_and_the_new_message_goes_as_an_ordinary_turn(monkeypatch):
    service = _LimitService(refuses=False)

    await _limit_chat(monkeypatch, service, saved=True)

    assert [call[0] for call in service.calls] == ["continue", "deliver", "apply", "message"]
    sent = service.calls[3][1]
    assert sent.text == "go on" and sent.extra == {"file_names": ["a.txt"]}


@pytest.mark.asyncio
async def test_a_refused_continue_keeps_the_old_answer_and_says_the_new_message_was_not_kept(monkeypatch):
    service = _LimitService(refuses=True)

    turn = await _limit_chat(monkeypatch, service, saved=True)

    assert service.calls == []
    assert len(turn.notices) == 1 and "not kept" in turn.notices[0]


@pytest.mark.asyncio
async def test_a_refused_continue_keeps_a_first_answer_with_its_file_names(monkeypatch):
    service = _LimitService(refuses=True)

    turn = await _limit_chat(monkeypatch, service, saved=False)

    assert service.calls == [("store", "q-1", "go on", ["a.txt"])]
    assert len(turn.notices) == 1


def test_a_question_from_before_clear_cannot_be_answered(engine):
    _event(engine, AGENT_QUESTION, ASK)
    with Session(engine) as db:
        row = db.get(CodeMinionsSession, SID)
        row.reset_seq = 1
        db.add(row)
        db.commit()
    with pytest.raises(QuestionClosed):
        _store(engine)
    assert not _rows(engine)
