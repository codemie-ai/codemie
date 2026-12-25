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

"""Tests for the process-wide commit hook that wakes local long polls."""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlmodel import Session, SQLModel

from codemie.clients import postgres
from codemie.clients.postgres import transactional_session
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
)
from codemie.service.codeminions_chat import wake
from codemie.service.codeminions.sessions import events as session_events
from codemie.service.live_wake import hub as live_hub
from codemie.service.live_wake.hub import WakeHub
from codemie.service.feed_wake import conversation_key, mark, session_key, take
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.service.codeminions._support.admission import no_admit

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
]
TS = "2026-11-18T00:00:01Z"


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsEventRepository(engine=engine)


@pytest.fixture
def sid(engine):
    session_id = (
        CodeMinionsSessionRepository(engine=engine, admit=no_admit)
        .insert_session(user_id="u1", task="t", configuration={})
        .id
    )
    yield session_id
    with Session(engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == session_id))
        db.commit()


@pytest_asyncio.fixture
async def hub():
    hub = WakeHub()
    live_hub.install(hub, asyncio.get_running_loop())
    yield hub
    live_hub.uninstall()


async def _woken(hub: WakeHub, session_id: str, timeout: float = 1.0) -> bool:
    armed = hub.arm(session_key(session_id))
    return await hub.wait(armed, timeout, asyncio.Event())


def _commit_event(repo, sid):
    with repo.unit_of_work() as db:
        repo.insert_gateway_event_in(db, sid, "user.message", {}, TS)
        db.commit()


async def test_commit_hook_wakes_armed_waiter_on_commit(hub, repo, sid):
    armed = hub.arm(session_key(sid))
    _commit_event(repo, sid)
    assert await hub.wait(armed, 1, asyncio.Event()) is True


async def test_event_insert_wakes_only_its_session_key(hub, repo, sid):
    mine = hub.arm(session_key(sid))
    bare, conversation = hub.arm(sid), hub.arm(conversation_key(sid))
    _commit_event(repo, sid)
    assert await hub.wait(mine, 1, asyncio.Event()) is True
    await asyncio.sleep(0.05)
    assert not bare.event.is_set()
    assert not conversation.event.is_set()
    hub.disarm(bare)
    hub.disarm(conversation)


async def test_a_commit_marking_a_conversation_key_wakes_it_and_schedules_no_pairs(hub, engine):
    calls: list = []
    wake.install_pairs(lambda *args: calls.append(args), asyncio.get_running_loop())
    try:
        armed = hub.arm(conversation_key("c-1"))
        with Session(engine) as db:
            mark(db, conversation_key("c-1"))
            db.commit()
        assert await hub.wait(armed, 1, asyncio.Event()) is True
        await asyncio.sleep(0.05)
        assert calls == []
    finally:
        wake.uninstall_pairs()


async def test_commit_hook_wakes_when_commit_runs_in_a_thread(hub, repo, sid):
    armed = hub.arm(session_key(sid))
    await asyncio.to_thread(_commit_event, repo, sid)
    assert await hub.wait(armed, 1, asyncio.Event()) is True


async def test_commit_hook_wakes_for_store_events(hub, repo, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    armed = hub.arm(session_key(sid))
    await asyncio.to_thread(
        repo.store_events, sid, 1, [{"seq": 1, "time": TS, "kind": "agent.message", "source": "agent", "payload": {}}]
    )
    assert await hub.wait(armed, 1, asyncio.Event()) is True


async def test_commit_hook_wakes_for_append_backend_event(hub, repo, sid, monkeypatch):
    def fake_in(db, session_id, kind, payload, **kwargs):
        return repo.insert_gateway_event_in(db, session_id, kind, dict(payload), TS)

    monkeypatch.setattr(session_events, "append_backend_event_in", fake_in)
    armed = hub.arm(session_key(sid))
    await session_events.append_backend_event(sid, "approval.requested", {"parent_id": None}, events=repo)
    assert await hub.wait(armed, 1, asyncio.Event()) is True


async def test_commit_hook_inside_transactional_session_wakes_only_at_outer_commit(hub, repo, sid, engine, monkeypatch):
    monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(lambda cls: engine))
    repo.open_generation(sid, 0, "st-1", 0)
    armed = hub.arm(session_key(sid))
    with transactional_session():
        repo.store_events(sid, 1, [{"seq": 1, "time": TS, "kind": "agent.message", "source": "agent", "payload": {}}])
        await asyncio.sleep(0.05)
        assert not armed.event.is_set()
    assert await hub.wait(armed, 1, asyncio.Event()) is True


async def test_commit_hook_rollback_wakes_nobody_and_clears_mark(hub, repo, sid):
    armed = hub.arm(session_key(sid))
    with repo.unit_of_work() as db:
        repo.insert_gateway_event_in(db, sid, "user.message", {}, TS)
        db.rollback()
        assert take(db) == set()
        db.commit()
    await asyncio.sleep(0.05)
    assert not armed.event.is_set()
    assert await hub.wait(armed, 0.05, asyncio.Event()) is False


async def test_commit_hook_never_raises_after_uninstall(repo, sid):
    live_hub.install(WakeHub(), asyncio.get_running_loop())
    live_hub.uninstall()
    _commit_event(repo, sid)


async def test_commit_hook_never_raises_when_loop_is_closed(repo, sid):
    loop = asyncio.new_event_loop()
    loop.close()
    live_hub.install(WakeHub(), loop)
    try:
        _commit_event(repo, sid)
    finally:
        live_hub.uninstall()


async def test_commit_hook_listeners_are_registered_once():
    from sqlalchemy import event
    from sqlalchemy.orm import Session as OrmSession

    live_hub._register_listeners()
    live_hub._register_listeners()
    assert event.contains(OrmSession, "after_commit", live_hub._after_commit)
    assert event.contains(OrmSession, "after_rollback", live_hub._after_rollback)


def test_uninstall_of_another_hub_keeps_the_installed_one():
    loop = asyncio.new_event_loop()
    try:
        mine, other = live_hub.WakeHub(), live_hub.WakeHub()
        live_hub.install(mine, loop)
        live_hub.uninstall(other)
        assert live_hub._hub is mine
        live_hub.uninstall(mine)
        assert live_hub._hub is None
    finally:
        live_hub.uninstall()
        loop.close()
