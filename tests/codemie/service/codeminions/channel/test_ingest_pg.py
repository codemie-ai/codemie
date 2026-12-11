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

"""AC7 on PostgreSQL: bad seq answers store nothing, hostile events are event.rejected, valid ones as received.

Needs an isolated PostgreSQL database in ``HOSTED_TEST_DATABASE_URL``. The ``engine``, ``repo`` and ``sid`` fixtures
come from the event repository tests.
"""

from __future__ import annotations

import json
import logging
import os
import time

import pytest
from sqlmodel import Session, select

from codemie.repository.codeminions_event_repository import StoreResult
from codemie.rest_api.models.codeminions import CodeMinionsChannelPosition, CodeMinionsSessionEvent
from codemie.service.codeminions.channel.answers import contract_for
from codemie.service.codeminions.channel.errors import ChannelProtocolError
from codemie.service.codeminions.channel.ingest import ingest
from tests.codemie.repository import test_codeminions_event_repository as cases
from tests.codemie.repository import test_codeminions_event_repository_pg as pg_cases
from tests.codemie.service.codeminions.channel.test_ingest import BAD_SEQ_ANSWERS

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

engine = pg_cases.engine
repo = cases.repo
sid = cases.sid

ANSWER_MAX_BYTES = 4 * 1024 * 1024


def _event(sid: str, seq: int, **overrides) -> dict:
    base = {
        "session": sid,
        "seq": seq,
        "time": "2026-11-18T00:00:00Z",
        "kind": "agent.update",
        "source": "agent",
        "payload": {"n": seq},
    }
    base.update(overrides)
    return base


def _hostile(sid: str) -> dict[str, dict]:
    return {
        "wrong_session": {"session": "s-other"},
        "source_not_agent": {"source": "gateway"},
        "gateway_kind": {"kind": "approval.decided"},
        "bad_payload": {"kind": "session.phase", "payload": {}},
        "nul_in_value": {"payload": {"text": "a\x00b"}},
        "nul_in_key": {"payload": {"a\x00": 1}},
        "nan": {"payload": {"x": float("nan")}},
        "1e400": {"payload": {"x": json.loads("1e400")}},
        "lone_surrogate": {"payload": {"x": json.loads('"\\ud800"')}},
    }


def _rows(engine, sid: str) -> dict[int, CodeMinionsSessionEvent]:
    with Session(engine) as db:
        statement = select(CodeMinionsSessionEvent).where(CodeMinionsSessionEvent.session_id == sid)
        return {row.seq: row for row in db.exec(statement).all()}


@pytest.mark.asyncio
async def test_hostile_events_stored_as_rejected(repo, engine, sid):
    hostile = _hostile(sid)
    events = [_event(sid, seq, **overrides) for seq, overrides in enumerate(hostile.values(), start=1)]
    valid = _event(sid, len(events) + 1, kind="session.phase", payload={"phase": "work"})
    events.append(valid)
    assert repo.open_generation(sid, 0, "st-1", 0) is True

    answer = {"events": events, "latest_seq": len(events), "stream": "st-1"}
    assert await ingest(repo, sid, 1, 0, answer, contract_for(1)) == StoreResult.STORED

    rows = _rows(engine, sid)
    assert sorted(rows) == list(range(1, len(events) + 1))
    for seq, case in enumerate(hostile, start=1):
        assert (rows[seq].kind, rows[seq].source, rows[seq].generation) == ("event.rejected", "gateway", 1), case
        assert set(rows[seq].payload) == {"kind", "reason", "parent_id"}, case
    stored = rows[valid["seq"]]
    assert (stored.time, stored.kind, stored.source, stored.payload) == (
        valid["time"],
        valid["kind"],
        valid["source"],
        valid["payload"],
    )
    assert repo.position(sid).stored_seq == len(events)


@pytest.mark.asyncio
async def test_thousand_event_4mib_answer_timing(repo, engine, sid, record_property):
    filler = ANSWER_MAX_BYTES // 1000 - 250  # room for the envelope of each event
    events = [_event(sid, seq, payload={"text": "x" * filler}) for seq in range(1, 1001)]
    size = len(json.dumps({"events": events, "latest_seq": 1000, "stream": "st-1"}).encode())
    assert ANSWER_MAX_BYTES * 0.95 < size <= ANSWER_MAX_BYTES
    assert repo.open_generation(sid, 0, "st-1", 0) is True

    started = time.perf_counter()
    result = await ingest(repo, sid, 1, 0, {"events": events, "latest_seq": 1000, "stream": "st-1"}, contract_for(1))
    elapsed = time.perf_counter() - started

    record_property("ingest_seconds", elapsed)
    logging.getLogger(__name__).warning(f"ingest of 1000 events, {size} bytes: {elapsed:.3f}s")
    assert result == StoreResult.STORED
    assert len(_rows(engine, sid)) == 1000
    with Session(engine) as db:
        assert db.get(CodeMinionsChannelPosition, sid).stored_seq == 1000
    assert elapsed < 30


START_SEQ = 10


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [*BAD_SEQ_ANSWERS.keys(), "beyond_max_events"])
async def test_bad_seq_answer_stores_nothing(repo, engine, sid, case):
    if case == "beyond_max_events":
        after, body, max_events = START_SEQ, {"events": [_event(sid, 11), _event(sid, 12)], "latest_seq": 20}, 1
    else:
        (after, body), max_events = BAD_SEQ_ANSWERS[case], None
    assert repo.open_generation(sid, 0, "st-1", START_SEQ) is True

    with pytest.raises(ChannelProtocolError):
        await ingest(repo, sid, 1, after, {**body, "stream": "st-1"}, contract_for(1), max_events=max_events)

    assert _rows(engine, sid) == {}
    assert repo.position(sid).stored_seq == START_SEQ
