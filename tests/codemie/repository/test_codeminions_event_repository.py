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

"""The CodeMinions event repository against a real (sqlite) database.

The test bodies and the ``repo``/``sid`` fixtures are reused by ``test_codeminions_event_repository_pg.py``, which
supplies its own ``engine`` fixture.
"""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import delete, event, update
from sqlmodel import Session, SQLModel, select

from codemie.clients import postgres
from codemie.clients.postgres import transactional_session
from codemie.repository.codeminions_event_repository import (
    CodeMinionsEventRepository,
    StoreResult,
    utcnow,
)
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.service.codeminions.sessions.events import append_user_event_in
from codemie.service.codeminions.sessions.user_kinds import AgentContext
from codemie.service.feed_wake import session_key, take
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsOwnerLease,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
]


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
    session_id = CodeMinionsSessionRepository(engine=engine).insert_session(user_id="u1", task="t", configuration={}).id
    yield session_id
    with Session(engine) as db:  # events and the position go with the session (ON DELETE CASCADE)
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == session_id))
        db.commit()


def _events(first: int, last: int, kind: str = "agent.message") -> list[dict]:
    return [
        {"seq": s, "time": f"2026-11-18T00:00:{s:02d}Z", "kind": kind, "source": "agent", "payload": {"n": s}}
        for s in range(first, last + 1)
    ]


def _rows(engine, sid: str) -> list[tuple[int, int, str]]:
    statement = (
        select(CodeMinionsSessionEvent)
        .where(CodeMinionsSessionEvent.session_id == sid)
        .order_by(CodeMinionsSessionEvent.generation, CodeMinionsSessionEvent.seq)
    )
    with Session(engine) as db:
        return [(r.generation, r.seq, r.kind) for r in db.exec(statement).all()]


def test_store_twice_and_overlap_keeps_one_row_and_never_regresses(repo, engine, sid):
    assert repo.open_generation(sid, 0, "st-1", 0) is True

    assert repo.store_events(sid, 1, _events(1, 3)) == StoreResult.STORED
    assert repo.store_events(sid, 1, _events(1, 3)) == StoreResult.STORED
    assert repo.store_events(sid, 1, _events(2, 5)) == StoreResult.STORED

    assert [seq for _, seq, _ in _rows(engine, sid)] == [1, 2, 3, 4, 5]
    assert repo.position(sid).stored_seq == 5

    assert repo.store_events(sid, 1, _events(1, 2)) == StoreResult.STORED
    assert repo.position(sid).stored_seq == 5
    assert len(_rows(engine, sid)) == 5


def test_stored_row_maps_event_fields(repo, engine, sid):
    repo.open_generation(sid, 0, "st-1", 6)
    assert repo.store_events(sid, 1, _events(7, 7)) == StoreResult.STORED

    with Session(engine) as db:
        row = db.exec(select(CodeMinionsSessionEvent).where(CodeMinionsSessionEvent.session_id == sid)).one()
    assert (row.generation, row.seq, row.time, row.kind, row.source) == (
        1,
        7,
        "2026-11-18T00:00:07Z",
        "agent.message",
        "agent",
    )
    assert row.payload == {"n": 7}
    assert row.stored_at is not None


def test_stale_generation_store_and_ack_change_nothing(repo, engine, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    repo.store_events(sid, 1, _events(1, 2))
    assert repo.open_generation(sid, 1, "st-2", 10) is True
    repo.store_events(sid, 2, _events(11, 12))
    repo.mark_acked(sid, 2, 11)
    rows_before = _rows(engine, sid)

    assert repo.store_events(sid, 1, _events(3, 20)) == StoreResult.STALE
    assert repo.mark_acked(sid, 1, 20) == StoreResult.STALE

    position = repo.position(sid)
    assert (position.generation, position.stream, position.stored_seq, position.acked_seq) == (2, "st-2", 12, 11)
    assert _rows(engine, sid) == rows_before


def test_store_and_ack_without_position_are_stale(repo, engine, sid):
    assert repo.store_events(sid, 1, _events(1, 2)) == StoreResult.STALE
    assert repo.mark_acked(sid, 1, 1) == StoreResult.STALE
    assert repo.position(sid) is None
    assert _rows(engine, sid) == []


def test_empty_batch_runs_only_the_guard(repo, engine, sid):
    repo.open_generation(sid, 0, "st-1", 3)

    assert repo.store_events(sid, 1, []) == StoreResult.STORED
    assert repo.store_events(sid, 2, []) == StoreResult.STALE
    assert repo.position(sid).stored_seq == 3
    assert _rows(engine, sid) == []


def test_open_generation_compare_and_set_and_start_seq(repo, sid):
    assert repo.open_generation(sid, 0, "st-1", 0) is True
    repo.store_events(sid, 1, _events(1, 4))
    repo.mark_acked(sid, 1, 3)

    assert repo.open_generation(sid, 0, "st-x", 0) is False
    assert repo.open_generation(sid, 2, "st-x", 0) is False
    assert repo.position(sid).generation == 1

    assert repo.open_generation(sid, 1, "st-2", 40) is True
    position = repo.position(sid)
    assert (position.generation, position.stream, position.stored_seq, position.acked_seq) == (2, "st-2", 40, 40)


def test_same_seq_in_two_generations_both_kept(repo, engine, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    repo.store_events(sid, 1, _events(1, 2))
    repo.open_generation(sid, 1, "st-2", 0)
    repo.store_events(sid, 2, _events(1, 2, kind="agent.status"))

    assert _rows(engine, sid) == [
        (1, 1, "agent.message"),
        (1, 2, "agent.message"),
        (2, 1, "agent.status"),
        (2, 2, "agent.status"),
    ]


def test_concurrent_first_open_creates_one_row(repo, engine, sid):
    def first_open(stream: str) -> bool:
        return repo.open_generation(sid, 0, stream, 0)

    if engine.dialect.name == "postgresql":
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(first_open, ["st-a", "st-b", "st-c", "st-d"]))
    else:  # one shared sqlite connection cannot interleave transactions; the race is the second insert
        results = [first_open("st-a"), first_open("st-b")]

    assert results.count(True) == 1
    with Session(engine) as db:
        positions = db.exec(select(CodeMinionsChannelPosition).where(CodeMinionsChannelPosition.session_id == sid))
        assert [p.generation for p in positions.all()] == [1]


def test_ack_capped_at_stored_seq(repo, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    repo.store_events(sid, 1, _events(1, 3))

    assert repo.mark_acked(sid, 1, 9) == StoreResult.STORED
    assert repo.position(sid).acked_seq == 3

    assert repo.mark_acked(sid, 1, 1) == StoreResult.STORED
    assert repo.position(sid).acked_seq == 3


def test_store_refuses_batch_leaving_a_hole_below_it(repo, engine, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    repo.store_events(sid, 1, _events(1, 2))

    assert repo.store_events(sid, 1, _events(4, 5)) == StoreResult.GAP

    assert repo.position(sid).stored_seq == 2
    assert [seq for _, seq, _ in _rows(engine, sid)] == [1, 2]
    assert repo.store_events(sid, 1, _events(3, 5)) == StoreResult.STORED
    assert repo.position(sid).stored_seq == 5


def test_events_between_reads_the_window_of_one_generation_by_seq(repo, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    repo.store_events(sid, 1, _events(1, 4))
    repo.open_generation(sid, 1, "st-2", 0)
    repo.store_events(sid, 2, _events(1, 5, kind="agent.status"))

    window = repo.events_between(sid, 1, 1, 3)

    assert [(e.generation, e.seq, e.kind) for e in window] == [(1, 2, "agent.message"), (1, 3, "agent.message")]
    assert repo.events_between(sid, 1, 4, 4) == []


def test_newest_checkpoint_at_or_below_a_seq_looks_back_across_generations(repo, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    repo.store_events(sid, 1, _events(1, 1) + _events(2, 2, kind="checkpoint.done") + _events(3, 3))
    repo.open_generation(sid, 1, "st-2", 0)
    batch = _events(1, 1) + _events(2, 2, kind="checkpoint.done") + _events(3, 3)
    repo.store_events(sid, 2, batch + _events(4, 4, kind="checkpoint.done"))

    assert repo.newest_checkpoint(sid, 2) == (2, 4)
    assert repo.newest_checkpoint(sid, 2, upto_seq=3) == (2, 2)
    assert repo.newest_checkpoint(sid, 2, upto_seq=1) == (1, 2)
    assert repo.newest_checkpoint(sid, 1, upto_seq=1) is None


def test_page_after_walks_the_ordinals_without_repeats(repo, sid):
    assert repo.open_generation(sid, 0, "st-1", 0) is True
    assert repo.store_events(sid, 1, _events(1, 3)) == StoreResult.STORED
    assert repo.open_generation(sid, 1, "st-2", 0) is True
    assert repo.store_events(sid, 2, _events(1, 2)) == StoreResult.STORED

    seen, after = [], 0
    while page := repo.page_after(sid, after, 2):
        seen.extend((e.generation, e.seq) for e in page)
        after = page[-1].ordinal

    assert seen == [(1, 1), (1, 2), (1, 3), (2, 1), (2, 2)]


def test_page_after_orders_gateway_rows_among_host_rows_by_ordinal(repo, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    repo.store_events(sid, 1, _events(1, 2))
    with repo.unit_of_work() as db:
        repo.insert_gateway_event_in(db, sid, "approval.requested", {}, "2026-11-19T10:00:00Z")
        db.commit()
    repo.store_events(sid, 1, _events(1, 3))

    page = repo.page_after(sid, 0, 10)

    assert [(e.origin, e.generation, e.seq) for e in page] == [
        ("host", 1, 1),
        ("host", 1, 2),
        ("gateway", 0, 1),
        ("host", 1, 3),
    ]
    assert [e.seq for e in repo.page_after(sid, page[1].ordinal, 10)] == [1, 3]


def test_sqlite_supports_upsert_returning():
    # the counter allocation is one INSERT ... ON CONFLICT DO UPDATE ... RETURNING
    assert sqlite3.sqlite_version_info >= (3, 35)


def _ordinals(engine, sid: str) -> list[tuple[str, int, int, int]]:
    statement = (
        select(CodeMinionsSessionEvent)
        .where(CodeMinionsSessionEvent.session_id == sid)
        .order_by(CodeMinionsSessionEvent.ordinal)
    )
    with Session(engine) as db:
        return [(r.origin, r.generation, r.seq, r.ordinal) for r in db.exec(statement).all()]


def test_host_batches_are_host_origin_with_increasing_ordinals(repo, engine, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    assert repo.store_events(sid, 1, _events(1, 3)) == StoreResult.STORED
    assert repo.store_events(sid, 1, _events(2, 5)) == StoreResult.STORED

    rows = _ordinals(engine, sid)
    assert {origin for origin, *_ in rows} == {"host"}
    assert [seq for _, _, seq, _ in rows] == [1, 2, 3, 4, 5]
    ordinals = [ordinal for *_, ordinal in rows]
    assert ordinals == sorted(set(ordinals))


def _insert_gateway_row(engine, sid: str, kind: str) -> None:
    with Session(engine) as db:
        db.add(
            CodeMinionsSessionEvent(
                session_id=sid,
                origin="gateway",
                generation=0,
                seq=1,
                ordinal=1000,
                time="2026-11-18T00:00:00Z",
                kind=kind,
                source="gateway",
                payload={},
            )
        )
        db.commit()


def test_host_stream_readers_ignore_gateway_rows(repo, engine, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    repo.store_events(sid, 1, _events(1, 2))
    _insert_gateway_row(engine, sid, "checkpoint.done")

    assert repo.events_between(sid, 0, 0, 10) == []
    assert [e.seq for e in repo.events_between(sid, 1, 0, 10)] == [1, 2]
    assert repo.newest_checkpoint(sid, 1) is None


def test_concurrent_batches_get_disjoint_ordinals(repo, engine, sid):
    repo.open_generation(sid, 0, "st-1", 0)

    def store(last: int) -> StoreResult:
        return repo.store_events(sid, 1, _events(1, last))

    if engine.dialect.name == "postgresql":
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(store, [3, 4]))
    else:  # one shared sqlite connection runs the transactions in turn
        results = [store(3), store(4)]

    assert results == [StoreResult.STORED, StoreResult.STORED]
    ordinals = [ordinal for *_, ordinal in _ordinals(engine, sid)]
    assert len(ordinals) == 4
    assert len(set(ordinals)) == 4
    with Session(engine) as db:
        counter = db.get(CodeMinionsEventCounter, sid)
    assert counter.next_ordinal == 1 + 3 + 4  # each batch took a block of its own size


def _refused(seq: int, message_id: object, error: object) -> dict[str, object]:
    payload = {"message_id": message_id, "error": error}
    return {"seq": seq, "time": "2026-11-19T00:00:00Z", "kind": "message.refused", "source": "host", "payload": payload}


def test_busy_refusal_for_matches_only_a_busy_refusal_of_that_message_in_sql(repo, engine, sid):
    """CR-007: the match is made in the query, on the payload's message id and error code."""
    other = CodeMinionsSessionRepository(engine=engine).insert_session(user_id="u2", task="t", configuration={}).id
    busy = {"code": "busy", "message": "agent is busy", "retryable": True}
    for session_id in (sid, other):
        assert repo.open_generation(session_id, 0, f"st-{session_id}", 0)
    repo.store_events(
        sid,
        1,
        [
            _refused(1, "m-stopped", {"code": "stopped"}),
            _refused(2, "m-busy", busy),
            _refused(3, "m-odd", "busy"),
            _refused(4, 7, busy),
        ],
    )
    repo.store_events(other, 1, [_refused(1, "m-elsewhere", busy)])

    try:
        assert repo.busy_refusal_for(sid, "m-busy")
        assert not repo.busy_refusal_for(sid, "m-stopped")
        assert not repo.busy_refusal_for(sid, "m-odd")
        assert not repo.busy_refusal_for(sid, "m-elsewhere")
        assert not repo.busy_refusal_for(other, "m-busy")
        assert not repo.busy_refusal_for(sid, "m-none")
    finally:
        with Session(engine) as db:
            db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == other))
            db.commit()


def test_inserts_mark_session_for_wake(repo, engine, sid, monkeypatch):
    monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(lambda cls: engine))
    repo.open_generation(sid, 0, "st-1", 0)
    with Session(engine) as db:
        assert take(db) == set()
        repo.lock_counter_in(db, sid)
        assert take(db) == set()
        repo.insert_gateway_event_in(db, sid, "user.message", {}, "2026-11-18T00:00:01Z")
        assert take(db) == {session_key(sid)}
        assert take(db) == set()
        db.rollback()

    # store_events opens its own joined session inside transactional_session: the mark lands on the real one
    with transactional_session() as real:
        assert repo.store_events(sid, 1, []) is StoreResult.STORED
        assert take(real) == set()
        assert repo.store_events(sid, 1, _events(1, 2)) is StoreResult.STORED
        assert take(real) == {session_key(sid)}
        assert take(real) == set()


def _append(engine, sid: str, kind: str, source: str = "gateway", payload: dict | None = None) -> int:
    """Append one event through the real insert path; returns its ordinal."""
    with Session(engine) as db:
        row = CodeMinionsEventRepository(engine=engine).insert_gateway_event_in(
            db, sid, kind, payload or {}, "2026-11-25T00:00:00Z", source=source
        )
        db.commit()
        return row.ordinal


def _refuse(engine, sid: str, source: str = "gateway", reason: str = "budget_exceeded") -> int:
    return _append(engine, sid, "llm.refused", source, {"reason": reason})


def test_gateway_refusal_in_turn_window(repo, engine, sid):
    assert repo.gateway_refusal_in_turn(sid, "budget_exceeded") is False
    _append(engine, sid, "user.message", "user")
    _append(engine, sid, "agent.turn_end", "host")
    refused = _refuse(engine, sid)
    assert repo.gateway_refusal_in_turn(sid, "budget_exceeded") is True
    assert repo.gateway_refusal_in_turn(sid, "other_reason") is False
    # before_ordinal excludes rows at or after it
    assert repo.gateway_refusal_in_turn(sid, "budget_exceeded", before_ordinal=refused) is False
    assert repo.gateway_refusal_in_turn(sid, "budget_exceeded", before_ordinal=refused + 1) is True
    # a boundary after the refusal closes the window; one beyond before_ordinal does not
    boundary = _append(engine, sid, "agent.turn_end", "host")
    assert repo.gateway_refusal_in_turn(sid, "budget_exceeded") is False
    assert repo.gateway_refusal_in_turn(sid, "budget_exceeded", before_ordinal=boundary) is True
    refused_again = _refuse(engine, sid)
    assert repo.gateway_refusal_in_turn(sid, "budget_exceeded") is True
    user = _append(engine, sid, "user.message", "user")
    assert repo.gateway_refusal_in_turn(sid, "budget_exceeded") is False
    assert repo.gateway_refusal_in_turn(sid, "budget_exceeded", before_ordinal=user) is True
    assert refused_again < user


def test_gateway_refusal_in_turn_since_excludes_older_rows(repo, engine, sid):
    _refuse(engine, sid)
    assert repo.gateway_refusal_in_turn(sid, "budget_exceeded", since=utcnow() - timedelta(minutes=1)) is True
    assert repo.gateway_refusal_in_turn(sid, "budget_exceeded", since=utcnow() + timedelta(minutes=1)) is False


def test_gateway_refusal_in_turn_ignores_agent_source_refusals(repo, engine, sid):
    _refuse(engine, sid, source="agent")
    assert repo.gateway_refusal_in_turn(sid, "budget_exceeded") is False


def test_gateway_refusal_in_turn_uses_the_callers_session(repo, engine, sid):
    _refuse(engine, sid)
    with Session(engine) as db:
        assert repo.gateway_refusal_in_turn(sid, "budget_exceeded", db=db) is True


# Turn boundaries (spec §1): an ``agent.turn_end``, or a ``session.stopped`` with no ``agent.turn_end`` since the
# previous boundary, so a stop right after a turn end opens no turn; ``setup.done`` is never a boundary.
_BOUNDARY_SEQUENCES = {
    "two_turn_ends": (["setup.done", "agent.turn_end", "agent.turn_end"], [2, 3]),
    "stop_mid_turn": (["setup.done", "agent.turn_end", "user.message", "session.stopped"], [2, 4]),
    "stop_right_after_turn_end": (["setup.done", "agent.turn_end", "session.stopped"], [2]),
    "turn_end_after_stop": (["setup.done", "session.stopped", "agent.turn_end"], [2, 3]),
}


def _store_kinds(repo, sid: str, kinds: list[str]) -> None:
    """Stores one event per kind; seq and ordinal are the kind's 1-based position."""
    assert repo.open_generation(sid, 0, "st-1", 0) is True
    assert repo.store_events(sid, 1, [_event(s, kind) for s, kind in enumerate(kinds, start=1)]) == StoreResult.STORED


@pytest.mark.parametrize(("kinds", "expected"), list(_BOUNDARY_SEQUENCES.values()), ids=list(_BOUNDARY_SEQUENCES))
def test_finished_turns_counts_turn_ends_and_stops_never_setup_done(repo, sid, kinds, expected):
    _store_kinds(repo, sid, kinds)

    turns = repo.finished_turns(sid)

    assert [(b.ordinal, b.kind) for b in turns] == [(ordinal, kinds[ordinal - 1]) for ordinal in expected]


@pytest.mark.parametrize(("kinds", "expected"), list(_BOUNDARY_SEQUENCES.values()), ids=list(_BOUNDARY_SEQUENCES))
def test_turn_start_ordinal_agrees_with_finished_turns(repo, sid, kinds, expected):
    _store_kinds(repo, sid, kinds)
    turns = repo.finished_turns(sid)

    assert repo.turn_start_ordinal(sid, 0) == 1
    for index, boundary in enumerate(turns, start=1):
        assert repo.turn_start_ordinal(sid, index) == boundary.ordinal + 1
    assert repo.turn_start_ordinal(sid, len(turns) + 1) is None


def test_finished_turns_of_a_session_with_no_boundary_is_empty(repo, sid):
    _store_kinds(repo, sid, ["setup.done", "user.message"])

    assert repo.finished_turns(sid) == []
    assert repo.turn_start_ordinal(sid, 1) is None


# Turn id rotation at ingest (spec §1): every stored boundary takes the session's current turn id, and the session
# moves on to a new uuid4.


def _current_turn_id(engine, sid: str) -> str | None:
    with Session(engine) as db:
        return db.exec(select(CodeMinionsSession.current_turn_id).where(CodeMinionsSession.id == sid)).one()


def _turn_ids(engine, sid: str) -> list[tuple[str, str | None]]:
    statement = (
        select(CodeMinionsSessionEvent.kind, CodeMinionsSessionEvent.turn_id)
        .where(CodeMinionsSessionEvent.session_id == sid)
        .order_by(CodeMinionsSessionEvent.ordinal)
    )
    with Session(engine) as db:
        return [tuple(row) for row in db.exec(statement).all()]


def _event(seq: int, kind: str) -> dict:
    return {"seq": seq, "time": f"2026-11-25T00:00:{seq:02d}Z", "kind": kind, "source": "agent", "payload": {}}


def _is_uuid4(value: str | None) -> bool:
    return value is not None and UUID(value).version == 4


def test_turn_end_takes_the_current_turn_id_and_the_session_rotates(repo, engine, sid):
    before = _current_turn_id(engine, sid)
    assert repo.open_generation(sid, 0, "st-1", 0) is True

    assert repo.store_events(sid, 1, [_event(1, "user.message"), _event(2, "agent.turn_end")]) == StoreResult.STORED

    after = _current_turn_id(engine, sid)
    assert _turn_ids(engine, sid) == [("user.message", None), ("agent.turn_end", before)]
    assert _is_uuid4(after)
    assert after != before


def test_resent_turn_end_changes_nothing(repo, engine, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    repo.store_events(sid, 1, [_event(1, "agent.turn_end")])
    stamped, current = _turn_ids(engine, sid), _current_turn_id(engine, sid)

    assert repo.store_events(sid, 1, [_event(1, "agent.turn_end")]) == StoreResult.STORED

    assert _turn_ids(engine, sid) == stamped
    assert _current_turn_id(engine, sid) == current


def test_session_stopped_mid_turn_rotates(repo, engine, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    repo.store_events(sid, 1, [_event(1, "agent.update")])
    before = _current_turn_id(engine, sid)

    repo.store_events(sid, 1, [_event(2, "session.stopped")])

    assert _turn_ids(engine, sid)[-1] == ("session.stopped", before)
    assert _current_turn_id(engine, sid) not in (None, before)


def test_a_stop_right_after_a_turn_end_takes_no_turn_id_and_rotates_nothing(repo, engine, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    repo.store_events(sid, 1, [_event(1, "agent.turn_end")])
    before = _current_turn_id(engine, sid)

    repo.store_events(sid, 1, [_event(2, "session.stopped")])

    assert _turn_ids(engine, sid)[-1] == ("session.stopped", None)
    assert _current_turn_id(engine, sid) == before
    assert [b.ordinal for b in repo.finished_turns(sid)] == [1]


def test_a_stop_after_the_user_wrote_again_ends_that_turn(repo, engine, sid):
    """The user's message opens the next turn, so a stop after it is no longer right after the turn end."""
    repo.open_generation(sid, 0, "st-1", 0)
    repo.store_events(sid, 1, [_event(1, "agent.turn_end")])
    _append(engine, sid, "user.message", source="user")
    before = _current_turn_id(engine, sid)

    repo.store_events(sid, 1, [_event(2, "session.stopped")])

    assert _turn_ids(engine, sid)[-1] == ("session.stopped", before)
    assert _current_turn_id(engine, sid) not in (None, before)
    assert [b.kind for b in repo.finished_turns(sid)] == ["agent.turn_end", "session.stopped"]


def test_two_sessions_never_share_a_turn_id(repo, engine, sid):
    other = CodeMinionsSessionRepository(engine=engine).insert_session(user_id="u1", task="t", configuration={}).id
    try:
        for session_id in (sid, other):
            repo.open_generation(session_id, 0, "st-1", 0)
            repo.store_events(session_id, 1, [_event(1, "agent.turn_end")])

        ids = [_turn_ids(engine, s)[0][1] for s in (sid, other)] + [_current_turn_id(engine, s) for s in (sid, other)]
        assert len(set(ids)) == 4
        assert all(_is_uuid4(i) for i in ids)
    finally:
        with Session(engine) as db:
            db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == other))
            db.commit()


def test_batch_with_two_boundaries_rotates_twice_in_ordinal_order(repo, engine, sid):
    first = _current_turn_id(engine, sid)
    repo.open_generation(sid, 0, "st-1", 0)

    repo.store_events(sid, 1, [_event(1, "agent.turn_end"), _event(2, "user.message"), _event(3, "agent.turn_end")])

    (_, one), (_, middle), (_, two) = _turn_ids(engine, sid)
    last = _current_turn_id(engine, sid)
    assert one == first
    assert middle is None
    assert _is_uuid4(two) and _is_uuid4(last)
    assert len({first, two, last}) == 3


def test_session_without_a_turn_id_stamps_nothing_and_stays_null(repo, engine, sid):
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == sid).values(current_turn_id=None))
        db.commit()
    repo.open_generation(sid, 0, "st-1", 0)

    repo.store_events(sid, 1, [_event(1, "agent.turn_end"), _event(2, "user.message"), _event(3, "session.stopped")])

    assert _turn_ids(engine, sid) == [("agent.turn_end", None), ("user.message", None), ("session.stopped", None)]
    assert _current_turn_id(engine, sid) is None


def _state_event(seq: int, state: str) -> dict:
    return {
        "seq": seq,
        "time": f"2026-12-09T00:00:{seq:02d}Z",
        "kind": "agent.state",
        "source": "agent",
        "payload": {"state": state, "turn": "idle", "open_question_ids": []},
    }


def _answer(engine, session_id: str, question_id: str, outbox_state: str | None) -> None:
    """A real ``user.answer`` through the gateway append (origin gateway, generation 0), with its outbox row."""
    message_id = f"m-{question_id}"
    with Session(engine) as db:
        if outbox_state is not None:
            db.add(
                CodeMinionsOutboxMessage(
                    session_id=session_id,
                    message_id=message_id,
                    kind="session.answer",
                    payload={"question_id": question_id},
                    state=outbox_state,
                )
            )
        append_user_event_in(
            db, session_id, "user.answer", {"question_id": question_id, "answer": "a", "message_id": message_id}
        )
        db.commit()


def test_agent_contexts_read_snapshot_position_mark_and_answered_ids_grouped(repo, engine, sid):
    other = CodeMinionsSessionRepository(engine=engine).insert_session(user_id="u1", task="t", configuration={}).id
    bare = CodeMinionsSessionRepository(engine=engine).insert_session(user_id="u1", task="t", configuration={}).id
    try:
        repo.open_generation(sid, 0, "st-1", 0)
        repo.store_events(sid, 1, [_state_event(1, "working")])
        _answer(engine, sid, "q-before", "accepted")  # stored before generation 2's first host row
        repo.open_generation(sid, 1, "st-2", 0)
        repo.store_events(sid, 2, [_event(1, "agent.message"), _state_event(2, "idle"), _state_event(3, "asking")])
        _answer(engine, sid, "q-accepted", "accepted")
        _answer(engine, sid, "q-pending", "pending")
        _answer(engine, sid, "q-covered", "covered")
        _answer(engine, sid, "q-refused", "refused")
        _answer(engine, sid, "q-lost", "lost")
        repo.open_generation(other, 0, "st-1", 0)
        repo.store_events(other, 1, [_state_event(1, "old"), _event(2, "agent.message"), _state_event(3, "new")])
        with Session(engine) as db:
            db.exec(
                update(CodeMinionsChannelPosition)
                .where(CodeMinionsChannelPosition.session_id == other)
                .values(retired_generation=1, retired_seq=2)
            )
            db.commit()
        statements: list[str] = []

        def count(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        event.listen(engine, "before_cursor_execute", count)
        try:
            contexts = repo.agent_contexts([sid, other, bare])
        finally:
            event.remove(engine, "before_cursor_execute", count)

        assert len(statements) <= 5
        assert set(contexts) == {sid, other, bare}
        main = contexts[sid]
        assert (main.state, main.generation, main.retired) == ("starting", 2, None)
        assert (main.snapshot.generation, main.snapshot.seq, main.snapshot.payload["state"]) == (2, 3, "asking")
        assert main.answered == {"q-accepted", "q-pending", "q-covered"}
        second = contexts[other]
        assert (second.generation, second.retired) == (1, (1, 2))
        assert (second.snapshot.seq, second.snapshot.payload["state"]) == (3, "new")
        assert second.answered == frozenset()
        assert contexts[bare] == AgentContext(
            state="starting", generation=None, retired=None, snapshot=None, answered=frozenset()
        )
        assert repo.agent_contexts([]) == {}
    finally:
        with Session(engine) as db:
            db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id.in_([other, bare])))
            db.commit()


def _question(seq: int, question_id: str) -> dict:
    return {
        "seq": seq,
        "time": f"2026-12-16T00:00:{seq:02d}Z",
        "kind": "agent.question",
        "source": "agent",
        "payload": {"question_id": question_id},
    }


def _set_clear(engine, session_id: str, **columns) -> None:
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(**columns))
        db.commit()


def test_agent_contexts_mark_a_question_first_asked_at_or_before_the_clear_as_stale(repo, engine, sid):
    other = CodeMinionsSessionRepository(engine=engine).insert_session(user_id="u1", task="t", configuration={}).id
    try:
        repo.open_generation(sid, 0, "st-1", 0)
        repo.store_events(sid, 1, [_question(1, "q-old")])
        _set_clear(engine, sid, reset_epoch=1, reset_seq=repo.last_ordinals([sid])[sid])
        repo.store_events(sid, 1, [_question(2, "q-old"), _question(3, "q-new")])  # q-old is asked again after it
        repo.open_generation(other, 0, "st-1", 0)
        repo.store_events(other, 1, [_question(1, "q-other")])  # a session that was never cleared

        contexts = repo.agent_contexts([sid, other])

        assert contexts[sid].stale == {"q-old"}
        assert contexts[sid].all_stale is False
        assert contexts[sid].is_stale("q-old") and not contexts[sid].is_stale("q-new")
        assert not contexts[sid].is_stale("q-without-a-row")  # an id the journal never asked is not stale
        assert contexts[other].stale == frozenset()
    finally:
        with Session(engine) as db:
            db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == other))
            db.commit()


@pytest.mark.parametrize("owed", ["reset", "start"])
def test_agent_contexts_make_every_question_stale_while_the_reset_is_owed_or_not_yet_started(repo, engine, sid, owed):
    repo.open_generation(sid, 0, "st-1", 0)
    repo.store_events(sid, 1, [_question(1, "q-1")])
    _set_clear(engine, sid, reset_epoch=1, reset_seq=0, reset_owed=owed)

    context = repo.agent_contexts([sid])[sid]

    assert context.all_stale is True
    assert context.is_stale("q-1") and context.is_stale("q-without-a-row")


def test_payload_text_reads_one_key_of_one_event_and_none_for_the_rest(repo, sid):
    repo.open_generation(sid, 0, "st-1", 0)
    events = _events(1, 2)
    events[0]["payload"] = {"model": "gpt-4o", "empty": "", "n": 1}
    repo.store_events(sid, 1, events)
    first = repo.last_ordinals([sid])[sid] - 1

    assert repo.payload_text(sid, first, "model") == "gpt-4o"
    assert repo.payload_text(sid, first, "empty") is None
    assert repo.payload_text(sid, first, "n") is None
    assert repo.payload_text(sid, first, "missing") is None
    assert repo.payload_text(sid, 999, "model") is None
