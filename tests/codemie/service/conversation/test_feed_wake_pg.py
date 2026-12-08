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

"""A waiting feed call on one process returns within a second of a commit on another, and only for its conversation.

Needs an isolated PostgreSQL database (``HOSTED_TEST_DATABASE_URL``). Hub A is the process-wide commit hook's hub;
hub B, which the feed call waits on, stands in for another process: only the LISTEN/NOTIFY relay can reach it. An idle
call never re-scans, so only the wake explains a fast return.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from dataclasses import dataclass

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlmodel import Session

from codemie.chains.base import StreamedGenerationResult
from codemie.service.conversation.feed_cursor import FeedCursor
from codemie.service.conversation.feed_service import FeedService
from codemie.service.conversation.feed_sources import SourcePage, TurnFramesItem, merge_state, state_marker
from codemie.service.feed_wake import conversation_key, mark, session_key
from codemie.service.live_wake import hub as live_hub
from codemie.service.live_wake.hub import WakeHub
from codemie.service.live_wake.listener import WakeListener

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
]


@dataclass
class Ref:
    id: str


READER = Ref("u-1")
# A cursor that already saw the idle state: only frames end the wait.
QUIET = FeedCursor(state_marker=state_marker(merge_state({})))


def _dsn() -> str:
    url = make_url(os.environ["HOSTED_TEST_DATABASE_URL"])
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


async def _connect(timeout):
    return await asyncpg.connect(_dsn(), timeout=timeout)


class SessionSource:
    """The conversation's one session: frames appear once ``ready``; its wake key is ``session:<id>``."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.ready = False
        self.scans = 0

    def wake_keys(self, conversation):
        return [session_key(self.session_id)]

    def page(self, conversation, reader, position, limit):
        self.scans += 1
        if not self.ready:
            return SourcePage(position=position)
        item = TurnFramesItem(
            source="codeminion",
            history_ref={"kind": "codeminion", "ref": "s-1:0"},
            seq=1,
            time="2026-12-01T00:00:00Z",
            kind="agent.message",
            origin="agent",
            chat=[StreamedGenerationResult(generated="pg")],
        )
        return SourcePage(items=[item], position=1)


@pytest.fixture
def pg_engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    yield engine
    engine.dispose()


async def _until_sending(hub: WakeHub) -> None:
    async with asyncio.timeout(10):
        while not hub._sending:
            await asyncio.sleep(0.02)


@pytest_asyncio.fixture
async def hub_b():
    hub_a, hub_b = WakeHub(), WakeHub()
    live_hub.install(hub_a, asyncio.get_running_loop())
    listeners = [WakeListener(hub_a, _connect), WakeListener(hub_b, _connect)]
    try:
        for listener in listeners:
            await listener.start()
        await _until_sending(hub_a)
        await _until_sending(hub_b)
        await asyncio.sleep(0.2)  # both LISTENs are in place
        yield hub_b
    finally:
        live_hub.uninstall()
        for listener in listeners:
            await listener.stop()


def _commit_mark(engine, key: str) -> None:
    """Another connection commits a write marking ``key`` (what an event insert or a decision change does)."""
    with Session(engine) as db:
        mark(db, key)
        db.commit()


async def _feed(hub, source, conversation_id: str, wait: float):
    service = FeedService(sources=lambda: {"codeminion": source}, hub=lambda: hub, shutdown=asyncio.Event)
    try:
        return await service.page(Ref(conversation_id), READER, QUIET, limit=100, wait=wait)
    finally:
        service.close()


async def _commit_later(engine, source, key: str) -> None:
    await asyncio.sleep(0.3)
    if source is not None:
        source.ready = True
    await asyncio.to_thread(_commit_mark, engine, key)


async def test_an_event_committed_on_another_process_ends_the_wait_pg(hub_b, pg_engine):
    source = SessionSource(f"s-{uuid.uuid4()}")

    began = time.monotonic()
    page, _ = await asyncio.gather(
        _feed(hub_b, source, f"c-{uuid.uuid4()}", wait=10),
        _commit_later(pg_engine, source, session_key(source.session_id)),
    )

    assert time.monotonic() - began < 1.0
    assert [item.seq for item in page.items] == [1]


async def test_a_conversation_key_committed_on_another_process_ends_the_wait_pg(hub_b, pg_engine):
    conversation_id = f"c-{uuid.uuid4()}"
    source = SessionSource(f"s-{uuid.uuid4()}")

    began = time.monotonic()
    page, _ = await asyncio.gather(
        _feed(hub_b, source, conversation_id, wait=10),
        _commit_later(pg_engine, source, conversation_key(conversation_id)),
    )

    assert time.monotonic() - began < 1.0
    assert len(page.items) == 1


async def test_another_conversations_event_does_not_end_the_wait_pg(hub_b, pg_engine):
    source = SessionSource(f"s-{uuid.uuid4()}")

    began = time.monotonic()
    page, *_ = await asyncio.gather(
        _feed(hub_b, source, f"c-{uuid.uuid4()}", wait=1.5),
        _commit_later(pg_engine, None, session_key(f"s-{uuid.uuid4()}")),
        _commit_later(pg_engine, None, conversation_key(f"c-{uuid.uuid4()}")),
    )

    assert time.monotonic() - began >= 1.4
    assert page.items == []
    assert source.scans == 1  # the first scan only: none woken in between, none at the end of `wait`
