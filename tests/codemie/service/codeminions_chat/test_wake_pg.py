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

"""Cross-process wake on PostgreSQL: a commit on one process ends a long poll on another within a second.

Needs an isolated PostgreSQL database (``HOSTED_TEST_DATABASE_URL``). Hub A is installed as the process-wide commit
hook; hub B is not and stands in for another process: only the LISTEN/NOTIFY relay can reach it.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
import time
from types import SimpleNamespace

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlmodel import Session, delete

from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.rest_api.models.codeminions import CodeMinionsSession
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.service.feed_wake import conversation_key, session_key
from codemie.service.live_wake import hub as wake
from codemie.service.live_wake.hub import WakeHub
from codemie.service.live_wake.listener import CHANNEL, WakeListener
from tests.codemie.repository import test_codeminions_event_repository as cases
from tests.codemie.service.codeminions_chat.test_user_sessions_start import (
    TABLES as START_TABLES,
)
from tests.codemie.service.codeminions_chat.test_user_sessions_start import (
    _row,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
]

TS = "2026-11-23T00:00:01Z"


def _dsn() -> str:
    url = make_url(os.environ["HOSTED_TEST_DATABASE_URL"])
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


async def _connect(timeout):
    return await asyncpg.connect(_dsn(), timeout=timeout)


@pytest.fixture
def pg_engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_wake_pg'))"))
        for table in [*cases.TABLES, *START_TABLES]:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


@pytest.fixture
def session_row(pg_engine):
    row = _row(
        pg_engine, assistant_id="a-1", conversation_id=f"c-{uuid.uuid4()}", project="p-1", state="work", phase="work"
    )
    yield row
    with Session(pg_engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == row.id))
        db.commit()


def _mine(world, sid):
    """The channel is database-wide: a parallel test's notification is not ours, so look only at this session."""
    return [p for p in world.received if sid in p]


async def _until_sending(hub: WakeHub) -> None:
    async with asyncio.timeout(10):
        while not hub._sending:
            await asyncio.sleep(0.02)


@pytest_asyncio.fixture
async def world(pg_engine):
    hub_a, hub_b = WakeHub(), WakeHub()
    wake.install(hub_a, asyncio.get_running_loop())
    listeners = [WakeListener(hub_a, _connect), WakeListener(hub_b, _connect)]
    raw = await asyncpg.connect(_dsn())
    received: list[str] = []
    await raw.add_listener(CHANNEL, lambda _conn, _pid, _channel, payload: received.append(payload))
    try:
        for listener in listeners:
            await listener.start()
        await _until_sending(hub_a)
        await _until_sending(hub_b)
        yield SimpleNamespace(
            hub_b=hub_b,
            repo_a=CodeMinionsEventRepository(engine=pg_engine),
            received=received,
        )
    finally:
        wake.uninstall()
        for listener in listeners:
            await listener.stop()
        await raw.close()


def _commit_event(repo, session_id):
    with repo.unit_of_work() as db:
        repo.insert_gateway_event_in(db, session_id, "agent.update", {"text": "pg"}, TS, source="agent")
        db.commit()


def _rolled_back_event(repo, session_id):
    with repo.unit_of_work() as db:
        repo.insert_gateway_event_in(db, session_id, "agent.update", {"text": "gone"}, TS, source="agent")
        db.rollback()


async def test_cross_process_wake_pg(world, session_row):
    sid = session_row.id

    async def commit_on_a():
        await asyncio.sleep(0.3)
        await asyncio.to_thread(_commit_event, world.repo_a, sid)

    async def wait_on_b() -> bool:
        armed = world.hub_b.arm(session_key(sid))
        try:
            return await world.hub_b.wait(armed, 10, asyncio.Event())
        finally:
            world.hub_b.disarm(armed)

    began = time.monotonic()
    woke, _ = await asyncio.gather(wait_on_b(), commit_on_a())

    assert woke is True
    assert time.monotonic() - began < 1.0
    await asyncio.sleep(0.3)
    assert [json.loads(p) for p in _mine(world, sid)] == [{"key": f"session:{sid}"}]


async def test_notify_only_after_commit_and_nothing_on_rollback_pg(world, session_row):
    sid = session_row.id
    await asyncio.to_thread(_rolled_back_event, world.repo_a, sid)
    await asyncio.sleep(0.5)
    assert _mine(world, sid) == []

    with world.repo_a.unit_of_work() as db:
        world.repo_a.insert_gateway_event_in(db, sid, "agent.update", {}, TS, source="agent")
        await asyncio.sleep(0.3)
        assert _mine(world, sid) == []  # not yet committed
        await asyncio.to_thread(db.commit)
    await asyncio.sleep(0.5)
    assert [json.loads(p) for p in _mine(world, sid)] == [{"key": f"session:{sid}"}]


async def test_session_insert_wakes_the_conversation_key_pg(world, pg_engine):
    """A feed waiting on a conversation with no session yet wakes when a session is inserted for it."""
    cid = f"c-{uuid.uuid4()}"
    repo = CodeMinionsSessionRepository(engine=pg_engine)
    inserted: list[CodeMinionsSession] = []

    async def insert_on_a():
        await asyncio.sleep(0.3)
        inserted.append(
            await asyncio.to_thread(repo.insert_session, user_id="u-1", task="t", configuration={}, conversation_id=cid)
        )

    async def wait_on_b() -> bool:
        armed = world.hub_b.arm(conversation_key(cid))
        try:
            return await world.hub_b.wait(armed, 10, asyncio.Event())
        finally:
            world.hub_b.disarm(armed)

    try:
        woke, _ = await asyncio.gather(wait_on_b(), insert_on_a())
        assert woke is True
    finally:
        with Session(pg_engine) as db:
            db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.conversation_id == cid))
            db.commit()
