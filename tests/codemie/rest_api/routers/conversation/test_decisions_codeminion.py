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

"""POST /v1/conversations/{conversation_id}/decisions on a CodeMinion item, through the registered
``MinionTurnSender``: the answer is the ack alone with ``last`` and does not wait for the notice step, which then
writes the decided approval's notice and resumes a suspended session (AC3); a failure of that step, of the wiring
lookup or a missing wiring still answers the ack with ``last`` over a recorded decision (AC5).

The client runs the app on the test's own event loop, so the detached notice step outlives the response and the test
can wait for it."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel, select

from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.main import app
from codemie.rest_api.models.assistant import Assistant, AssistantType
from codemie.rest_api.models.codeminions import (
    ApprovalKind,
    ApprovalState,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsOwnerLease,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
)
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.routers.conversation import decisions as decisions_router
from codemie.rest_api.security.authentication import authenticate
from codemie.service.codeminions import feature
from codemie.service.codeminions.approval_notice import ApprovalNotices
from codemie.service.codeminions.approvals import ApprovalService
from codemie.service.codeminions.channel.outbox import approval_message_id
from codemie.service.codeminions_chat.feed_minion_decisions import MINION_DECISIONS
from codemie.service.codeminions_chat.turn_sender import MinionTurnSender
from codemie.service.conversation import turn_senders
from codemie.service.conversation.decisions import DecideOutcome, DecisionService
from codemie.service.conversation.turns import TurnRow
from tests.codemie.codeminions_approval_rows import DECISION_TABLES
from tests.codemie.rest_api.routers.conversation.test_decisions import CONV_A, OWNER, FakeService, FakeTurns, _item
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

MINION = Assistant(id="asst-1", name="Builder", description="d", system_prompt="p", type=AssistantType.CODEMINION)
TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    *DECISION_TABLES,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
    CodeMinionsOutboxMessage.__table__,
]


@pytest.fixture(autouse=True)
def route(monkeypatch):
    """The stored conversation, its CodeMinion, every ability allowed, no live turn and the owner signed in."""
    conversation = Conversation(id=CONV_A, conversation_id=CONV_A, user_id=OWNER.id)
    monkeypatch.setattr(
        Conversation, "find_owner_ref", classmethod(lambda cls, id_: conversation if id_ == CONV_A else None)
    )
    monkeypatch.setattr(Assistant, "find_by_id", classmethod(lambda cls, id_: MINION if id_ == MINION.id else None))
    monkeypatch.setattr(decisions_router.Ability, "can", lambda self, action, instance: True)
    monkeypatch.setattr(decisions_router, "turns", FakeTurns())
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: True)
    app.dependency_overrides[authenticate] = lambda: OWNER
    yield
    app.dependency_overrides = {}


@pytest.fixture
def sender(monkeypatch) -> MinionTurnSender:
    """The sender the registry holds for a CodeMinion (``register`` ran at import); its turn claim is recorded in
    ``claimed`` instead of written (the route's ``turns`` is a fake here)."""
    found = turn_senders.sender_for(MINION)
    assert isinstance(found, MinionTurnSender)
    claimed: list[str] = []
    monkeypatch.setattr(found, "_claim", claimed.append)
    monkeypatch.setattr(found, "claimed", claimed, raising=False)
    return found


@pytest.fixture
def recorded(monkeypatch) -> FakeService:
    """A decision service whose CodeMinion item ``m-1`` completes its group when decided."""
    service = FakeService({"m-1": (CONV_A, MINION_DECISIONS)})
    service.outcome = DecideOutcome(item=_item("m-1", kind=MINION_DECISIONS), group_complete=True)
    monkeypatch.setattr(decisions_router, "DecisionService", lambda: service)
    return service


class GatedApprovals:
    """``notify_decided`` waits for ``gate``, then records the approval id."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.notified: list[str] = []

    async def notify_decided(self, approval_id: str) -> None:
        await self.gate.wait()
        self.notified.append(approval_id)


async def _post(item_id: str, action: str = "allow") -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await asyncio.wait_for(
            client.post(f"/v1/conversations/{CONV_A}/decisions", json={"item_id": item_id, "action": action}), 10
        )


def _lines(response: httpx.Response) -> list[dict]:
    return [json.loads(line) for line in response.text.splitlines() if line]


async def _settle(sender: MinionTurnSender) -> None:
    await asyncio.gather(*list(sender._tasks), return_exceptions=True)  # noqa: SLF001 - the detached notice steps


async def test_the_answer_is_the_ack_alone_and_does_not_wait_for_the_notice(recorded, sender, monkeypatch):
    approvals = GatedApprovals()
    monkeypatch.setattr(sender, "_approvals", lambda: approvals)

    response = await _post("m-1")

    assert response.status_code == 200
    [ack] = _lines(response)
    assert ack["context"]["decision"]["item_id"] == "m-1" and ack["last"] is True
    assert approvals.notified == []  # answered while the notice step still waits
    approvals.gate.set()
    await _settle(sender)
    assert approvals.notified == ["m-1"]


class FailingApprovals:
    async def notify_decided(self, approval_id: str) -> None:
        raise RuntimeError("notice failed")


def _lookup_raises():
    raise RuntimeError("wiring failed")


@pytest.mark.parametrize(
    "approvals",
    [lambda: FailingApprovals(), _lookup_raises, lambda: None],
    ids=["notify-raises", "lookup-raises", "no-wiring"],
)
async def test_a_failed_notice_step_still_answers_the_ack_over_a_recorded_decision(
    recorded, sender, monkeypatch, approvals
):
    monkeypatch.setattr(sender, "_approvals", approvals)

    response = await _post("m-1")
    await _settle(sender)

    assert response.status_code == 200
    [ack] = _lines(response)
    assert ack["last"] is True and "execution_error" not in ack
    assert recorded.decided == [("m-1", "allow", OWNER.id)]


# --- the real decision and approval services on a real store ------------------------------------------------------


class _Host:
    def __init__(self) -> None:
        self.delivered: list[str] = []

    async def deliver(self, session_id) -> None:
        self.delivered.append(session_id)


@pytest.fixture
def store(monkeypatch, sender):
    """A suspended CodeMinion session with one pending approval in a sqlite store, decided through the real decision
    service and noticed through the real approval service (``ApprovalNotices`` over a fake host and resume)."""
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    with engine.begin() as connection:
        connection.exec_driver_sql(f"INSERT INTO conversations (id) VALUES ('{CONV_A}')")
    sessions = CodeMinionsSessionRepository(engine=engine)
    approvals = CodeMinionsApprovalRepository(engine=engine)
    resumed: list[str] = []

    async def resume(session_id: str) -> None:
        resumed.append(session_id)

    service = ApprovalService(approvals, sessions, ApprovalNotices(sessions, _Host(), resume, engine=engine))
    session = sessions.insert_session(
        user_id=OWNER.id,
        task="t",
        configuration={},
        actor_name="cm-a",
        assistant_id=MINION.id,
        conversation_id=CONV_A,
    )
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session.id)
            .values(state=SessionState.SUSPENDED, phase=SessionPhase.WORK)
        )
        db.commit()
    view = service.request(session.id, "integration-gateway", None, ApprovalKind.GIT_PUSH, {"ref": "main"})
    decisions = DecisionService(
        repository=lambda: approvals.decisions, owner_of=lambda _: OWNER.id, assistant_name=lambda _: MINION.name
    )
    monkeypatch.setattr(decisions_router, "DecisionService", lambda: decisions)
    monkeypatch.setattr(sender, "_approvals", lambda: service)
    yield engine, approvals, view.id, session.id, resumed
    engine.dispose()


async def test_deciding_writes_the_notice_and_resumes_the_suspended_session(store, sender):
    engine, approvals, approval_id, session_id, resumed = store

    response = await _post(approval_id)
    await _settle(sender)

    [ack] = _lines(response)
    assert ack["context"]["decision"]["state"] == "approved" and ack["last"] is True
    assert approvals.get(approval_id).state == ApprovalState.APPROVED
    with Session(engine) as db:
        notices = db.exec(select(CodeMinionsOutboxMessage)).all()
    assert [(row.kind, row.message_id) for row in notices] == [("session.approval", approval_message_id(approval_id))]
    assert resumed == [session_id]


# --- the conversation's one turn (F1): the CodeMinion decides during its own turn, nobody else does -----------------


def _running(monkeypatch, source: str) -> None:
    """A live turn of ``source`` holds the conversation's row."""
    columns = FakeTurns()
    columns.rows[CONV_A] = TurnRow(CONV_A, "turn-1", source, None, False)
    monkeypatch.setattr(decisions_router, "turns", columns)


async def test_a_minion_decision_during_the_minions_own_turn_is_taken_and_claims_its_turn(
    recorded, sender, monkeypatch
):
    _running(monkeypatch, MINION_DECISIONS)
    monkeypatch.setattr(sender, "_approvals", lambda: None)

    response = await _post("m-1")
    await _settle(sender)

    assert response.status_code == 200
    assert recorded.decided == [("m-1", "allow", OWNER.id)]
    assert sender.claimed == [CONV_A]


async def test_an_assistant_decision_while_the_minions_turn_runs_is_409(monkeypatch):
    service = FakeService({"x-1": (CONV_A, "assistant")})
    monkeypatch.setattr(decisions_router, "DecisionService", lambda: service)
    _running(monkeypatch, MINION_DECISIONS)

    response = await _post("x-1")

    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"reason": "turn_running"}
    assert service.decided == []


async def test_a_minion_decision_while_an_assistant_turn_runs_is_409(recorded, monkeypatch):
    _running(monkeypatch, "assistant")

    response = await _post("m-1")

    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"reason": "turn_running"}
    assert recorded.decided == []
