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

"""The post-commit pair writer on a real PostgreSQL: the commit hook, the advisory conversation lock and the
``FOR UPDATE`` re-read of the chat row.

Needs an isolated PostgreSQL database (``HOSTED_TEST_DATABASE_URL``).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, delete, text
from sqlmodel import Session

from codemie.core.constants import ChatRole
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import CodeMinionsSession
from codemie.rest_api.models.conversation import Conversation, GeneratedMessage
from codemie.service.conversation_service import ConversationService
from codemie.service.codeminions_chat import wake
from codemie.service.codeminions_chat.codeminion_turn_materializer import CODEMINION_REF_KIND, input_ref
from codemie.service.codeminions_chat.conversation_lock import ConversationLock
from codemie.service.codeminions_chat.history_pairs import HistoryPairWriter, PairOutcome, PairScheduler
from tests.codemie.repository.test_codeminions_event_scan import TABLES as EVENT_TABLES
from tests.codemie.service.codeminions_chat.store_support import TABLES, json_serializer

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

_USER = "u-1"
_ASSISTANT = "a-1"


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], json_serializer=json_serializer)
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('history_pairs_pg'))"))
        for table in [*TABLES, *EVENT_TABLES]:
            table.create(conn, checkfirst=True)
    with patch("codemie.clients.postgres.PostgresClient.get_engine", return_value=engine):
        yield engine
    engine.dispose()


@pytest.fixture
def minion(engine):
    """A chat and its session with an open channel; rows are removed afterwards."""
    chat = f"c-{uuid.uuid4()}"
    with Session(engine) as db:
        db.add(
            Conversation(
                id=chat, conversation_id=chat, user_id=_USER, initial_assistant_id=_ASSISTANT, conversation_name=""
            )
        )
        db.commit()
    sessions = CodeMinionsSessionRepository(engine=engine)
    session = sessions.insert_session(
        user_id=_USER, task="fix the bug", configuration={}, assistant_id=_ASSISTANT, conversation_id=chat
    )
    events = CodeMinionsEventRepository(engine=engine)
    assert events.open_generation(session.id, 0, "st-1", 0) is True
    yield chat, session.id, events, sessions
    with Session(engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == session.id))
        row = db.get(Conversation, chat)
        if row:
            db.delete(row)
        db.commit()


def _event(seq: int, kind: str, payload: dict | None = None) -> dict:
    return {"seq": seq, "time": f"2026-12-01T00:00:{seq:02d}Z", "kind": kind, "source": "agent", "payload": payload}


def _history(engine, chat: str) -> list[dict[str, Any]]:
    with Session(engine) as db:
        return [m.model_dump_for_storage(mode="json", exclude_none=True) for m in db.get(Conversation, chat).history]


@pytest.mark.asyncio
async def test_an_event_commit_writes_the_turn_pair_after_the_commit(engine, minion):
    chat, session_id, events, sessions = minion
    writer = HistoryPairWriter(events, sessions.get, ConversationLock(engine), engine=engine)
    schedule = PairScheduler(writer, retry_delay=0.01)
    wake.install_pairs(schedule, asyncio.get_running_loop())
    try:
        await asyncio.to_thread(events.store_events, session_id, 1, [_event(1, "user.message", {"text": "hello"})])
        for _ in range(200):
            await asyncio.sleep(0.01)
            await schedule.idle()
            if _history(engine, chat):
                break
        await asyncio.to_thread(events.store_events, session_id, 1, [_event(2, "agent.update", {})])
        await asyncio.sleep(0.05)
        await schedule.idle()
    finally:
        wake.uninstall_pairs(schedule)

    history = _history(engine, chat)
    [ordinal] = writer.present_inputs(session_id)
    ref = {"kind": CODEMINION_REF_KIND, "ref": input_ref(session_id, ordinal)}
    assert [(m["role"], m["history_index"], m["history_ref"]) for m in history] == [
        (ChatRole.USER.value, 0, ref),
        (ChatRole.ASSISTANT.value, 0, ref),
    ]
    assert history[0]["message"] == "hello"
    assert "request_id" not in history[1]
    with Session(engine) as db:
        row = db.get(Conversation, chat)
        assert (row.conversation_name, row.assistant_ids) == ("hello", [_ASSISTANT])


def test_concurrent_writers_add_one_pair(engine, minion):
    chat, session_id, events, sessions = minion
    events.store_events(session_id, 1, [_event(1, "user.message", {"text": "hello"})])
    writers = [HistoryPairWriter(events, sessions.get, ConversationLock(engine), engine=engine) for _ in range(4)]

    async def race() -> list[PairOutcome]:
        return await asyncio.gather(*(asyncio.to_thread(w.write, session_id) for w in writers))

    outcomes = asyncio.run(race())

    assert outcomes.count(PairOutcome.WRITTEN) == 1
    assert set(outcomes) <= {PairOutcome.WRITTEN, PairOutcome.ALREADY_WRITTEN, PairOutcome.HELD_ELSEWHERE}
    assert [m["role"] for m in _history(engine, chat)] == [ChatRole.USER.value, ChatRole.ASSISTANT.value]


def test_a_finished_chat_gets_no_pair(engine, minion):
    chat, session_id, events, sessions = minion
    with Session(engine) as db:
        row = db.get(Conversation, chat)
        row.finished_at = datetime(2026, 12, 1)
        db.add(row)
        db.commit()
    events.store_events(session_id, 1, [_event(1, "user.message", {"text": "hello"})])

    outcome = HistoryPairWriter(events, sessions.get, ConversationLock(engine), engine=engine).write(session_id)

    assert outcome is PairOutcome.FINISHED
    assert _history(engine, chat) == []


def _refs(engine, chat: str) -> list[tuple[int, str]]:
    """``(history_index, ref)`` of each stored entry, one per pair (the User entry); an ordinary entry's ref is ""."""
    return [
        (m["history_index"], (m.get("history_ref") or {}).get("ref", ""))
        for m in _history(engine, chat)
        if m["role"] == ChatRole.USER.value
    ]


def test_a_deleted_minion_exchange_stays_deleted_and_the_next_input_takes_the_next_index(engine, minion):
    chat, session_id, events, sessions = minion
    writer = HistoryPairWriter(events, sessions.get, ConversationLock(engine), engine=engine)
    events.store_events(
        session_id,
        1,
        [
            _event(1, "user.message", {"text": "one"}),
            _event(2, "agent.turn_end"),
            _event(3, "user.message", {"text": "two"}),
        ],
    )
    writer.write(session_id)
    first, second = writer.present_inputs(session_id)
    assert _refs(engine, chat) == [(0, input_ref(session_id, first)), (1, input_ref(session_id, second))]

    with Session(engine) as db:
        conversation = db.get(Conversation, chat)
        db.expunge(conversation)
    with patch.object(Conversation, "update_conversation_assistants"):
        ConversationService.remove_conversation_history_index(conversation, 0)

    with Session(engine) as db:
        tombstones = db.get(Conversation, chat).history_tombstones
    assert {item["ref"] for item in tombstones} == {input_ref(session_id, first)}
    assert _refs(engine, chat) == [(0, input_ref(session_id, second))]
    assert writer.write(session_id, force=True) is PairOutcome.ALREADY_WRITTEN
    assert _refs(engine, chat) == [(0, input_ref(session_id, second))]

    events.store_events(session_id, 1, [_event(4, "agent.turn_end"), _event(5, "user.message", {"text": "three"})])
    assert writer.write(session_id) is PairOutcome.WRITTEN

    third = writer.present_inputs(session_id)[2]
    assert _refs(engine, chat) == [(0, input_ref(session_id, second)), (1, input_ref(session_id, third))]


def test_an_ordinary_entry_between_two_minion_inputs_keeps_its_own_index(engine, minion):
    chat, session_id, events, sessions = minion
    writer = HistoryPairWriter(events, sessions.get, ConversationLock(engine), engine=engine)
    events.store_events(session_id, 1, [_event(1, "user.message", {"text": "one"}), _event(2, "agent.turn_end")])
    writer.write(session_id)
    date = datetime(2026, 12, 1)
    with Session(engine) as db:  # an ordinary exchange saved by another assistant of the chat
        row = db.get(Conversation, chat)
        row.history = [
            *row.history,
            GeneratedMessage(role=ChatRole.USER, message="plain", history_index=1, date=date),
            GeneratedMessage(role=ChatRole.ASSISTANT, message="reply", history_index=1, date=date, assistant_id="b"),
        ]
        db.add(row)
        db.commit()
    events.store_events(session_id, 1, [_event(3, "user.message", {"text": "two"})])

    writer.write(session_id)

    first, second = writer.present_inputs(session_id)
    assert _refs(engine, chat) == [
        (0, input_ref(session_id, first)),
        (1, ""),
        (2, input_ref(session_id, second)),
    ]
    history = _history(engine, chat)
    assert [m.get("message") for m in history if m["history_index"] == 1] == ["plain", "reply"]


def _loaded(engine, chat: str) -> Conversation:
    with Session(engine) as db:
        conversation = db.get(Conversation, chat)
        db.expunge(conversation)
    return conversation


def test_a_save_from_a_read_taken_before_a_delete_keeps_the_tombstone(engine, minion):
    """AR-4: ``update()`` leaves ``history_tombstones`` out, and the delete appends in one UPDATE."""
    chat, session_id, events, sessions = minion
    writer = HistoryPairWriter(events, sessions.get, ConversationLock(engine), engine=engine)
    events.store_events(session_id, 1, [_event(1, "user.message", {"text": "one"})])
    writer.write(session_id)
    [first] = writer.present_inputs(session_id)
    stale = _loaded(engine, chat)  # the assistant writer's read, taken before the delete

    with patch.object(Conversation, "update_conversation_assistants"):
        ConversationService.remove_conversation_history_index(_loaded(engine, chat), 0)
    stale.conversation_name = "renamed from an older read"
    stale.update()

    tombstone = {"kind": CODEMINION_REF_KIND, "ref": input_ref(session_id, first)}
    row = _loaded(engine, chat)
    assert row.history_tombstones == [tombstone]
    assert row.conversation_name == "renamed from an older read"
    assert stale.history_tombstones == [tombstone]  # update() hands back the stored list
    assert writer.write(session_id, force=True) is PairOutcome.ALREADY_WRITTEN


def test_tombstones_append_once_each_and_never_replace(engine, minion):
    chat, *_ = minion
    one, two = {"kind": "codeminion", "ref": "s:1"}, {"kind": "codeminion", "ref": "s:2"}

    assert Conversation.add_history_tombstones(chat, [one, one]) == [one]
    assert Conversation.add_history_tombstones(chat, [two, one]) == [one, two]
    assert Conversation.add_history_tombstones("no-such-chat", [one]) is None
    assert _loaded(engine, chat).history_tombstones == [one, two]


def test_both_history_writers_number_a_new_exchange_by_one_function(engine, minion):
    """AR-4: the CodeMinion pair writer and the assistant chat's save take their position from
    ``Conversation.next_history_index``; changing that one rule moves both."""
    chat, session_id, events, sessions = minion
    writer = HistoryPairWriter(events, sessions.get, ConversationLock(engine), engine=engine)
    events.store_events(session_id, 1, [_event(1, "user.message", {"text": "one"})])
    calls: list[int] = []

    def rule(history: Any) -> int:
        calls.append(len(history or []))
        return 7

    with patch.object(Conversation, "next_history_index", staticmethod(rule)):
        writer.write(session_id)
        request = type("Request", (), {"history_index": None})()
        assistant_position = ConversationService._resolve_history_index(request, _loaded(engine, chat))

    assert [m["history_index"] for m in _history(engine, chat)] == [7, 7]
    assert assistant_position == 7
    assert calls == [0, 2]
