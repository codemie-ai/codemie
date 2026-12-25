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

"""The backend append API (``sessions.events``) against a real (sqlite) database.

The bodies and the ``events``/``sessions``/``sid`` fixtures are reused by ``test_events_append_pg.py``, which supplies
its own ``engine`` fixture.
"""

from __future__ import annotations

import asyncio
import copy
import math
from uuid import uuid4

import pytest
from sqlalchemy import delete, update
from sqlmodel import Session, SQLModel, select

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    EventOrigin,
    SessionState,
)
from codemie.service.codeminions.channel.answers import contract_for
from codemie.service.codeminions.channel.errors import ContractNotServed
from codemie.service.codeminions.sessions.events import (
    BackendEventRefused,
    append_backend_event,
    append_backend_event_in,
)
from codemie.service.codeminions.sessions.messages import EventRow
from codemie.service.codeminions.sessions.service import SessionNotFound
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
]


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def events(engine):
    return CodeMinionsEventRepository(engine=engine)


@pytest.fixture
def sessions(engine):
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def sid(engine, sessions):
    session_id = sessions.insert_session(user_id="u1", task="t", configuration={}).id
    yield session_id
    with Session(engine) as db:  # bindings, events and the counter go with the session (ON DELETE CASCADE)
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == session_id))
        db.commit()


def _rows(engine, sid: str) -> list[CodeMinionsSessionEvent]:
    statement = (
        select(CodeMinionsSessionEvent)
        .where(CodeMinionsSessionEvent.session_id == sid)
        .order_by(CodeMinionsSessionEvent.ordinal)
    )
    with Session(engine) as db:
        return list(db.exec(statement).all())


def _bind(sessions, sid: str, version: int | None) -> None:
    sessions.insert_binding(sid, f"actor-{uuid4().hex[:12]}", contract_version=version)


@pytest.mark.asyncio
async def test_two_appends_store_gateway_seqs_one_and_two(engine, events, sid):
    first = await append_backend_event(sid, "approval.requested", {"parent_id": None, "id": "a1"}, events=events)
    second = await append_backend_event(
        sid, "gateway.decision", {"id": "a1", "parent_id": None}, time="2026-11-19T10:00:00Z", events=events
    )

    assert isinstance(first, EventRow)
    assert (first.generation, first.seq, first.kind, first.source) == (0, 1, "approval.requested", "gateway")
    assert (second.seq, second.time, second.payload) == (2, "2026-11-19T10:00:00Z", {"id": "a1", "parent_id": None})
    rows = _rows(engine, sid)
    assert [(r.origin, r.source, r.generation, r.seq, r.kind) for r in rows] == [
        (EventOrigin.GATEWAY, "gateway", 0, 1, "approval.requested"),
        (EventOrigin.GATEWAY, "gateway", 0, 2, "gateway.decision"),
    ]
    assert rows[0].time.endswith("Z")
    assert rows[0].ordinal < rows[1].ordinal


@pytest.mark.asyncio
async def test_host_and_gateway_events_with_the_same_seq_are_both_stored(engine, events, sid):
    events.open_generation(sid, 0, "st-1", 0)
    host = {"seq": 1, "time": "2026-11-19T10:00:00Z", "kind": "agent.message", "source": "agent", "payload": {}}
    events.store_events(sid, 1, [host])

    await append_backend_event(sid, "approval.requested", {"parent_id": None}, events=events)

    rows = _rows(engine, sid)
    assert [(r.origin, r.seq) for r in rows] == [(EventOrigin.HOST, 1), (EventOrigin.GATEWAY, 1)]
    assert len({r.ordinal for r in rows}) == 2


@pytest.mark.parametrize("kind", ["event.rejected", "agent.message", "no.such.kind"])
def test_non_gateway_kinds_and_event_rejected_are_refused(engine, events, sid, kind):
    with Session(engine) as db, pytest.raises(ValueError, match=kind):
        append_backend_event_in(db, sid, kind, {}, events=events)
    assert _rows(engine, sid) == []


def test_unknown_session_raises_session_not_found(engine, events):
    with Session(engine) as db, pytest.raises(SessionNotFound):
        append_backend_event_in(db, "no-such-session", "approval.requested", {"parent_id": None}, events=events)


@pytest.mark.asyncio
async def test_schema_invalid_envelope_is_refused(engine, events, sid):
    with pytest.raises(ValueError, match="refused"):
        await append_backend_event(sid, "approval.requested", {"parent_id": None}, time=123, events=events)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="refused"):
        await append_backend_event(sid, "approval.requested", {"parent_id": None, "x": math.nan}, events=events)
    assert _rows(engine, sid) == []


@pytest.mark.asyncio
async def test_payload_over_event_max_bytes_is_refused(engine, events, sid):
    limit = contract_module.host()["limits"]["event_max_bytes"]

    with pytest.raises(ValueError, match="event_max_bytes"):
        await append_backend_event(sid, "approval.requested", {"parent_id": None, "text": "x" * limit}, events=events)
    with pytest.raises(ValueError, match="event_max_bytes"):  # measured as UTF-8 bytes, not characters
        await append_backend_event(
            sid, "approval.requested", {"parent_id": None, "text": "é" * (limit // 2)}, events=events
        )
    assert _rows(engine, sid) == []
    stored = await append_backend_event(
        sid, "approval.requested", {"parent_id": None, "text": "x" * (limit - 1024)}, events=events
    )
    assert stored.seq == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("version", "newer"), [(99, True), (0, False)])
async def test_unserved_binding_version_raises_contract_not_served(engine, events, sessions, sid, version, newer):
    _bind(sessions, sid, version)

    with pytest.raises(ContractNotServed) as raised:
        await append_backend_event(sid, "approval.requested", {"parent_id": None}, events=events)
    assert raised.value.newer is newer
    assert not isinstance(raised.value, ValueError)
    assert _rows(engine, sid) == []


def _not_a_gateway_kind_at(version: int, kind: str) -> None:
    """Make ``kind`` an ordinary (host) kind in contract ``version`` only, so versions differ observably.

    Every synthetic version is a copy of v1; this replaces the cached contract's E3 schema with a copy whose ``kind``
    lacks the ``x-writer: gateway`` annotation (``contract_for`` is cleared by the fixture after the test).
    """
    contract = contract_for(version)
    e3 = copy.deepcopy(contract.schemas[contract_module.E3_EVENTS])
    e3["$defs"][kind].pop(contract_module.WRITER)
    contract.schemas = {**contract.schemas, contract_module.E3_EVENTS: e3}
    assert kind not in contract.gateway_kinds


@pytest.mark.asyncio
async def test_served_binding_version_is_the_validating_contract(engine, events, sessions, sid, synthetic_contract):
    _bind(sessions, sid, synthetic_contract + 1)

    # Not a gateway kind at current() only: the binding's N + 1 still allows it.
    _not_a_gateway_kind_at(synthetic_contract, "approval.decided")
    stored = await append_backend_event(sid, "approval.decided", {"parent_id": None}, events=events)
    assert stored.seq == 1

    # Not a gateway kind at the binding's N + 1: refused, whatever current() says.
    contract_for.cache_clear()
    _not_a_gateway_kind_at(synthetic_contract + 1, "approval.decided")
    with pytest.raises(BackendEventRefused, match="approval.decided"):
        await append_backend_event(sid, "approval.decided", {"parent_id": None}, events=events)
    assert len(_rows(engine, sid)) == 1


@pytest.mark.asyncio
async def test_revoked_and_stopped_sessions_still_accept_appends(engine, events, sessions, sid):
    assert sessions.revoke(sid) is True
    await append_backend_event(sid, "approval.requested", {"parent_id": None}, events=events)
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == sid).values(state=SessionState.STOPPED))
        db.commit()

    stored = await append_backend_event(sid, "gateway.decision", {"parent_id": None}, events=events)

    assert stored.seq == 2
    assert len(_rows(engine, sid)) == 2


def test_append_in_rolled_back_with_its_caller_leaves_no_row(engine, events, sid):
    with Session(engine) as db:
        row = append_backend_event_in(db, sid, "approval.requested", {"parent_id": None, "id": "a1"}, events=events)
        assert (row.origin, row.seq, row.generation, row.source) == (EventOrigin.GATEWAY, 1, 0, "gateway")
        db.rollback()

    assert _rows(engine, sid) == []
    with Session(engine) as db:
        assert db.get(CodeMinionsEventCounter, sid) is None


def test_append_in_does_not_commit_and_commits_with_its_caller(engine, events, sid):
    with Session(engine) as db:
        append_backend_event_in(db, sid, "approval.requested", {"parent_id": None}, events=events)
        append_backend_event_in(db, sid, "approval.decided", {"parent_id": None}, events=events)
        db.commit()

    assert [r.seq for r in _rows(engine, sid)] == [1, 2]


@pytest.mark.asyncio
async def test_concurrent_appends_store_consecutive_seqs(engine, events, sid):
    await append_backend_event(sid, "approval.requested", {"parent_id": None}, events=events)

    stored = await asyncio.gather(
        append_backend_event(sid, "approval.decided", {"parent_id": None}, events=events),
        append_backend_event(sid, "gateway.decision", {"parent_id": None}, events=events),
    )

    assert sorted(e.seq for e in stored) == [2, 3]
    rows = _rows(engine, sid)
    assert [r.seq for r in sorted(rows, key=lambda r: r.seq)] == [1, 2, 3]
    assert len({r.ordinal for r in rows}) == 3
