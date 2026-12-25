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

"""``scan_visible``: the bounded, kind-filtered read of a session's events behind the user events page."""

from __future__ import annotations

import pytest
from sqlalchemy import delete
from sqlmodel import Session, SQLModel

from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository, StoreResult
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
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.service.codeminions._support.admission import no_admit

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
]
HIDDEN = "gateway.internal"
VISIBLE = "agent.update"
TIME = "2026-11-22T10:00:00Z"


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


def _append(repo, sid: str, kinds: list[str]) -> list[int]:
    with repo.unit_of_work() as db:
        ordinals = [repo.insert_gateway_event_in(db, sid, kind, {}, TIME).ordinal for kind in kinds]
        db.commit()
    return ordinals


def test_scan_visible_stops_at_scan_max(repo, sid):
    ordinals = _append(repo, sid, [HIDDEN] * 1500 + [VISIBLE] * 2)

    rows, last_scanned = repo.scan_visible(sid, 0, 10, 1000)

    assert rows == []
    assert last_scanned == ordinals[999]

    rows, last_scanned = repo.scan_visible(sid, last_scanned, 10, 1000)

    assert [r.ordinal for r in rows] == ordinals[1500:]
    assert last_scanned == ordinals[-1]


def test_scan_visible_stops_at_limit(repo, sid):
    ordinals = _append(repo, sid, [HIDDEN, VISIBLE, HIDDEN, VISIBLE, VISIBLE, HIDDEN])

    rows, last_scanned = repo.scan_visible(sid, 0, 2, 1000)

    assert [r.ordinal for r in rows] == [ordinals[1], ordinals[3]]
    assert last_scanned == ordinals[3]

    rows, last_scanned = repo.scan_visible(sid, last_scanned, 2, 1000)

    assert [r.ordinal for r in rows] == [ordinals[4]]
    assert last_scanned == ordinals[5]


def test_scan_visible_with_nothing_after_returns_after(repo, sid):
    ordinals = _append(repo, sid, [VISIBLE])

    assert repo.scan_visible(sid, ordinals[0], 10, 1000) == ([], ordinals[0])


def test_count_kinds_before_counts_each_kind_below_ordinal(repo, sid, engine):
    other = (
        CodeMinionsSessionRepository(engine=engine, admit=no_admit)
        .insert_session(user_id="u1", task="t", configuration={})
        .id
    )
    ordinals = _append(repo, sid, ["agent.turn_end", "setup.done", "agent.turn_end", VISIBLE, "agent.turn_end"])
    _append(repo, other, ["agent.turn_end", "setup.done"])
    kinds = ("agent.turn_end", "setup.done", "agent.missing")

    assert repo.count_kinds_before(sid, ordinals[3], kinds) == {
        "agent.turn_end": 2,
        "setup.done": 1,
        "agent.missing": 0,
    }
    assert repo.count_kinds_before(sid, ordinals[0], kinds) == {
        "agent.turn_end": 0,
        "setup.done": 0,
        "agent.missing": 0,
    }
    assert repo.count_kinds_before(sid, ordinals[-1] + 1, kinds)["agent.turn_end"] == 3


def test_latest_setup_event_is_the_newest_setup_event_below_the_ordinal(repo, sid, engine):
    other = (
        CodeMinionsSessionRepository(engine=engine, admit=no_admit)
        .insert_session(user_id="u1", task="t", configuration={})
        .id
    )
    with repo.unit_of_work() as db:
        ordinals = [
            repo.insert_gateway_event_in(db, sid, kind, payload, TIME).ordinal
            for kind, payload in [
                (VISIBLE, {}),
                ("setup.phase", {"phase": "plugins", "state": "started", "name": "a"}),
                ("gateway.decision", {}),
                ("setup.phase", {"phase": "plugins", "state": "done", "name": "a"}),
                ("setup.done", {"result": "ok"}),
            ]
        ]
        repo.insert_gateway_event_in(db, other, "setup.phase", {"phase": "clone", "state": "started"}, TIME)
        db.commit()

    assert repo.latest_setup_event(sid, ordinals[0]) is None
    assert repo.latest_setup_event(sid, ordinals[2]) == (
        "setup.phase",
        {"phase": "plugins", "state": "started", "name": "a"},
    )
    assert repo.latest_setup_event(sid, ordinals[3])[1]["state"] == "started"
    assert repo.latest_setup_event(sid, ordinals[4])[1]["state"] == "done"
    assert repo.latest_setup_event(sid, ordinals[-1] + 1) == ("setup.done", {"result": "ok"})


def test_session_events_turn_kinds_index_declared():
    indexes = {index.name: index for index in CodeMinionsSessionEvent.__table__.indexes}

    index = indexes["ix_codeminions_session_events_turn_kinds"]

    assert [column.name for column in index.columns] == ["session_id", "ordinal"]
    where = str(index.dialect_options["postgresql"]["where"])
    assert "agent.turn_end" in where
    assert "setup.done" in where


def test_turn_start_ordinal_and_sweep_candidates_order_and_counts(engine, repo):
    sessions = CodeMinionsSessionRepository(engine=engine, admit=no_admit)
    old = sessions.insert_session(user_id="u1", task="t", configuration={}, conversation_id="c-old").id
    new = sessions.insert_session(user_id="u1", task="t", configuration={}, conversation_id="c-new").id
    no_chat = sessions.insert_session(user_id="u1", task="t", configuration={}).id
    no_turn = sessions.insert_session(user_id="u1", task="t", configuration={}, conversation_id="c-none").id
    # old: ordinals 1..5 -> turns end at 3 and 5
    ordinals = _append(repo, old, [VISIBLE, VISIBLE, "agent.turn_end", VISIBLE, "agent.turn_end"])
    _append(repo, new, [VISIBLE, "agent.turn_end"])
    _append(repo, no_chat, ["agent.turn_end"])
    _append(repo, no_turn, [VISIBLE])

    assert ordinals == [1, 2, 3, 4, 5]
    assert repo.turn_start_ordinal(old, 0) == 1
    assert repo.turn_start_ordinal(old, 1) == 4
    assert repo.turn_start_ordinal(old, 2) == 6
    assert repo.turn_start_ordinal(old, 3) is None

    rows = sessions.sweep_candidates(10, None)

    assert [(r.session_id, r.conversation_id, r.last_turn_end_ordinal, r.turn_count) for r in rows] == [
        (new, "c-new", 2, 1),
        (old, "c-old", 5, 2),
    ]
    page = sessions.sweep_candidates(1, None)
    assert [r.session_id for r in page] == [new]
    assert [r.session_id for r in sessions.sweep_candidates(1, page[-1].cursor)] == [old]
    assert sessions.sweep_candidates(1, rows[-1].cursor) == []


def _store(repo, sid: str, kinds: list[str]) -> None:
    """Stores ``kinds`` as one host batch, which applies the turn rule and stamps turn ids (``store_events``)."""
    assert repo.open_generation(sid, 0, "st-1", 0) is True
    events = [
        {"seq": s, "time": TIME, "kind": kind, "source": "agent", "payload": {}} for s, kind in enumerate(kinds, 1)
    ]
    assert repo.store_events(sid, 1, events) == StoreResult.STORED


def test_sweep_candidates_count_a_turn_ended_by_a_stop(engine, repo):
    sessions = CodeMinionsSessionRepository(engine=engine, admit=no_admit)
    stopped = sessions.insert_session(user_id="u1", task="t", configuration={}, conversation_id="c-stop").id
    only_stop = sessions.insert_session(user_id="u1", task="t", configuration={}, conversation_id="c-only").id
    _store(repo, stopped, [VISIBLE, "agent.turn_end", "user.message", VISIBLE, "session.stopped"])
    _store(repo, only_stop, [VISIBLE, "session.stopped"])

    rows = {r.session_id: (r.last_turn_end_ordinal, r.turn_count) for r in sessions.sweep_candidates(10, None)}

    assert rows == {stopped: (5, 2), only_stop: (2, 1)}


def test_sweep_candidates_skip_a_stop_right_after_a_turn_end(engine, repo):
    sessions = CodeMinionsSessionRepository(engine=engine, admit=no_admit)
    sid = sessions.insert_session(user_id="u1", task="t", configuration={}, conversation_id="c-1").id
    _store(repo, sid, [VISIBLE, "agent.turn_end", "session.stopped"])

    [row] = sessions.sweep_candidates(10, None)

    assert (row.last_turn_end_ordinal, row.turn_count) == (2, 1)
    assert [b.ordinal for b in repo.finished_turns(sid)] == [2]


def test_a_stop_stored_before_turn_ids_keeps_the_copied_turn_indexes(engine, repo):
    """A pre-change session's stop carries no turn id: its turns stay numbered by ``agent.turn_end`` alone, as copied."""
    sessions = CodeMinionsSessionRepository(engine=engine, admit=no_admit)
    sid = sessions.insert_session(user_id="u1", task="t", configuration={}, conversation_id="c-old").id
    _append(repo, sid, [VISIBLE, "agent.turn_end", "user.message", VISIBLE, "session.stopped"])

    [row] = sessions.sweep_candidates(10, None)

    assert (row.last_turn_end_ordinal, row.turn_count) == (2, 1)
    assert [b.ordinal for b in repo.finished_turns(sid)] == [2]
    assert repo.turn_start_ordinal(sid, 2) is None


def _write(repo, sid: str, rows: list[tuple[str, dict, str]]) -> list[int]:
    with repo.unit_of_work() as db:
        ordinals = [
            repo.insert_gateway_event_in(db, sid, kind, payload, TIME, source).ordinal for kind, payload, source in rows
        ]
        db.commit()
    return ordinals


def _tool(update_kind: str, tool_call_id) -> tuple[str, dict, str]:
    return ("agent.update", {"update": {"sessionUpdate": update_kind, "toolCallId": tool_call_id}}, "agent")


def test_tool_call_ordinals_min_per_id(repo, sid, engine):
    other = (
        CodeMinionsSessionRepository(engine=engine, admit=no_admit)
        .insert_session(user_id="u1", task="t", configuration={})
        .id
    )
    ordinals = _write(
        repo,
        sid,
        [
            _tool("tool_call_update", "tc-1"),
            _tool("tool_call", "tc-1"),
            _tool("tool_call", "tc-2"),
            _tool("tool_call", "tc-1"),
            _tool("tool_call", 7),
            _tool("tool_call", "tc-3"),
            ("agent.message", {"update": {"sessionUpdate": "tool_call", "toolCallId": "tc-2"}}, "agent"),
        ],
    )
    _write(repo, other, [_tool("tool_call", "tc-1")])

    assert repo.tool_call_ordinals(sid, ["tc-1", "tc-2", "tc-4", "7"]) == {"tc-1": ordinals[1], "tc-2": ordinals[2]}
    assert repo.tool_call_ordinals(sid, []) == {}
