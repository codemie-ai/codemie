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

"""The ``codeminion`` materializer on a real PostgreSQL, reached through ``Conversation.find_by_id``: real events,
approvals and session rows on the application engine (no CodeMinions wiring built). Reading history writes nothing.

Needs an isolated PostgreSQL database (``HOSTED_TEST_DATABASE_URL``).
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, delete, text
from sqlmodel import Session

from codemie.core.constants import ChatRole
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import CodeMinionsBinding, CodeMinionsOutboxMessage, CodeMinionsSession
from codemie.rest_api.models.conversation import Conversation, GeneratedMessage, HistoryRef
from codemie.service.codeminions import wiring as core_wiring
from codemie.repository.codeminions_turn_boundaries import ENTRY_OPENING_KINDS
from codemie.service.codeminions_chat.codeminion_turn_materializer import (
    CODEMINION_REF_KIND,
    entry_keys,
    input_ref,
)
from tests.codemie.codeminions_approval_rows import DECISION_TABLES, approval_row
from tests.codemie.repository.test_codeminions_event_scan import TABLES as EVENT_TABLES
from tests.codemie.service.codeminions_chat.store_support import (
    TABLES,
    add_chat,
    json_serializer,
    real_store,
    stored_history,
)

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
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminion_turn_materializer_pg'))"))
        for table in [
            *TABLES,
            *EVENT_TABLES,
            CodeMinionsBinding.__table__,
            CodeMinionsOutboxMessage.__table__,
            *DECISION_TABLES,
        ]:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


def _event(seq: int, kind: str, payload: dict | None = None, source: str = "agent") -> dict:
    return {"seq": seq, "time": f"2026-12-01T00:00:{seq:02d}Z", "kind": kind, "source": source, "payload": payload}


def _answer(seq: int, text_: str) -> dict:
    update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text_}}
    return _event(seq, "agent.update", {"update": update})


def _pair(session_id: str, ordinal: int, index: int) -> list[GeneratedMessage]:
    """The reference pair of the session's input at ``ordinal``, at ``history_index`` ``index``."""
    ref = HistoryRef(kind=CODEMINION_REF_KIND, ref=input_ref(session_id, ordinal))
    date = datetime(2026, 12, 1, tzinfo=timezone.utc)
    return [
        GeneratedMessage(role=ChatRole.USER, message="stored", history_index=index, date=date, history_ref=ref),
        GeneratedMessage(role=ChatRole.ASSISTANT, history_index=index, date=date, history_ref=ref),
    ]


def entry_keys_of(engine, session_id: str) -> list[int]:
    return entry_keys(CodeMinionsEventRepository(engine=engine).markers([session_id], ENTRY_OPENING_KINDS))


@pytest.fixture
def minion(engine, monkeypatch):
    """A chat whose session answered its first input (an approval allowed and since expired, one still waiting at the
    turn end) and is working on the second; the history holds both reference pairs. Rows are removed afterwards."""
    monkeypatch.setattr(core_wiring, "_current", None)
    chat = f"c-{uuid.uuid4()}"
    session = CodeMinionsSessionRepository(engine=engine).insert_session(
        user_id=_USER, task="fix the bug", configuration={}, assistant_id=_ASSISTANT, conversation_id=chat
    )
    decided_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=2)
    preview = {"method": "POST", "url": "https://example.com/private"}
    with Session(engine) as db:
        for approval_id, state in ((f"apr-a-{chat}", "approved"), (f"apr-p-{chat}", "pending")):
            db.add(
                approval_row(
                    id=approval_id,
                    session_id=session.id,
                    kind="git.push",
                    scope={"ref": "main"},
                    scope_hash=approval_id,
                    state=state,
                    decided_at=decided_at if state == "approved" else None,
                    expires_at=decided_at + timedelta(minutes=5) if state == "approved" else None,
                    request_preview=preview,
                )
            )
        db.commit()
    events = CodeMinionsEventRepository(engine=engine)
    assert events.open_generation(session.id, 0, "st-1", 0) is True
    events.store_events(
        session.id,
        1,
        [
            _event(1, "user.message", {"text": "hello"}, "user"),
            _answer(2, "Hi there"),
            _event(
                3, "approval.requested", {"approval_id": f"apr-a-{chat}", "kind": "git.push", "scope": {}}, "gateway"
            ),
            _event(4, "approval.decided", {"approval_id": f"apr-a-{chat}", "decision": "approved"}, "gateway"),
            _event(
                5, "approval.requested", {"approval_id": f"apr-p-{chat}", "kind": "git.push", "scope": {}}, "gateway"
            ),
            _event(6, "agent.turn_end", {"stopReason": "end_turn"}),
            _event(7, "agent.turn_end", {"stopReason": "end_turn"}),  # the decision note's turn (an old host)
            _event(8, "user.message", {"text": "go on"}, "user"),
            _answer(9, "partial"),
        ],
    )
    first, second = entry_keys_of(engine, session.id)
    with real_store(engine), patch("codemie.service.external_agent.turns.is_replay_v2_enabled", return_value=True):
        add_chat(
            engine, id=chat, conversation_id=chat, history=[*_pair(session.id, first, 0), *_pair(session.id, second, 1)]
        )
        yield chat, session
    with Session(engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == session.id))
        row = db.get(Conversation, chat)
        if row:
            db.delete(row)
        db.commit()


def test_find_by_id_expands_each_input_entry_and_writes_nothing(engine, minion):
    chat, session = minion
    stored_before = stored_history(engine, chat)

    history = Conversation.find_by_id(chat).history

    assert [message.message for message in history] == ["hello", "Hi there", "go on", ""]
    finished, live = history[1], history[3]
    cards = {thought.id: thought for thought in finished.thoughts if thought.id.startswith("apr-")}
    assert cards[f"apr-a-{chat}"].message == "Allowed"  # approved before the boundary, expired since
    assert (
        "state" not in cards[f"apr-p-{chat}"].metadata
    )  # still pending when the entry finished: its card stays waiting
    assert all("request" not in (thought.metadata or {}) for thought in finished.thoughts)
    boundary, note = CodeMinionsEventRepository(engine=engine).finished_turns(session.id)
    assert (finished.request_id, finished.money_spent_pending) == (boundary.turn_id, True)
    assert finished.turn_ids == [boundary.turn_id, note.turn_id]
    assert live.request_id == CodeMinionsSessionRepository(engine=engine).get(session.id).current_turn_id
    assert (finished.in_progress, live.in_progress) == (False, True)
    assert stored_history(engine, chat) == stored_before


def test_an_ordinary_entry_between_minion_entries_keeps_its_index(engine, minion):
    chat, session = minion
    first, second = entry_keys_of(engine, session.id)
    date = datetime(2026, 12, 1, tzinfo=timezone.utc)
    ordinary = [
        GeneratedMessage(role=ChatRole.USER, message="plain", history_index=1, date=date),
        GeneratedMessage(role=ChatRole.ASSISTANT, message="reply", history_index=1, date=date, assistant_id="b"),
    ]
    with Session(engine) as db:
        row = db.get(Conversation, chat)
        row.history = [*_pair(session.id, first, 0), *ordinary, *_pair(session.id, second, 2)]
        db.add(row)
        db.commit()

    history = Conversation.find_by_id(chat).history

    assert [(message.history_index, message.message) for message in history] == [
        (0, "hello"),
        (0, "Hi there"),
        (1, "plain"),
        (1, "reply"),
        (2, "go on"),
        (2, ""),
    ]
    assert history[3].assistant_id == "b"


def test_a_deleted_entry_is_not_read_back(engine, minion):
    chat, session = minion
    from codemie.service.conversation_service import ConversationService  # noqa: PLC0415

    conversation = Conversation.find_by_id(chat)
    with patch.object(Conversation, "update_conversation_assistants"):
        ConversationService.remove_conversation_history_index(conversation, 0)

    history = Conversation.find_by_id(chat).history

    first, second = entry_keys_of(engine, session.id)
    assert [(message.history_index, message.message) for message in history] == [(0, "go on"), (0, "")]
    with Session(engine) as db:
        tombstoned = {item["ref"] for item in db.get(Conversation, chat).history_tombstones}
    assert tombstoned == {input_ref(session.id, first)}
