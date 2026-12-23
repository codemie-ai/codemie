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

"""The CodeMinion feed source on a real PostgreSQL: stored events of several turns read through the real event,
approval and session repositories (AC11).

Needs an isolated PostgreSQL database (``HOSTED_TEST_DATABASE_URL``).
"""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, delete, text
from sqlmodel import Session

from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import CodeMinionsOutboxMessage, CodeMinionsSession
from codemie.rest_api.models.codeminions_quota import CodeMinionsPendingAnswer
from codemie.service.codeminions import feature
from codemie.service.codeminions_chat.feed_minion_source import MinionFeedDeps, MinionFeedSource
from codemie.service.feed_wake import session_key
from codemie.rest_api.models.conversation import Conversation
from tests.codemie.repository.test_codeminions_event_scan import TABLES as EVENT_TABLES
from tests.codemie.service.codeminions_chat.store_support import json_serializer
from tests.codemie.codeminions_approval_rows import DECISION_TABLES

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

_USER = "u-1"


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], json_serializer=json_serializer)
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('feed_minion_source_pg'))"))
        # the real conversations table first: a shared database must never keep the decisions' key-only stub
        for table in [
            Conversation.__table__,
            *EVENT_TABLES,
            CodeMinionsOutboxMessage.__table__,
            CodeMinionsPendingAnswer.__table__,
            *DECISION_TABLES,
        ]:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


@pytest.fixture
def minion(engine):
    """A session bound to a fresh conversation id with an open channel, and the source over real repositories."""
    chat = f"c-{uuid.uuid4()}"
    sessions = CodeMinionsSessionRepository(engine=engine)
    session = sessions.insert_session(
        user_id=_USER, task="fix the bug", configuration={}, assistant_id="a-1", conversation_id=chat
    )
    events = CodeMinionsEventRepository(engine=engine)
    assert events.open_generation(session.id, 0, "st-1", 0) is True
    deps = MinionFeedDeps(events, CodeMinionsApprovalRepository(engine=engine), sessions, lambda ids: {})
    with patch.object(feature, "codeminions_enabled", return_value=True):
        yield SimpleNamespace(id=chat), session.id, events, MinionFeedSource(lambda: deps)
    with Session(engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == session.id))
        db.commit()


def _event(seq: int, kind: str, payload: dict | None = None, source: str = "agent") -> dict:
    return {"seq": seq, "time": f"2026-12-01T00:00:{seq:02d}Z", "kind": kind, "source": source, "payload": payload}


def _chunk(seq: int, text_: str) -> dict:
    update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text_}}
    return _event(seq, "agent.update", {"update": update})


def _turn(start: int, words: list[str], *, end: bool) -> list[dict]:
    stored = [_event(start, "user.message", {"text": "go"}, "user")]
    stored += [_chunk(start + 1 + i, word) for i, word in enumerate(words)]
    if end:
        stored.append(_event(start + 1 + len(words), "agent.turn_end", {"stopReason": "end_turn"}))
    return stored


def _store(events, session_id: str, stored: list[dict]) -> list[int]:
    events.store_events(session_id, 1, stored)
    return [row.ordinal for row in events.page_after(session_id, 0, 1000)]


def _ref(session_id: str, ordinal: int) -> dict[str, str]:
    return {"kind": "codeminion", "ref": f"{session_id}:{ordinal}"}


def test_frames_after_the_cursor_carry_the_history_ref_of_their_input_across_two_boundaries_pg(minion):
    conversation, session_id, events, source = minion
    ordinals = _store(
        events, session_id, [*_turn(1, ["a"], end=True), *_turn(4, ["b"], end=True), *_turn(7, ["c", "d"], end=False)]
    )
    reader = SimpleNamespace(id=_USER)

    page = source.page(conversation, reader, ordinals[0], 100)
    items, position = page.items, page.position

    seqs = [item.seq for item in items]
    assert seqs == sorted(seqs)
    expected = {ordinals[i]: _ref(session_id, ordinals[0]) for i in (1, 2)}
    expected |= {ordinals[i]: _ref(session_id, ordinals[3]) for i in (4, 5)}
    expected |= {ordinals[i]: _ref(session_id, ordinals[6]) for i in (7, 8)}
    assert {item.seq: item.history_ref for item in items} == expected
    assert [item.seq for item in items if item.kind == "agent.update"] == [ordinals[1], ordinals[4], *ordinals[7:9]]
    assert all(item.origin == "agent" for item in items if item.kind == "agent.update")
    assert position == ordinals[-1]


def test_no_cursor_starts_just_before_the_latest_input_pg(minion):
    conversation, session_id, events, source = minion
    ordinals = _store(events, session_id, [*_turn(1, ["a"], end=True), *_turn(4, ["b", "c"], end=False)])

    page = source.page(conversation, SimpleNamespace(id=_USER), None, 100)

    assert [item.seq for item in page.items] == ordinals[4:]  # the input at ordinals[3] has no frames of its own
    assert {item.history_ref["ref"] for item in page.items} == {f"{session_id}:{ordinals[3]}"}
    assert page.position == ordinals[-1]
    assert (page.state.reply, page.state.can_stop) == ("running", True)  # the latest input has no turn end after it


def test_no_cursor_with_every_turn_finished_still_reads_the_last_entry_pg(minion):
    conversation, session_id, events, source = minion
    ordinals = _store(events, session_id, [*_turn(1, ["a"], end=True), *_turn(4, ["b"], end=True)])

    page = source.page(conversation, SimpleNamespace(id=_USER), None, 100)

    assert [item.seq for item in page.items] == ordinals[4:]
    assert {item.history_ref["ref"] for item in page.items} == {f"{session_id}:{ordinals[3]}"}
    assert page.position == ordinals[-1]
    assert (page.state.reply, page.state.can_stop, page.state.input) == ("idle", True, "message")


def test_wake_keys_name_the_conversations_session_pg(minion):
    conversation, session_id, _, source = minion

    assert source.wake_keys(conversation) == [session_key(session_id)]
    assert source.wake_keys(SimpleNamespace(id=f"c-{uuid.uuid4()}")) == []
