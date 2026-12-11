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

"""The CodeMinion session's part of the conversation state on a real PostgreSQL (AC31, AC32): a session-row or
pending-approval commit wakes ``session:<id>`` and the next page's state shows it; a non-owner gets no state.

Needs an isolated PostgreSQL database (``HOSTED_TEST_DATABASE_URL``).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, delete, text
from sqlmodel import Session

from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOutboxMessage,
    ApprovalKind,
    ApprovalState,
    CodeMinionsSession,
    SessionState,
)
from codemie.service.codeminions import feature
from codemie.service.codeminions.sessions.user_kinds import status_of
from codemie.service.live_wake import hub as wake
from codemie.service.codeminions_chat.feed_minion_source import MinionFeedDeps, MinionFeedSource
from codemie.service.live_wake.hub import WakeHub
from codemie.service.feed_wake import session_key
from codemie.rest_api.models.conversation import Conversation
from tests.codemie.repository.test_codeminions_event_scan import TABLES as EVENT_TABLES
from tests.codemie.service.codeminions_chat.store_support import json_serializer
from codemie.rest_api.models.conversation_decision import ConversationDecision
from tests.codemie.codeminions_approval_rows import DECISION_TABLES, approval_row

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
    pytest.mark.asyncio,
]

_OWNER = SimpleNamespace(id="u-1")
_VIEWER = SimpleNamespace(id="u-2")


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], json_serializer=json_serializer)
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('feed_session_state_pg'))"))
        # the real conversations table first: a shared database must never keep the decisions' key-only stub
        for table in [Conversation.__table__, *EVENT_TABLES, CodeMinionsOutboxMessage.__table__, *DECISION_TABLES]:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


@pytest.fixture
def minion(engine):
    chat = f"c-{uuid.uuid4()}"
    sessions = CodeMinionsSessionRepository(engine=engine)
    session = sessions.insert_session(
        user_id=_OWNER.id, task="fix the bug", configuration={}, assistant_id="a-1", conversation_id=chat
    )
    approvals = CodeMinionsApprovalRepository(engine=engine)
    deps = MinionFeedDeps(CodeMinionsEventRepository(engine=engine), approvals, sessions, lambda ids: {})
    with patch.object(feature, "codeminions_enabled", return_value=True):
        yield SimpleNamespace(
            conversation=SimpleNamespace(id=chat),
            sid=session.id,
            sessions=sessions,
            approvals=approvals,
            source=MinionFeedSource(lambda: deps),
        )
    with Session(engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == session.id))
        db.commit()


@pytest_asyncio.fixture
async def hub():
    hub = WakeHub()
    wake.install(hub, asyncio.get_running_loop())
    yield hub
    wake.uninstall()


async def _wakes(hub: WakeHub, sid: str, write) -> bool:
    armed = hub.arm(session_key(sid))
    try:
        await asyncio.to_thread(write)
        return await hub.wait(armed, 1, asyncio.Event())
    finally:
        hub.disarm(armed)


def _approval(sid: str, scope_hash: str = "h-1") -> ConversationDecision:
    return approval_row(
        session_id=sid, caller="authz", route="/push", kind=ApprovalKind.GIT_PUSH, scope={"a": 1}, scope_hash=scope_hash
    )


def _version(minion) -> int:
    return minion.sessions.get(minion.sid).version


async def test_a_state_transition_wakes_the_session_key_pg(hub, minion):
    version = _version(minion)

    assert await _wakes(
        hub,
        minion.sid,
        lambda: minion.sessions.transition(
            minion.sid, version, [SessionState.STARTING], SessionState.WORK, phase="work"
        ),
    )


async def test_clearing_continue_until_wakes_the_session_key_pg(hub, minion):
    version = _version(minion)

    assert await _wakes(hub, minion.sid, lambda: minion.sessions.clear_continue_until(minion.sid, version))


async def test_a_revoke_wakes_the_session_key_pg(hub, minion):
    assert await _wakes(hub, minion.sid, lambda: minion.sessions.revoke(minion.sid))


async def test_pending_approval_writes_wake_the_session_key_pg(hub, minion):
    assert await _wakes(hub, minion.sid, lambda: minion.approvals.decisions.request([_approval(minion.sid)])[0])
    approval_id = minion.approvals.list(minion.sid).rows[0].id
    assert await _wakes(
        hub,
        minion.sid,
        lambda: minion.approvals.decisions.decide(
            approval_id, ApprovalState.APPROVED, _OWNER.id, session_id=minion.sid
        ),
    )
    assert minion.approvals.decisions.request([_approval(minion.sid, "h-2")])[0] is not None
    assert await _wakes(hub, minion.sid, lambda: minion.approvals.close_pending(minion.sid, "system"))


def _state(minion, reader=_OWNER):
    return minion.source.page(minion.conversation, reader, None, 100).state


async def test_a_session_row_change_shows_on_the_next_pages_state_pg(minion):
    before = _state(minion)
    assert (before.status, before.can_stop, before.detail["phase"]) == (status_of(SessionState.STARTING), True, "setup")

    minion.sessions.transition(minion.sid, _version(minion), [SessionState.STARTING], SessionState.WORK, phase="work")

    after = _state(minion)
    assert (after.status, after.detail["phase"]) == (status_of(SessionState.WORK), "work")


async def test_a_pending_approval_makes_the_session_wait_pg(minion):
    assert _state(minion).reply == "idle"

    minion.approvals.decisions.request([_approval(minion.sid)])[0]

    assert _state(minion).reply == "waiting"


async def test_a_revoke_closes_the_input_pg(minion):
    minion.sessions.revoke(minion.sid)

    state = _state(minion)
    assert (state.can_stop, state.input, state.detail["stop_reason"]) == (False, "closed", "revoked")


async def test_a_non_owner_reader_gets_no_state_pg(minion):
    page = minion.source.page(minion.conversation, _VIEWER, None, 100)

    assert (page.items, page.state) == ([], None)


def _host_state(seq: int, turn: str = "awaiting_reply", questions: tuple[str, ...] = ("q-1",)) -> dict:
    payload = {"state": "work", "turn": turn, "open_question_ids": list(questions)}
    return {
        "seq": seq,
        "time": f"2026-12-01T00:00:{seq:02d}Z",
        "kind": "agent.state",
        "source": "agent",
        "payload": payload,
    }


async def test_an_agent_state_ingest_wakes_the_session_key_and_shows_in_the_detail_pg(hub, minion, engine):
    events = CodeMinionsEventRepository(engine=engine)
    assert events.open_generation(minion.sid, 0, "st-1", 0) is True
    minion.sessions.transition(minion.sid, _version(minion), [SessionState.STARTING], SessionState.WORK, phase="work")
    assert _state(minion).detail["agent"] is None

    assert await _wakes(hub, minion.sid, lambda: events.store_events(minion.sid, 1, [_host_state(1)]))

    detail = _state(minion).detail
    assert detail["agent"]["turn"] == "awaiting_reply"
    assert detail["agent"]["open_question_ids"] == ["q-1"]
    assert detail["recovery"] is None
