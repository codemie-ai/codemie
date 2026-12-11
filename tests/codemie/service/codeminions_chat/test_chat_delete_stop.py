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

"""Deleting a chat stops its CodeMinions session (plan s1-3 task 11): the conversation delete hook tries the stop
once; a session busy at that moment is stopped by a later reconcile pass (``deleted_chats`` step)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, select

from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_session_repository import CONVERSATIONS_TABLE, CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    ApprovalKind,
    ApprovalState,
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionState,
)
from codemie.rest_api.models.conversation import Conversation, ConversationMetrics
from codemie.rest_api.models.share.shared_conversation import SharedConversation
from codemie.rest_api.routers.conversation import deletion
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service import conversation_hooks
from codemie.service.codeminions import wiring
from codemie.service.codeminions.approvals import ApprovalService
from codemie.service.codeminions.channel.client import ChannelClient, UnavailableTransport
from codemie.service.codeminions.sessions.reconcile import Reconciler
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from codemie.service.codeminions.wiring import CodeMinionsWiring
from codemie.service.codeminions_chat import wiring as chat_wiring
from codemie.service.codeminions_chat.wiring import DeletedChatStops
from tests.codemie.service.codeminions.sessions.conftest import (
    DrainingSnapshotEngine,
    FakeHostChannel,
    FakePort,
    FakeRuntime,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from codemie.rest_api.models.conversation_decision import ConversationDecision
from tests.codemie.codeminions_approval_rows import approval_row

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    Conversation.__table__,
    ConversationDecision.__table__,
    SharedConversation.__table__,
    ConversationMetrics.__table__,
]
USER = User(id="user-1", username="user")
FLAG = "codemie.configs.customer_config.CustomerConfig.is_feature_enabled"


@pytest.fixture(autouse=True)
def flag_on():
    with patch(FLAG, return_value=True) as flag:
        yield flag


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def world(engine, monkeypatch):
    """The S0 service with the approvals close hook, a draining snapshot engine, the deleted-chat stops and a
    reconciler that runs them; the process wiring points at it so the registered delete hook acts on this world."""
    port = FakePort()
    runtime = FakeRuntime(port)
    host = FakeHostChannel()
    repo = CodeMinionsSessionRepository(engine=engine)
    closer = ApprovalService(CodeMinionsApprovalRepository(engine=engine), repo)
    service = CodeMinionsSessionService(repo, runtime, host, close_pending=closer.close_pending)
    snapshots = DrainingSnapshotEngine(repo, runtime, host)
    stops = DeletedChatStops(repo, service.stop)
    reconciler = Reconciler(repo, runtime, snapshots, chat_stops=stops)
    monkeypatch.setattr(wiring, "_current", SimpleNamespace(chat_stops=lambda: stops))
    return SimpleNamespace(repo=repo, service=service, snapshots=snapshots, reconciler=reconciler, port=port)


@pytest.fixture
def chat_store(engine):
    """The conversation routes read and delete chats on the test engine; the workflow cascade is not under test."""
    with (
        patch("codemie.clients.postgres.PostgresClient.get_engine", return_value=engine),
        patch("codemie.core.workflow_models.workflow_execution.WorkflowExecution.delete_by_conversation_ids"),
    ):
        yield


def _chat(engine, conversation_id: str) -> None:
    with Session(engine) as db:
        db.add(Conversation(id=conversation_id, conversation_id=conversation_id, user_id=USER.id))
        db.commit()


def _folder_chat(engine, row_id: str, business_id: str, assistant_id: str) -> None:
    with Session(engine) as db:
        db.add(Conversation(id=row_id, conversation_id=business_id, user_id=USER.id, initial_assistant_id=assistant_id))
        db.commit()


def _drop_chat(engine, conversation_id: str) -> None:
    with Session(engine) as db:
        db.delete(db.get(Conversation, conversation_id))
        db.commit()


def _pending(engine, session_id: str) -> str:
    row = approval_row(
        session_id=session_id, caller="gw", route=None, kind=ApprovalKind.GIT_PUSH, scope={"d": "h"}, scope_hash="h"
    )
    return CodeMinionsApprovalRepository(engine=engine).decisions.request([row])[0].id


def _approval_state(engine, approval_id: str) -> str:
    with Session(engine) as db:
        return db.exec(select(ConversationDecision).where(ConversationDecision.id == approval_id)).one().state


async def _started(world, conversation_id: str | None) -> tuple[str, str]:
    """A session past setup whose startup checkpoint is still live (busy). Returns (id, actor)."""
    view = await world.service.start(
        USER, StartRequest("task", {"k": "v"}, template="tpl-a", conversation_id=conversation_id)
    )
    await world.snapshots.setup_done(view.actor_name)
    return view.id, view.actor_name


async def _working(world, conversation_id: str | None) -> str:
    session_id, actor = await _started(world, conversation_id)
    await world.snapshots.checkpoint_done(actor)
    session = world.repo.get(session_id)
    assert (session.state, session.step_kind) == (SessionState.WORK, None)
    return session_id


def _stopped_by_user(session: CodeMinionsSession) -> bool:
    return session.stop_reason == "user" and session.state in (SessionState.STOPPING, SessionState.STOPPED)


def _client(user: User = USER) -> TestClient:
    app = FastAPI()
    app.include_router(deletion.router)
    app.dependency_overrides[authenticate] = lambda: user
    return TestClient(app)


async def _delete(path: str) -> None:
    """Call the delete route off the loop (TestClient runs its own), background tasks included."""
    response = await asyncio.to_thread(_client().delete, path)
    assert response.status_code == 200


async def test_delete_chat_stops_working_session(world, engine, chat_store):
    _chat(engine, "chat-1")
    session_id = await _working(world, "chat-1")
    approval_id = _pending(engine, session_id)

    with patch.object(deletion.SharedConversation, "delete_by_conversation"):
        await _delete("/conversations/chat-1")

    assert world.repo.get(session_id).conversation_id == "chat-1"
    assert _stopped_by_user(world.repo.get(session_id))
    assert _approval_state(engine, approval_id) == ApprovalState.CANCELLED


async def test_busy_at_delete_stopped_by_next_pass(world, engine):
    _chat(engine, "chat-1")
    session_id, actor = await _started(world, "chat-1")
    assert world.repo.get(session_id).step_kind is not None

    _drop_chat(engine, "chat-1")
    await conversation_hooks.notify_deleted(["chat-1"])

    session = world.repo.get(session_id)
    assert session.stop_reason is None
    assert session.state not in (SessionState.STOPPING, SessionState.STOPPED, SessionState.FAILED)

    await world.snapshots.checkpoint_done(actor)
    await world.reconciler.run_pass()

    assert _stopped_by_user(world.repo.get(session_id))


async def test_session_without_conversation_survives_pass(world, engine):
    session_id = await _working(world, None)

    await world.reconciler.run_pass()

    session = world.repo.get(session_id)
    assert (session.state, session.stop_reason) == (SessionState.WORK, None)


async def test_bulk_delete_stops_every_chat(world, engine, chat_store):
    _chat(engine, "chat-1")
    _chat(engine, "chat-2")
    first = await _working(world, "chat-1")
    second = await _working(world, "chat-2")

    with (
        patch.object(deletion.ConversationFolder, "delete_by_user"),
        patch.object(deletion.SharedConversation, "delete_by_user_who_shared"),
    ):
        await _delete("/conversations")

    assert _stopped_by_user(world.repo.get(first))
    assert _stopped_by_user(world.repo.get(second))


async def test_assistant_folder_delete_stops_session_by_row_id(world, engine, chat_store):
    _folder_chat(engine, "row-1", "biz-1", "a-1")
    session_id = await _working(world, "row-1")

    await _delete("/assistant-folders/a-1?remove_conversations=true")

    with Session(engine) as db:
        assert db.get(Conversation, "row-1") is None
    assert _stopped_by_user(world.repo.get(session_id))


async def test_production_reconciler_runs_deleted_chats_step(engine):
    wired = CodeMinionsWiring(None, ChannelClient(UnavailableTransport()), wiring._no_address, engine=engine)

    assert isinstance(wired.reconciler()._chat_stops, DeletedChatStops)


async def test_hook_does_nothing_when_feature_off(world, engine, flag_on):
    _chat(engine, "chat-1")
    session_id = await _working(world, "chat-1")
    _drop_chat(engine, "chat-1")
    flag_on.return_value = False

    await conversation_hooks.notify_deleted(["chat-1"])

    assert world.repo.get(session_id).stop_reason is None


async def test_failing_handler_never_breaks_notify(monkeypatch):
    calls: list[list[str]] = []

    async def boom(_ids):
        raise RuntimeError("x")

    async def record(ids):
        calls.append(list(ids))

    monkeypatch.setattr(conversation_hooks, "_handlers", [boom, record])

    await conversation_hooks.notify_deleted(["c-1"])

    assert calls == [["c-1"]]


async def test_conversations_table_matches_the_chat_model():
    assert CONVERSATIONS_TABLE.name == Conversation.__tablename__
    assert "id" in Conversation.__table__.c


async def test_wiring_registers_the_delete_hook():
    assert chat_wiring.stop_sessions_of_deleted_chats in conversation_hooks._handlers
