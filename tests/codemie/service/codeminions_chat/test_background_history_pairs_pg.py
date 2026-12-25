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

"""PostgreSQL integration tests for background turn backstop reclamation, foreground exclusion, and Assistant-only
history materialization, repair, and billing.

Needs an isolated PostgreSQL database (``HOSTED_TEST_DATABASE_URL``).
"""

from __future__ import annotations

import os
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, delete, text, update
from sqlmodel import Session

from codemie.configs import config
from codemie.core.constants import ChatRole
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import (
    IDLE_BACKSTOP_FACTOR,
    CodeMinionsSessionRepository,
)
from codemie.repository.codeminions_turn_boundaries import CloseReason, read_pairing
from codemie.rest_api.models.codeminions import (
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    SessionPhase,
    SessionState,
    utcnow,
)
from codemie.rest_api.models.conversation import Conversation
from codemie.service.codeminions.event_kinds import (
    AGENT_TURN_END,
    AGENT_UPDATE,
    BACKGROUND_TASK_ENDED,
    BACKGROUND_TASK_STARTED,
    BACKGROUND_TURN_ENDED,
    BACKGROUND_TURN_STARTED,
    USER_MESSAGE,
)
from codemie.service.codeminions_chat.codeminion_turn_materializer import (
    CodeMinionTurnMaterializer,
    HistorySources,
)
from codemie.service.codeminions_chat.conversation_lock import ConversationLock
from codemie.service.codeminions_chat.history_pairs import HistoryPairWriter, PairOutcome
from codemie.service.codeminions_chat.history_repair import HistoryPairRepair
from codemie.service.codeminions_chat.turn_end import TurnEndOutcome, TurnEndStep
from tests.codemie.codeminions_approval_rows import DECISION_TABLES
from tests.codemie.repository.test_codeminions_event_scan import TABLES as EVENT_TABLES
from tests.codemie.service.codeminions_chat.store_support import TABLES, json_serializer

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

_USER = "u-bg-1"
_ASSISTANT = "a-bg-1"
_TIME = "2026-12-23T12:00:00Z"


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], json_serializer=json_serializer)
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('background_history_pairs_pg'))"))
        for table in [*TABLES, *EVENT_TABLES, CodeMinionsOutboxMessage.__table__, *DECISION_TABLES]:
            table.create(conn, checkfirst=True)
    with patch("codemie.clients.postgres.PostgresClient.get_engine", return_value=engine):
        yield engine
    engine.dispose()


def _bg_deliveries(delivery_id: str, task_id: str = "t-1") -> list[dict]:
    return [{"delivery_id": delivery_id, "task_id": task_id, "task_kind": "command"}]


def test_background_turn_reclaimed_by_backstop_and_excluded_from_foreground_pg(engine):
    sessions = CodeMinionsSessionRepository(engine=engine)
    events = CodeMinionsEventRepository(engine=engine)
    now = utcnow()
    old = now - timedelta(seconds=config.CODEMINIONS_IDLE_S + 120)
    ancient = now - timedelta(seconds=(IDLE_BACKSTOP_FACTOR + 2) * config.CODEMINIONS_IDLE_S)
    quiet_before = now - timedelta(seconds=config.CODEMINIONS_IDLE_S)
    backstop_before = now - timedelta(seconds=IDLE_BACKSTOP_FACTOR * config.CODEMINIONS_IDLE_S)

    session = sessions.insert_session(
        user_id=_USER, task="run bg", configuration={}, assistant_id=_ASSISTANT, conversation_id=None
    )
    sid = session.id
    try:
        with Session(engine) as db:
            db.exec(
                update(CodeMinionsSession)
                .where(CodeMinionsSession.id == sid)
                .values(state=SessionState.WORK, phase=SessionPhase.WORK, state_since=ancient)
            )
            db.commit()
        assert events.open_generation(sid, 0, "st-1", 0) is True
        with Session(engine) as db:
            events.insert_gateway_event_in(db, sid, USER_MESSAGE, {"text": "start", "message_id": "m-1"}, _TIME, "user")
            db.commit()
        events.store_events(
            sid,
            1,
            [
                {
                    "seq": 1,
                    "time": _TIME,
                    "kind": BACKGROUND_TASK_STARTED,
                    "source": "agent",
                    "payload": {"task_id": "t-1", "task_kind": "command"},
                },
                {
                    "seq": 2,
                    "time": _TIME,
                    "kind": AGENT_TURN_END,
                    "source": "agent",
                    "payload": {"input_message_id": "m-1"},
                },
                {
                    "seq": 3,
                    "time": _TIME,
                    "kind": BACKGROUND_TASK_ENDED,
                    "source": "agent",
                    "payload": {"task_id": "t-1", "task_kind": "command"},
                },
                {
                    "seq": 4,
                    "time": _TIME,
                    "kind": BACKGROUND_TURN_STARTED,
                    "source": "agent",
                    "payload": {
                        "delivery_id": "del-1",
                        "task_id": "t-1",
                        "task_kind": "command",
                        "deliveries": _bg_deliveries("del-1"),
                    },
                },
                # A later quiet event leaves background.turn.started unclosed in read_pairing.
                {
                    "seq": 5,
                    "time": _TIME,
                    "kind": BACKGROUND_TASK_ENDED,
                    "source": "agent",
                    "payload": {"task_id": "t-2", "task_kind": "command"},
                },
            ],
        )
        # Clear active background tasks so idle eligibility depends on the open background.turn.started opener.
        from codemie.repository.codeminions_background_ingest import clear_active_background_tasks

        with Session(engine) as db:
            clear_active_background_tasks(db, sid)
            db.exec(
                update(CodeMinionsSessionEvent).where(CodeMinionsSessionEvent.session_id == sid).values(stored_at=old)
            )
            db.commit()

        # Open host_event opener is excluded from has_foreground_turn, and holds idle before 4x backstop.
        assert sessions.has_foreground_turn(sid, now) is False
        assert sid not in sessions.idle_candidate_ids(quiet_before, backstop_before=backstop_before)

        # Past 4x backstop: reclaimed as idle candidate.
        with Session(engine) as db:
            db.exec(
                update(CodeMinionsSessionEvent)
                .where(CodeMinionsSessionEvent.session_id == sid)
                .values(stored_at=ancient)
            )
            db.commit()
        assert sid in sessions.idle_candidate_ids(quiet_before, backstop_before=backstop_before)

        # Generation advance auto-closes the unclosed background.turn.started as LOST.
        assert events.open_generation(sid, 1, "st-2", 0) is True
        events.store_events(
            sid,
            2,
            [
                {
                    "seq": 1,
                    "time": _TIME,
                    "kind": AGENT_UPDATE,
                    "source": "agent",
                    "payload": {"update": {"sessionUpdate": "agent_message_chunk"}},
                }
            ],
        )
        with Session(engine) as db:
            pairing = read_pairing(db, sid)
        assert pairing.open == ()
        assert any(c.opener.kind == BACKGROUND_TURN_STARTED and c.reason == CloseReason.LOST for c in pairing.closed)
    finally:
        with Session(engine) as db:
            db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == sid))
            db.commit()


def test_assistant_only_entry_materializes_repairs_and_bills_pg(engine):
    chat_id = f"c-{uuid.uuid4()}"
    with Session(engine) as db:
        db.add(
            Conversation(
                id=chat_id,
                conversation_id=chat_id,
                user_id=_USER,
                initial_assistant_id=_ASSISTANT,
                conversation_name="bg chat",
            )
        )
        db.commit()
    sessions = CodeMinionsSessionRepository(engine=engine)
    events = CodeMinionsEventRepository(engine=engine)
    session = sessions.insert_session(
        user_id=_USER, task="run bg", configuration={}, assistant_id=_ASSISTANT, conversation_id=chat_id
    )
    sid = session.id
    try:
        assert events.open_generation(sid, 0, "st-1", 0) is True
        with Session(engine) as db:
            events.insert_gateway_event_in(
                db, sid, USER_MESSAGE, {"text": "kick off", "message_id": "m-1"}, _TIME, "user"
            )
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
                        "deliveries": _bg_deliveries("del-1"),
                    },
                },
                {
                    "seq": 3,
                    "time": _TIME,
                    "kind": AGENT_UPDATE,
                    "source": "agent",
                    "payload": {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "Build finished!"},
                        }
                    },
                },
                {
                    "seq": 4,
                    "time": _TIME,
                    "kind": BACKGROUND_TURN_ENDED,
                    "source": "agent",
                    "payload": {
                        "delivery_id": "del-1",
                        "task_id": "t-1",
                        "task_kind": "command",
                        "deliveries": _bg_deliveries("del-1"),
                        "stopReason": "end_turn",
                    },
                },
            ],
        )

        writer = HistoryPairWriter(events, sessions.get, ConversationLock(engine), engine=engine)
        assert writer.write(sid) == PairOutcome.WRITTEN
        # Re-run is ALREADY_WRITTEN (does not write a bogus User entry for the background turn).
        assert writer.write(sid, force=True) == PairOutcome.ALREADY_WRITTEN

        with Session(engine) as db:
            conv = db.get(Conversation, chat_id)
            history = list(conv.history)
        assert [(m.role, m.history_index) for m in history] == [
            (ChatRole.USER, 0),
            (ChatRole.ASSISTANT, 0),
            (ChatRole.ASSISTANT, 1),
        ]

        # Repair sees nothing missing when Assistant-only entry is present.
        repair = HistoryPairRepair(writer, events=events)
        candidates = sessions.sweep_candidates(limit=10)
        cand = [c for c in candidates if c.session_id == sid]
        assert repair.missing(cand) == []

        # Materialize expands the Assistant-only entry with its answer text and turn_id.
        sources = HistorySources(
            events=events,
            approvals=CodeMinionsApprovalRepository(engine=engine),
            sessions_of=lambda cid: sessions.list(conversation_id=cid),
            aliases=lambda ids: {},
        )
        mat = CodeMinionTurnMaterializer(lambda: sources, replay_v2=lambda: True)
        expanded = mat(history, conv)
        bg_entry = expanded[2]
        assert bg_entry.role == ChatRole.ASSISTANT
        assert bg_entry.message == "Build finished!"
        assert bg_entry.request_id is not None

        # TurnEndStep bills the background turn boundary on the Assistant-only entry.
        turns = events.finished_turns(sid)
        bg_boundary = [t for t in turns if t.kind == BACKGROUND_TURN_ENDED][0]
        settled: list[str] = []
        step = TurnEndStep(
            events,
            sessions.get,
            ConversationLock(engine),
            users=lambda uid: SimpleNamespace(user_id=uid),
            assistants=lambda aid: SimpleNamespace(id=aid, llm_model_type="gpt-4o"),
            chats=lambda cid: conv,
            settle=lambda c: settled.append(c.id),
            engine=engine,
        )
        with patch("codemie.service.codeminions_chat.turn_end._send_metrics"):
            assert step.handle(sid, bg_boundary) == TurnEndOutcome.SENT
        assert settled == [chat_id]
        with Session(engine) as db:
            updated = db.get(Conversation, chat_id)
        assert bg_boundary.turn_id in (updated.history[2].turn_ids or [])

        # CR-031: HistoryPairRepair with turn_end detects and restores a missing BACKGROUND_TURN_ENDED turn_id.
        with Session(engine) as db:
            row = db.get(Conversation, chat_id)
            row.history[2].turn_ids = []
            row.history[2].request_id = None
            db.add(row)
            db.commit()
        repair_with_billing = HistoryPairRepair(writer, events=events, turn_end=step)
        assert repair_with_billing.missing(cand) == cand
        with patch("codemie.service.codeminions_chat.turn_end._send_metrics"):
            repair_with_billing.repair_one(cand[0])
        with Session(engine) as db:
            repaired = db.get(Conversation, chat_id)
        assert bg_boundary.turn_id in (repaired.history[2].turn_ids or [])
    finally:
        with Session(engine) as db:
            db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == sid))
            row = db.get(Conversation, chat_id)
            if row:
                db.delete(row)
            db.commit()
