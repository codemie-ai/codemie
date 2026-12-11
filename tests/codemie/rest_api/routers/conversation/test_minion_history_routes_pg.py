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

"""AR-1 through the routes on a real PostgreSQL: CodeMinion history entries take the chat's next position.

- Delete a CodeMinion entry (``DELETE /v1/conversations/{id}/history/{index}``), then send: the deleted exchange
  does not come back and the new input takes the next position.
- An assistant answers in a CodeMinion chat, then the CodeMinion takes a turn: each exchange has its own position.

The send route runs; the CodeMinion delivery is replaced by recording the input event the real delivery records, and
the post-commit pair write is run directly. Needs ``HOSTED_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, text
from sqlmodel import Session

from codemie.core.constants import ChatRole
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.main import app
from codemie.rest_api.models.codeminions import CodeMinionsSession
from codemie.rest_api.models.conversation import Conversation, GeneratedMessage
from codemie.rest_api.routers.conversation import send as send_router
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.codeminions_chat.conversation_lock import ConversationLock
from codemie.service.codeminions_chat.history_pairs import HistoryPairWriter
from codemie.service.conversation import turn_senders
from tests.codemie.repository.test_codeminions_event_scan import TABLES as EVENT_TABLES
from tests.codemie.service.codeminions_chat.store_support import TABLES, json_serializer

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

OWNER = User(id="u-1", username="owner", name="Owner")
MINION = SimpleNamespace(id="a-minion", type="CodeMinion", name="Minion")
CHAT_ASSISTANT = SimpleNamespace(id="a-chat", type="Chat", name="Chat")
ASSISTANTS = {MINION.id: MINION, CHAT_ASSISTANT.id: CHAT_ASSISTANT}
# The real raw-row read: the routers' conftest stubs it out for mocked-engine tests; these run on a real database.
_FIND_OWNER_REF = Conversation.__dict__["find_owner_ref"]


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], json_serializer=json_serializer)
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('minion_history_routes_pg'))"))
        for table in [*TABLES, *EVENT_TABLES]:
            table.create(conn, checkfirst=True)
    with patch("codemie.clients.postgres.PostgresClient.get_engine", return_value=engine):
        yield engine
    engine.dispose()


class _Minion:
    """The CodeMinion sender: records the input as the real delivery does (a ``user.message`` event) and answers
    with an empty stream; the pair writer then runs as the post-commit hook would."""

    def __init__(self, engine, session_id: str) -> None:
        self.events = CodeMinionsEventRepository(engine=engine)
        self.sessions = CodeMinionsSessionRepository(engine=engine)
        self.session_id = session_id
        self.seq = 0
        self.writer = HistoryPairWriter(self.events, self.sessions.get, ConversationLock(engine), engine=engine)

    def agent_turn(self) -> None:
        self._store("agent.update", {"update": {"sessionUpdate": "agent_message_chunk", "content": {"text": "ok"}}})
        self._store("agent.turn_end", {"stopReason": "end_turn"})
        self.writer.write(self.session_id)

    def _store(self, kind: str, payload: dict) -> None:
        self.seq += 1
        event = {"seq": self.seq, "time": "2026-12-02T00:00:00Z", "kind": kind, "source": "agent", "payload": payload}
        self.events.store_events(self.session_id, 1, [event])

    async def send(self, message):
        self._store("user.message", {"text": message.text})
        self.writer.write(self.session_id)

        async def lines():
            yield json.dumps({"last": True}) + "\n"

        return lines()

    async def stop(self, conversation_id, user, request):
        return None


@pytest.fixture
def chat(engine, monkeypatch):
    """A CodeMinion chat with its session and open channel; the minion sender registered; rows removed after."""
    chat_id = f"c-{uuid.uuid4()}"
    with Session(engine) as db:
        db.add(
            Conversation(
                id=chat_id,
                conversation_id=chat_id,
                user_id=OWNER.id,
                initial_assistant_id=MINION.id,
                conversation_name="",
            )
        )
        db.commit()
    session = CodeMinionsSessionRepository(engine=engine).insert_session(
        user_id=OWNER.id, task="fix the bug", configuration={}, assistant_id=MINION.id, conversation_id=chat_id
    )
    minion = _Minion(engine, session.id)
    assert minion.events.open_generation(session.id, 0, "st-1", 0) is True
    monkeypatch.setattr(Conversation, "find_owner_ref", _FIND_OWNER_REF)
    previous = turn_senders._SENDERS.get(MINION.type)
    turn_senders.register(MINION.type, minion)
    app.dependency_overrides[authenticate] = lambda: OWNER
    with (
        patch.object(send_router, "get_assistant_by_id_or_raise", lambda assistant_id: ASSISTANTS[assistant_id]),
        patch("codemie.rest_api.routers.conversation.retrieval.Assistant.get_by_ids", return_value=[]),
        patch.object(Conversation, "update_conversation_assistants"),
    ):
        yield chat_id, minion
    app.dependency_overrides = {}
    if previous is None:
        turn_senders._SENDERS.pop(MINION.type, None)
    else:
        turn_senders.register(MINION.type, previous)
    with Session(engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == session.id))
        row = db.get(Conversation, chat_id)
        if row:
            db.delete(row)
        db.commit()


def _send(client: TestClient, chat_id: str, text_: str, assistant_id: str | None = None) -> None:
    body = {"text": text_} | ({"assistant_id": assistant_id} if assistant_id else {})
    response = client.post(f"/v1/conversations/{chat_id}/messages", json=body)
    assert response.status_code == 200, response.text


def _exchanges(client: TestClient, chat_id: str) -> list[tuple[int, str]]:
    """``(history_index, user text)`` of each exchange the chat route shows."""
    response = client.get(f"/v1/conversations/{chat_id}")
    assert response.status_code == 200, response.text
    history = response.json()["history"]  # the API's camelCase aliases
    return [(m["historyIndex"], m["message"]) for m in history if m["role"] == ChatRole.USER.value]


def test_a_deleted_minion_entry_stays_deleted_and_the_next_send_takes_the_next_position(chat):
    chat_id, minion = chat
    client = TestClient(app)
    _send(client, chat_id, "one")
    minion.agent_turn()
    _send(client, chat_id, "two")
    minion.agent_turn()
    assert _exchanges(client, chat_id) == [(0, "one"), (1, "two")]

    response = client.delete(f"/v1/conversations/{chat_id}/history/0")
    assert response.status_code == 200, response.text
    _send(client, chat_id, "three")
    minion.agent_turn()
    minion.writer.write(minion.session_id, force=True)  # a repair pass puts back nothing deleted

    assert _exchanges(client, chat_id) == [(0, "two"), (1, "three")]


def test_an_assistant_answer_then_a_minion_turn_each_keep_their_own_position(chat, engine):
    chat_id, minion = chat
    client = TestClient(app)
    _send(client, chat_id, "one")
    minion.agent_turn()

    class AssistantChat:
        """The default sender (the assistant chat): saves its exchange at the chat's next position, as its handler
        does."""

        async def send(self, message):
            from codemie.service.conversation_service import ConversationService  # noqa: PLC0415

            with Session(engine) as db:
                row = db.get(Conversation, chat_id)
                index = ConversationService._resolve_history_index(message.chat, row)
                now = datetime.now(UTC)
                row.history = [
                    *row.history,
                    GeneratedMessage(role=ChatRole.USER, message=message.text, history_index=index, date=now),
                    GeneratedMessage(
                        role=ChatRole.ASSISTANT,
                        message="assistant",
                        history_index=index,
                        date=now,
                        assistant_id=message.assistant.id,
                    ),
                ]
                db.add(row)
                db.commit()

            async def lines():
                yield json.dumps({"last": True}) + "\n"

            return lines()

        async def stop(self, conversation_id, user, request):
            return None

    previous = list(turn_senders._DEFAULT)
    turn_senders.set_default(AssistantChat())
    try:
        _send(client, chat_id, "ask the assistant", assistant_id=CHAT_ASSISTANT.id)
    finally:
        turn_senders._DEFAULT[:] = previous
    _send(client, chat_id, "back to the minion")
    minion.agent_turn()

    assert _exchanges(client, chat_id) == [(0, "one"), (1, "ask the assistant"), (2, "back to the minion")]
