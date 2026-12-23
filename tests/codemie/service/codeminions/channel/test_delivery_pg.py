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

"""AC3 on PostgreSQL. Delivery holds the session lock while reading pending rows. A concurrent step waits for
that transaction and leaves its control row ready for the next delivery pass.
"""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, text
from sqlmodel import Session

from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository, SnapshotStart
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsChannelPosition,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    OutboxState,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
)
from codemie.service.codeminions.channel.outbox import CHECKPOINT_KIND, STOP_KIND, ControlMessage, control_message_id
from tests.codemie.service.codeminions.channel import test_delivery as cases

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
]

kms = cases.kms
router = cases.router


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_delivery_pg'))"))
        for table in cases.TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


@pytest.fixture
def world(engine, router):
    made = cases.World(engine, router)
    yield made
    with Session(engine) as db:
        for model in (
            CodeMinionsOutboxMessage,
            CodeMinionsSessionSnapshot,
            CodeMinionsBinding,
            CodeMinionsChannelPosition,
        ):
            db.exec(delete(model).where(model.session_id == made.sid))
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == made.sid))
        db.commit()


def _version(world) -> int:
    with Session(world.engine) as db:
        return db.get(CodeMinionsSession, world.sid).version


async def _deliver_with_writer(world, monkeypatch, position, begin):
    """Wait for PostgreSQL to confirm the writer is blocked, then let delivery release its lock."""
    writes = []
    with ThreadPoolExecutor(max_workers=1) as pool:

        def start_writer(db):
            writer = pool.submit(begin)
            writes.append(writer)
            deadline = time.monotonic() + 5
            blocked = text(
                "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
            )
            while not db.execute(blocked).scalar_one():
                assert not writer.done(), "Writer finished while delivery held the session lock"
                assert time.monotonic() < deadline, "Writer did not reach the session lock"
                time.sleep(0.01)

        cases._between_reads(monkeypatch, position, start_writer)
        first = await world.channel.deliver(world.uid)
        [write] = writes
        write.result(timeout=5)
        return first


@pytest.mark.parametrize("position", ["before-rows", "after-rows"])
async def test_begin_snapshot_between_the_reads_leaves_its_control_row_held_then_sent(world, monkeypatch, position):
    repo = CodeMinionsSessionRepository(engine=world.engine)
    version = _version(world)
    began: list[str] = []

    def begin():
        began.append(
            repo.begin_snapshot(
                world.sid,
                version,
                SnapshotReason.PHASE_SWITCH,
                f"tag-{uuid4()}",
                message=ControlMessage(CHECKPOINT_KIND, {"reason": SnapshotReason.PHASE_SWITCH.value}),
            )
        )

    first = await _deliver_with_writer(world, monkeypatch, position, begin)

    (snapshot_id,) = began
    message_id = control_message_id(snapshot_id)
    assert first.lost == ()
    assert world.states()[message_id] in (OutboxState.PENDING, OutboxState.ACCEPTED)
    await world.channel.deliver(world.uid)
    assert world.states() == {message_id: OutboxState.ACCEPTED}


@pytest.mark.parametrize("position", ["before-rows", "after-rows"])
async def test_begin_stop_step_between_the_reads_leaves_its_control_row_held_then_sent(world, monkeypatch, position):
    repo = CodeMinionsSessionRepository(engine=world.engine)
    snapshot_id = repo.begin_snapshot(
        world.sid,
        _version(world),
        SnapshotReason.STOP,
        f"tag-{uuid4()}",
        SnapshotStart(to_state=SessionState.STOPPING),
        message=ControlMessage(CHECKPOINT_KIND, {"reason": SnapshotReason.STOP.value}),
    )
    assert (await world.channel.deliver(world.uid)).accepted == (control_message_id(snapshot_id),)
    began: list[str] = []

    def begin():
        began.append(
            repo.begin_stop_step(world.sid, snapshot_id, SnapshotRowState.READY, "uid-s", ControlMessage(STOP_KIND))
        )

    first = await _deliver_with_writer(world, monkeypatch, position, begin)

    stop_id = repo.get(world.sid).step_message_id
    assert began != [None] and first.lost == ()
    assert world.states()[stop_id] == OutboxState.PENDING  # held: the post-resume hello is due
    world.update_binding(hello_due=False)  # the post-resume hello: it lifts the checkpoint fence
    world.host.fenced = False
    await world.channel.deliver(world.uid)
    assert world.states()[stop_id] == OutboxState.ACCEPTED
