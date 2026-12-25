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
"""The CodeMinion participant of the Clear (EPMCDME-19144): in the clear's own transaction it owes the host's reset,
closes the approvals, loses the queued inputs and the reset rows, and wakes the session; it commits nothing."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlmodel import Session, SQLModel, select

from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.repository.conversation_decision_repository import CLOSED_BY_RESET, ConversationDecisionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    EventOrigin,
    OutboxState,
    utcnow,
)
from codemie.rest_api.models.codeminions_quota import CodeMinionsPendingAnswer
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource, DecisionState
from codemie.service.codeminions import feature
from codemie.service.codeminions.channel.outbox import epoch_reset_message_id, interrupt_message_id
from codemie.service.codeminions_chat import registration
from codemie.service.codeminions_chat.clear_participant import CodeMinionClear
from codemie.service.conversation import clear_participants
from codemie.service.feed_wake import session_key, take
from tests.codemie.decision_rows import CONVERSATIONS_STUB
from tests.codemie.sqlite_harness import constrained_sqlite_engine

_CHAT = "c-1"
_TABLES = [
    CONVERSATIONS_STUB,
    CodeMinionsPendingAnswer.__table__,
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsOutboxMessage.__table__,
    ConversationDecision.__table__,
]


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=_TABLES)
    with engine.begin() as connection:
        connection.exec_driver_sql(f"INSERT INTO conversations (id) VALUES ('{_CHAT}')")
    yield engine
    engine.dispose()


@pytest.fixture
def sid(engine):
    with Session(engine) as db:
        row = CodeMinionsSession(user_id="u", task="t", conversation_id=_CHAT, reset_epoch=1)
        row.reset_owed = "start"  # a Clear owes the whole reset again, whatever the older one had reached
        db.add(row)
        db.flush()
        db.add(
            ConversationDecision(
                conversation_id=_CHAT,
                session_id=row.id,
                group_id="g",
                source=DecisionSource.CODEMINION,
                action="write_file",
                subject={"path": "a"},
                subject_key="a",
            )
        )
        for message_id, kind in [("m", "session.message"), ("r", "session.reset"), ("i", "session.interrupt")]:
            outbox_repo.insert_message(db, row.id, message_id, kind, {})
        outbox_repo.insert_message(db, row.id, "stop", "session.stop", {})
        db.commit()
        return row.id


def _states(engine) -> dict[str, str]:
    with Session(engine) as db:
        return {r.message_id: r.state for r in db.exec(select(CodeMinionsOutboxMessage))}


def _clear(engine) -> set[str]:
    with Session(engine) as db:
        CodeMinionClear().clear_in(db, SimpleNamespace(id=_CHAT))
        marked = take(db)
        db.commit()
    return marked


@pytest.mark.parametrize("enabled", [True, False], ids=["flag-on", "flag-off"])
def test_a_clear_owes_the_reset_closes_the_approvals_and_loses_the_rows_the_same_with_the_flag_on_and_off(
    engine, sid, enabled
):
    with patch.object(feature, "codeminions_enabled", return_value=enabled):
        marked = _clear(engine)

    with Session(engine) as db:
        row = db.get(CodeMinionsSession, sid)
        decision = db.exec(select(ConversationDecision)).one()
    assert (row.reset_epoch, row.reset_seq, row.reset_owed) == (2, 0, "reset")
    assert (decision.state, decision.decided_by) == (DecisionState.CANCELLED, CLOSED_BY_RESET)
    assert _states(engine) == {
        "m": OutboxState.LOST,
        "r": OutboxState.LOST,
        "i": OutboxState.LOST,
        "stop": OutboxState.PENDING,
    }
    assert session_key(sid) in marked


def test_a_clear_ends_an_approved_unused_decision_so_it_cannot_be_consumed_after_it_but_keeps_a_used_one(engine, sid):
    with Session(engine) as db:
        pending = db.exec(select(ConversationDecision)).one()
        pending.state = DecisionState.APPROVED
        db.add(pending)
        used = ConversationDecision(
            conversation_id=_CHAT,
            session_id=sid,
            group_id="g2",
            source=DecisionSource.CODEMINION,
            action="write_file",
            subject={"path": "b"},
            subject_key="b",
            state=DecisionState.CONSUMED,
            consumed_by="turn",
        )
        db.add(used)
        db.commit()
        approved_id, used_id = pending.id, used.id

    _clear(engine)

    repo = ConversationDecisionRepository(engine)
    assert repo.consume(approved_id, "turn-2", session_id=sid) is False  # asked again, not reused
    assert (repo.get(approved_id).state, repo.get(approved_id).decided_by) == (DecisionState.CANCELLED, CLOSED_BY_RESET)
    assert repo.get(used_id).state == DecisionState.CONSUMED


def test_a_clear_loses_the_reset_and_interrupt_rows_of_the_older_epoch_pending_or_accepted(engine, sid):
    older = [epoch_reset_message_id(sid, 1, n) for n in range(2)]
    with Session(engine) as db:
        outbox_repo.insert_message(db, sid, older[0], "session.reset", {})
        outbox_repo.insert_message(db, sid, older[1], "session.reset", {})
        outbox_repo.insert_message(
            db, sid, interrupt_message_id(older[1]), "session.interrupt", {"drop_approvals": True}
        )
        db.commit()
        outbox_repo.set_state(
            db,
            db.exec(select(CodeMinionsOutboxMessage).where(CodeMinionsOutboxMessage.message_id == older[1])).one(),
            OutboxState.ACCEPTED,
        )
        db.commit()

    _clear(engine)

    states = _states(engine)
    assert {states[older[0]], states[older[1]], states[interrupt_message_id(older[1])]} == {OutboxState.LOST}


def test_two_clears_in_sequence_succeed_and_each_is_a_new_epoch(engine, sid):
    _clear(engine)
    _clear(engine)

    with Session(engine) as db:
        assert db.get(CodeMinionsSession, sid).reset_epoch == 3


def test_a_chat_with_no_session_is_left_untouched_and_wakes_nothing(engine):
    assert _clear(engine) == set()


def test_the_participant_commits_nothing_so_the_core_decides_the_transaction(engine, sid):
    with Session(engine) as db:
        CodeMinionClear().clear_in(db, SimpleNamespace(id=_CHAT))
        db.rollback()

    with Session(engine) as db:
        assert db.get(CodeMinionsSession, sid).reset_epoch == 1
    assert _states(engine)["m"] == OutboxState.PENDING


def test_registration_adds_the_participant_for_every_chat_and_registering_again_keeps_one(monkeypatch):
    monkeypatch.setattr(clear_participants, "_PARTICIPANTS", {})

    registration.register()
    registration.register()

    assert [type(p) for p in clear_participants.participants_for(SimpleNamespace())] == [CodeMinionClear]


def _host_reports(engine, sid: str, state: str) -> None:
    """The host's own ``agent.state`` report, on a stream the session has a channel position for."""
    with Session(engine) as db:
        db.add(CodeMinionsChannelPosition(session_id=sid, generation=1, stream="s", stored_seq=1, acked_seq=1))
        db.add(
            CodeMinionsSessionEvent(
                session_id=sid,
                origin=EventOrigin.HOST,
                time=utcnow(),
                source="agent",
                kind="agent.state",
                ordinal=1,
                seq=1,
                generation=1,
                payload={"state": state, "turn": "t"},
            )
        )
        db.commit()


def test_a_clear_of_a_host_that_holds_an_agent_inserts_the_first_interrupt_and_reset_rows(engine, sid):
    _host_reports(engine, sid, "work")

    _clear(engine)

    reset_id = epoch_reset_message_id(sid, 2, 0)
    with Session(engine) as db:
        rows = {r.message_id: r for r in db.exec(select(CodeMinionsOutboxMessage))}
    assert rows[reset_id].state == OutboxState.PENDING
    assert rows[reset_id].payload == {"reset_epoch": 2}
    interrupt = rows[interrupt_message_id(reset_id)]
    assert (interrupt.kind, interrupt.state, interrupt.payload) == (
        "session.interrupt",
        OutboxState.PENDING,
        {"drop_approvals": True, "stop_background": True, "stop_reason": "session_stopped"},
    )
    assert interrupt.ordinal < rows[reset_id].ordinal


@pytest.mark.parametrize("state", ["idle", None], ids=["host-not-working", "no-agent-state"])
def test_a_clear_of_a_sleeping_or_woken_host_inserts_no_reset_rows(engine, sid, state):
    if state is not None:
        _host_reports(engine, sid, state)

    _clear(engine)

    with Session(engine) as db:
        kinds = [r.kind for r in db.exec(select(CodeMinionsOutboxMessage)) if r.state == OutboxState.PENDING]
    assert kinds == ["session.stop"]  # no reset, no interrupt


def test_clear_and_first_session_insert_serialize_on_a_conversation_advisory_lock():
    from sqlalchemy.dialects import postgresql  # noqa: PLC0415

    from codemie.repository.codeminions_session_repository import lock_conversation_session_in  # noqa: PLC0415

    executed: list[tuple[str, dict]] = []

    class _FakePgDb:
        def get_bind(self):
            return SimpleNamespace(dialect=postgresql.dialect())

        def exec(self, stmt):
            params = getattr(stmt, "_bindparams", {})
            executed.append((str(stmt), {k: p.value for k, p in params.items()}))
            return SimpleNamespace(first=lambda: None)

    CodeMinionClear().clear_in(_FakePgDb(), SimpleNamespace(id="chat-race"))
    lock_conversation_session_in(_FakePgDb(), "chat-race")

    assert len(executed) == 3  # advisory lock + session lookup + advisory lock
    assert executed[0][0] == "SELECT pg_advisory_xact_lock(:k1, :k2)"
    assert executed[0] == executed[2]  # Clear and first session insert take the exact same key
    assert "FOR UPDATE" in str(executed[1][0]) or "codeminions_sessions" in str(executed[1][0])


def test_clear_removes_answers_saved_during_a_quota_stop(engine, sid):
    with Session(engine) as db:
        db.add(CodeMinionsPendingAnswer(session_id=sid, question_id="q", question_text="Where?", answer="local"))
        db.commit()
    _clear(engine)
    with Session(engine) as db:
        assert db.exec(select(CodeMinionsPendingAnswer)).first() is None
