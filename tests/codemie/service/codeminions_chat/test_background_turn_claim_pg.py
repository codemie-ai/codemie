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

"""Background turn claiming: best-effort claim on idle chat, warning without raising on busy chat, EventRouter hook,
and bridge registration wiring."""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, delete, text, update
from sqlmodel import Session

from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    SessionPhase,
    SessionState,
)
from codemie.rest_api.models.conversation import Conversation
from codemie.service.codeminions.channel import routing
from codemie.service.codeminions.event_kinds import (
    AGENT_TURN_END,
    BACKGROUND_TURN_ENDED,
    BACKGROUND_TURN_STARTED,
    USER_MESSAGE,
)
from codemie.service.codeminions_chat import registration, turn_claim
from codemie.service.codeminions_chat.feed_minion_source import MINION_SOURCE
from codemie.service.conversation import turns
from codemie.service.conversation.turns import TurnRunning
from tests.codemie.codeminions_approval_rows import DECISION_TABLES
from tests.codemie.repository.test_codeminions_event_scan import TABLES as EVENT_TABLES
from tests.codemie.service.codeminions_chat.store_support import TABLES, json_serializer

_requires_pg = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

_USER = "u-claim-1"
_ASSISTANT = "a-claim-1"
_TIME = "2026-12-23T12:00:00Z"


def test_claim_for_background_warns_on_turn_running_without_raising():
    with (
        patch.object(turn_claim, "claim", side_effect=TurnRunning("busy")),
        patch.object(turns, "read", return_value=SimpleNamespace(source="assistant")),
        patch.object(turn_claim.logger, "warning") as warn,
    ):
        turn_claim.claim_for_background("c-1", "s-1")

    warn.assert_called_once()
    msg = warn.call_args[0][0]
    assert "background turn" in msg and "assistant" in msg


@pytest.mark.asyncio
async def test_event_router_invokes_background_turn_claimer_and_registration_wires_it():
    captured: list[tuple[str, str]] = []
    prev = getattr(routing, "_background_turn_claimer", None)
    try:
        routing.set_background_turn_claimer(lambda cid, sid: captured.append((cid, sid)))
        sessions = MagicMock()
        sessions.get.return_value = SimpleNamespace(id="s-1", conversation_id="c-1")
        router = routing.EventRouter(hooks=MagicMock(), events=MagicMock(), sessions=sessions)
        row = SimpleNamespace(
            kind=BACKGROUND_TURN_STARTED,
            generation=1,
            seq=2,
            payload={"delivery_id": "del-1"},
        )
        ok = await router._route_row("s-1", row)
        assert ok is True
        assert captured == [("c-1", "s-1")]

        # Registration wires turn_claim.claim_for_background into routing.
        registration.register()
        assert routing._background_turn_claimer is turn_claim.claim_for_background
    finally:
        routing.set_background_turn_claimer(prev)


@_requires_pg
def test_background_turn_claims_idle_chat_and_warns_if_busy_pg(monkeypatch, caplog):
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], json_serializer=json_serializer)
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('background_turn_claim_pg'))"))
        for table in [*TABLES, *EVENT_TABLES, CodeMinionsOutboxMessage.__table__, *DECISION_TABLES]:
            table.create(conn, checkfirst=True)
    monkeypatch.setattr("codemie.clients.postgres.PostgresClient.get_engine", lambda: engine)
    monkeypatch.setattr(turns, "_TURNS", {})
    turn_claim.register()

    chat_id = f"c-{uuid.uuid4()}"
    with Session(engine) as db:
        db.add(
            Conversation(
                id=chat_id,
                conversation_id=chat_id,
                user_id=_USER,
                initial_assistant_id=_ASSISTANT,
                conversation_name="",
            )
        )
        db.commit()
    sessions = CodeMinionsSessionRepository(engine=engine)
    events = CodeMinionsEventRepository(engine=engine)
    session = sessions.insert_session(
        user_id=_USER, task="bg", configuration={}, assistant_id=_ASSISTANT, conversation_id=chat_id
    )
    sid = session.id
    try:
        with Session(engine) as db:
            db.exec(
                update(CodeMinionsSession)
                .where(CodeMinionsSession.id == sid)
                .values(state=SessionState.WORK, phase=SessionPhase.WORK)
            )
            db.commit()
        assert events.open_generation(sid, 0, "st-1", 0) is True
        with Session(engine) as db:
            events.insert_gateway_event_in(db, sid, USER_MESSAGE, {"text": "hi", "message_id": "m-1"}, _TIME, "user")
            db.commit()
        events.store_events(
            sid,
            1,
            [
                {
                    "seq": 1,
                    "time": _TIME,
                    "kind": AGENT_TURN_END,
                    "source": "agent",
                    "payload": {"input_message_id": "m-1"},
                },
                {
                    "seq": 2,
                    "time": _TIME,
                    "kind": BACKGROUND_TURN_STARTED,
                    "source": "agent",
                    "payload": {
                        "delivery_id": "del-1",
                        "task_id": "t-1",
                        "task_kind": "command",
                        "deliveries": [{"delivery_id": "del-1", "task_id": "t-1", "task_kind": "command"}],
                    },
                },
            ],
        )

        # 1. Idle chat: claim_for_background claims the row for MINION_SOURCE; another source is then blocked.
        turn_claim.claim_for_background(chat_id, sid)
        assert turns.read(chat_id).source == MINION_SOURCE
        with pytest.raises(TurnRunning):
            turns.claim_row_only(chat_id, "other-turn", "assistant")

        # 2. Once background.turn.ended closes the opener, another source can take over.
        events.store_events(
            sid,
            1,
            [
                {
                    "seq": 3,
                    "time": _TIME,
                    "kind": BACKGROUND_TURN_ENDED,
                    "source": "agent",
                    "payload": {
                        "delivery_id": "del-1",
                        "task_id": "t-1",
                        "task_kind": "command",
                        "deliveries": [{"delivery_id": "del-1", "task_id": "t-1", "task_kind": "command"}],
                        "stopReason": "end_turn",
                    },
                }
            ],
        )
        turns.claim_row_only(chat_id, "other-turn", "assistant")

        # 3. Busy chat (held by another source): claim_for_background logs a warning and does not raise.
        with patch.object(turn_claim.logger, "warning") as warn:
            turn_claim.claim_for_background(chat_id, sid)
        warn.assert_called_once()
        msg = warn.call_args[0][0]
        assert "background turn" in msg and "assistant" in msg
        assert turns.read(chat_id).source == "assistant"
    finally:
        with Session(engine) as db:
            db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == sid))
            row = db.get(Conversation, chat_id)
            if row:
                db.delete(row)
            db.commit()
        engine.dispose()
