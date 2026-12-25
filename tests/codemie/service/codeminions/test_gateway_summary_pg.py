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

"""``gateway.summary`` written from the gateway's audit rows and the routed host events, on PostgreSQL (the audit read
is a JSONB one); need an isolated PostgreSQL database."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, insert, select, text
from sqlmodel import Session

from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOwnerLease,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
)
from codemie.rest_api.models.integration_gateway_audit import IntegrationGatewayAudit
from codemie.service.codeminions.gateway_summary import GatewaySummaries
from tests.codemie.service.codeminions._support.admission import no_admit

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
]

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
    IntegrationGatewayAudit.__table__,
]
PUBLIC = "https://registry.npmjs.org/x"
API = "https://api.example.com/repos?a=***"


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_gateway_summary_pg'))"))
        for table in TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


class World:
    def __init__(self, engine) -> None:
        self.engine = engine
        self.events = CodeMinionsEventRepository(engine=engine)
        self.sid = (
            CodeMinionsSessionRepository(engine=engine, admit=no_admit)
            .insert_session(user_id="u", task="t", configuration={})
            .id
        )
        self.summaries = GatewaySummaries(self.events, engine=engine)
        self.generation = 1
        self.seq = 0
        assert self.events.open_generation(self.sid, 0, "s1", 0)

    def close(self) -> None:
        with Session(self.engine) as db:
            db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == self.sid))
            db.execute(
                text("DELETE FROM integration_gateway_audit WHERE caller_attributes->>'session' = :s"), {"s": self.sid}
            )
            db.commit()

    def host(self, kind: str, payload: dict) -> CodeMinionsSessionEvent:
        self.seq += 1
        event = {"seq": self.seq, "time": f"2026-12-02T10:00:{self.seq:02d}.000Z", "kind": kind, "source": "agent"}
        self.events.store_events(self.sid, self.generation, [{**event, "payload": payload}])
        [row] = self.events.events_between(self.sid, self.generation, self.seq - 1, self.seq)
        return row

    def new_stream(self) -> None:
        assert self.events.open_generation(self.sid, self.generation, "s2", 0)
        self.generation += 1
        self.seq = 0

    def tool_call(self, call_id: str, raw: dict | None = None) -> CodeMinionsSessionEvent:
        update = {"sessionUpdate": "tool_call", "toolCallId": call_id, "title": "Bash", "rawInput": raw or {}}
        return self.host("agent.update", {"update": update})

    def tool_update(self, call_id: str, status: str, raw: dict | None = None) -> CodeMinionsSessionEvent:
        update = {"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": status}
        if raw is not None:
            update["rawInput"] = raw
        return self.host("agent.update", {"update": update})

    def audit(self, decision: str, url: str, tag: str | None, *, session: str | None = None, lane="fast", **extra):
        row = {
            "id": str(uuid4()),
            "time": datetime.now(UTC),
            "source": "integration-gateway",
            "decision": decision,
            "caller_kind": "sandbox",
            "caller_attributes": {"session": session or self.sid},
            "url": url,
            "tool_call_id": tag,
            "lane": lane,
            **extra,
        }
        with Session(self.engine) as db:
            db.exec(insert(IntegrationGatewayAudit.__table__).values(row))
            db.commit()

    def summaries_written(self) -> list[dict]:
        statement = (
            select(CodeMinionsSessionEvent)
            .where(CodeMinionsSessionEvent.session_id == self.sid, CodeMinionsSessionEvent.kind == "gateway.summary")
            .order_by(CodeMinionsSessionEvent.ordinal)
        )
        with Session(self.engine) as db:
            return [(row.source, row.payload) for row in db.exec(statement).scalars()]


@pytest.fixture
def world(engine):
    world = World(engine)
    yield world
    world.close()


def _summary(parent, host, allowed, denied):
    return (
        "gateway",
        {"parent_id": parent, "host": host, "requests": allowed + denied, "allowed": allowed, "denied": denied},
    )


async def test_a_tool_calls_end_writes_one_summary_per_host_counting_the_fast_lane(world):
    world.tool_call("t1")
    for _ in range(3):
        world.audit("allow", PUBLIC, "t1")  # fast lane: no gateway.decision event, one strict audit row
    world.audit("release", API, "t1", lane="integration", credential_id="set-1")
    world.audit("allow", API, "t1", lane="integration", approval_id="apr-1")  # a gated write: allow then release
    world.audit("release", API, "t1", lane="integration", credential_id="set-1", approval_id="apr-1")
    world.audit("deny", API, "t1", lane="integration")
    world.audit("approval_required", API, "t1", lane="integration", approval_id="apr-2")
    world.audit("allow", PUBLIC, "t2")  # another tool call
    world.audit("allow", PUBLIC, "t1", session="another-session")
    ended = world.tool_update("t1", "completed")

    await world.summaries.on_row(world.sid, ended)
    await world.summaries.on_row(world.sid, ended)  # routed again: nothing more

    assert world.summaries_written() == [
        _summary("t1", "api.example.com", 2, 2),
        _summary("t1", "registry.npmjs.org", 3, 0),
    ]


async def test_a_failed_call_is_summarized_and_one_without_gateway_calls_writes_nothing(world):
    world.tool_call("t1")
    world.audit("deny", API, "t1", lane="integration")
    await world.summaries.on_row(world.sid, world.tool_update("t1", "failed"))
    world.tool_call("t2")
    await world.summaries.on_row(world.sid, world.tool_update("t2", "completed"))

    assert world.summaries_written() == [_summary("t1", "api.example.com", 0, 1)]


async def test_a_background_call_is_summarized_at_its_process_ended_not_at_its_completion(world):
    world.tool_call("bg")  # Claude Code sends the input on an update after an empty tool_call
    world.tool_update("bg", "in_progress", raw={"command": "npm run dev", "run_in_background": True})
    world.audit("allow", PUBLIC, "bg")
    await world.summaries.on_row(world.sid, world.tool_update("bg", "completed"))
    world.host("process.started", {"process_id": "bg", "parent_id": "bg", "command": "npm run dev"})
    turn_end = world.host("agent.turn_end", {"stopReason": "end_turn"})
    await world.summaries.on_row(world.sid, turn_end)
    assert world.summaries_written() == []  # still running past the turn end

    world.audit("allow", PUBLIC, "bg")
    world.audit("deny", API, "bg", lane="integration")
    await world.summaries.on_row(
        world.sid, world.host("process.ended", {"process_id": "bg", "parent_id": "bg", "reason": "exited"})
    )

    assert world.summaries_written() == [
        _summary("bg", "api.example.com", 0, 1),
        _summary("bg", "registry.npmjs.org", 2, 0),
    ]


async def test_the_turn_end_summarizes_open_and_untagged_calls_once(world):
    world.tool_call("done")
    world.audit("allow", PUBLIC, "done")
    await world.summaries.on_row(world.sid, world.tool_update("done", "completed"))
    world.tool_call("open")  # never ended
    world.audit("allow", PUBLIC, "open")
    world.audit("allow", PUBLIC, None)
    world.audit("deny", API, None, lane="integration")
    world.audit("allow", PUBLIC, "forged")  # a tag naming no tool call
    turn_end = world.host("agent.turn_end", {"stopReason": "end_turn"})

    await world.summaries.on_row(world.sid, turn_end)
    await world.summaries.on_row(world.sid, turn_end)  # routed again: nothing more

    assert world.summaries_written() == [
        _summary("done", "registry.npmjs.org", 1, 0),
        _summary(None, "api.example.com", 0, 1),
        _summary(None, "registry.npmjs.org", 1, 0),
        _summary("forged", "registry.npmjs.org", 1, 0),
        _summary("open", "registry.npmjs.org", 1, 0),
    ]


async def test_untagged_calls_count_in_their_own_turn_only(world):
    world.audit("allow", PUBLIC, None)
    await world.summaries.on_row(world.sid, world.host("agent.turn_end", {"stopReason": "end_turn"}))
    world.host("agent.update", {"update": {"sessionUpdate": "agent_message_chunk", "content": {"text": "x"}}})
    world.audit("deny", API, None, lane="integration")
    second = world.host("agent.turn_end", {"stopReason": "end_turn"})
    await world.summaries.on_row(world.sid, second)

    assert world.summaries_written() == [
        _summary(None, "registry.npmjs.org", 1, 0),
        _summary(None, "api.example.com", 0, 1),
    ]


async def test_a_new_stream_closes_the_background_commands_left_open_and_writes_their_summaries(world):
    world.tool_call("bg", raw={"command": "sleep 99", "run_in_background": True})
    world.audit("allow", PUBLIC, "bg")
    await world.summaries.on_row(world.sid, world.tool_update("bg", "completed"))
    world.host("process.started", {"process_id": "bg", "parent_id": "bg", "command": "sleep 99"})
    world.new_stream()  # the host forgot the old generation's open commands: no process.ended will come

    await world.summaries.close_previous(world.sid, world.generation)
    await world.summaries.close_previous(world.sid, world.generation)

    assert world.summaries_written() == [_summary("bg", "registry.npmjs.org", 1, 0)]
