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

"""The ``history_pairs`` reconcile step (AC21): over ``sweep_candidates`` it hands each page to the bridge's repair,
which names the sessions whose chat misses a reference pair and writes them; a pair dropped by a whole-history write
is back after one pass. With no repair in the slot the step does nothing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import Engine, event
from sqlmodel import Session, SQLModel

from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository, SweepCandidate
from codemie.repository.codeminions_turn_end_repository import CodeMinionsTurnEndRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
)
from codemie.rest_api.models.conversation import Conversation
from codemie.service.codeminions_chat.codeminion_turn_materializer import CODEMINION_REF_KIND, input_ref
from codemie.rest_api.security.user import User
from codemie.service.codeminions.sessions import reconcile
from codemie.service.codeminions.sessions.reconcile import HistoryPairSweep, Reconciler
from codemie.service.codeminions_chat.conversation_lock import NoConversationLock
from codemie.service.codeminions_chat.history_pairs import HistoryPairWriter
from codemie.service.codeminions_chat.history_repair import HistoryPairRepair
from codemie.service.codeminions_chat.turn_end import TurnEndStep
from tests.codemie.service.codeminions.sessions.conftest import DrainingSnapshotEngine
from tests.codemie.service.codeminions_chat.test_history_pairs import CHAT_TABLES, EVENT_TABLES, _Feed
from tests.codemie.service.codeminions_chat.store_support import json_serializer
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.service.codeminions._support.admission import no_admit

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsSessionEvent.__table__,
]
FLAG = "codemie.configs.customer_config.CustomerConfig.is_feature_enabled"
BASE = datetime(2026, 1, 1, tzinfo=UTC)
_SERVICE = "codemie.service.conversation_service"


@pytest.fixture(autouse=True)
def flag_on():
    with patch(FLAG, return_value=True) as flag:
        yield flag


@pytest.fixture
def repo():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield CodeMinionsSessionRepository(engine=engine, admit=no_admit)
    engine.dispose()


class FakeRepairs:
    """``lacking`` sessions are named missing; ``repair_one`` records them, ``fail`` ones raise."""

    def __init__(self, lacking: set[str], fail: set[str] = frozenset()) -> None:
        self.lacking = lacking
        self.fail = fail
        self.pages: list[list[str]] = []
        self.repaired: list[str] = []

    def missing(self, candidates: list[SweepCandidate]) -> list[str]:
        self.pages.append([c.session_id for c in candidates])
        return [c.session_id for c in candidates if c.session_id in self.lacking]

    def repair_one(self, session_id: str) -> object:
        if session_id in self.fail:
            raise RuntimeError("boom")
        self.repaired.append(session_id)
        return "written"


def _candidates(n: int) -> list[SweepCandidate]:
    return [SweepCandidate(f"s{i}", f"c{i}", BASE - timedelta(minutes=i), 10 + i, i + 1) for i in range(n)]


class Pages:
    def __init__(self, rows: list[SweepCandidate]) -> None:
        self.rows = rows
        self.calls: list[tuple[int, tuple | None]] = []

    def __call__(self, limit: int, after):
        self.calls.append((limit, after))
        start = 0 if after is None else next(i for i, r in enumerate(self.rows) if r.cursor == after) + 1
        return self.rows[start : start + limit]


def _reconciler(repo, fake_runtime, fake_host, sweep: HistoryPairSweep | None) -> Reconciler:
    return Reconciler(repo, fake_runtime, DrainingSnapshotEngine(repo, fake_runtime, fake_host), history_repairs=sweep)


async def test_history_pairs_step_sits_beside_deleted_chats(repo, fake_runtime, fake_host):
    names = [name for name, _ in _reconciler(repo, fake_runtime, fake_host, None)._after_diff()]

    assert names.index("history_pairs") == names.index("deleted_chats") - 1


async def test_without_a_repair_the_step_reads_nothing(repo, fake_runtime, fake_host):
    pages = Pages(_candidates(2))

    with patch.object(repo, "sweep_candidates", pages):
        await _reconciler(repo, fake_runtime, fake_host, None).run_pass()

    assert pages.calls == []


async def test_only_the_sessions_named_missing_are_repaired_page_by_page(repo, fake_runtime, fake_host):
    repairs = FakeRepairs({"s1", "s3"})
    rows = _candidates(5)
    pages = Pages(rows)

    with patch.object(repo, "sweep_candidates", pages):
        await _reconciler(repo, fake_runtime, fake_host, HistoryPairSweep(repairs, page_size=2)).run_pass()

    assert repairs.pages == [["s0", "s1"], ["s2", "s3"], ["s4"]]  # one ``missing`` call per page
    assert repairs.repaired == ["s1", "s3"]
    assert pages.calls == [(2, None), (2, rows[1].cursor), (2, rows[3].cursor)]


async def test_a_failed_repair_fails_no_other_session(repo, fake_runtime, fake_host):
    repairs = FakeRepairs({"s0", "s1", "s2"}, fail={"s1"})

    with patch.object(repo, "sweep_candidates", Pages(_candidates(3))):
        await _reconciler(repo, fake_runtime, fake_host, HistoryPairSweep(repairs)).run_pass()

    assert repairs.repaired == ["s0", "s2"]


async def test_a_failing_page_read_does_not_fail_the_pass(repo, fake_runtime, fake_host):
    repairs = FakeRepairs({"s0"})

    def boom(_limit, _after):
        raise RuntimeError("db down")

    with patch.object(repo, "sweep_candidates", boom):
        await _reconciler(repo, fake_runtime, fake_host, HistoryPairSweep(repairs)).run_pass()

    assert repairs.repaired == []


async def test_a_pass_stops_at_its_budget_and_the_next_pass_resumes_after_its_cursor(repo, fake_runtime, fake_host):
    repairs = FakeRepairs(set())
    rows = _candidates(5)
    pages = Pages(rows)
    position = reconcile.SweepPosition()

    def one_pass():
        sweep = HistoryPairSweep(repairs, page_size=2, budget_s=0, position=position)
        return _reconciler(repo, fake_runtime, fake_host, sweep).run_pass()

    with patch.object(repo, "sweep_candidates", pages):
        await one_pass()
        assert pages.calls == [(2, None)]  # the budget is spent after one page
        await one_pass()
        await one_pass()  # the last page is short: the sweep wraps
        await one_pass()

    assert pages.calls == [(2, None), (2, rows[1].cursor), (2, rows[3].cursor), (2, None)]


# --- AC21: the bridge's repair over a real chat history ------------------------------------------------------------


@pytest.fixture
def chat_engine():
    engine = constrained_sqlite_engine()
    engine.dialect._json_serializer = json_serializer
    SQLModel.metadata.create_all(engine, tables=[*CHAT_TABLES, *EVENT_TABLES])
    with patch("codemie.clients.postgres.PostgresClient.get_engine", return_value=engine):
        yield engine
    engine.dispose()


def _history_len(engine) -> int:
    with Session(engine) as db:
        return len(db.get(Conversation, "chat-1").history)


async def test_a_pair_dropped_by_a_whole_history_write_is_back_after_one_pass(chat_engine, fake_runtime, fake_host):
    sessions = CodeMinionsSessionRepository(engine=chat_engine, admit=no_admit)
    events = CodeMinionsEventRepository(engine=chat_engine)
    session = sessions.insert_session(
        user_id="u-1", task="t", configuration={}, assistant_id="a-1", conversation_id="chat-1"
    )
    with Session(chat_engine) as db:
        db.add(
            Conversation(
                id="chat-1",
                conversation_id="chat-1",
                user_id="u-1",
                initial_assistant_id="a-1",
                assistant_ids=[],
                conversation_name="n",
            )
        )
        db.commit()
    _Feed(events, session.id)(("user.message", {"text": "hi"}), ("agent.turn_end", {}))
    writer = HistoryPairWriter(events, sessions.get, NoConversationLock(), engine=chat_engine)
    writer.write(session.id)
    assert _history_len(chat_engine) == 2
    with Session(chat_engine) as db:  # a whole-history write drops the pair
        row = db.get(Conversation, "chat-1")
        row.history = []
        db.add(row)
        db.commit()
    sweep = HistoryPairSweep(HistoryPairRepair(writer, events=events))

    await _reconciler(sessions, fake_runtime, fake_host, sweep).run_pass()

    assert _history_len(chat_engine) == 2
    await _reconciler(sessions, fake_runtime, fake_host, sweep).run_pass()
    assert _history_len(chat_engine) == 2  # a second pass adds nothing


def _chat_row(engine, chat_id: str, **values) -> None:
    with Session(engine) as db:
        db.add(
            Conversation(
                id=chat_id,
                conversation_id=chat_id,
                user_id=values.get("user_id", "u-1"),
                initial_assistant_id=values.get("assistant_id", "a-1"),
                assistant_ids=[],
                conversation_name="n",
                finished_at=values.get("finished_at"),
            )
        )
        db.commit()


async def test_a_chat_the_writer_refuses_is_not_named_missing(chat_engine):
    """A finished chat, or one that is not the session owner's chat of its assistant, takes no pair: naming it would
    re-read it under ``FOR UPDATE`` on every pass for nothing."""
    _chat_row(chat_engine, "open")
    _chat_row(chat_engine, "finished", finished_at=datetime(2026, 1, 2))
    _chat_row(chat_engine, "foreign", user_id="u-2")
    _chat_row(chat_engine, "other-assistant", assistant_id="a-2")
    sessions = CodeMinionsSessionRepository(engine=chat_engine, admit=no_admit)
    events = CodeMinionsEventRepository(engine=chat_engine)
    candidates = []
    for chat in ("open", "finished", "foreign", "other-assistant"):
        session = sessions.insert_session(
            user_id="u-1", task="t", configuration={}, assistant_id="a-1", conversation_id=chat
        )
        _Feed(events, session.id)(("user.message", {"text": "hi"}))  # an input with no pair in any of the chats
        candidates.append(SweepCandidate(session.id, chat, BASE, 2, 1, "u-1", "a-1"))
    writer = HistoryPairWriter(events, sessions.get, NoConversationLock(), engine=chat_engine)
    repair = HistoryPairRepair(writer, events=events)

    assert repair.missing(candidates) == [candidates[0].session_id]


def _minion_chat(chat_engine, *messages: str):
    """A session of chat-1 whose inputs are ``messages`` (a turn end after each), with every pair written."""
    sessions = CodeMinionsSessionRepository(engine=chat_engine, admit=no_admit)
    events = CodeMinionsEventRepository(engine=chat_engine)
    session = sessions.insert_session(
        user_id="u-1", task="t", configuration={}, assistant_id="a-1", conversation_id="chat-1"
    )
    _chat_row(chat_engine, "chat-1")
    feed = _Feed(events, session.id)
    for message in messages:
        feed(("user.message", {"text": message}), ("agent.turn_end", {}))
    writer = HistoryPairWriter(events, sessions.get, NoConversationLock(), engine=chat_engine)
    writer.write(session.id)
    candidates = [c for c in sessions.sweep_candidates(10, None) if c.session_id == session.id]
    return session, events, writer, candidates


def _keep(chat_engine, keep, tombstones=()) -> None:
    with Session(chat_engine) as db:
        row = db.get(Conversation, "chat-1")
        row.history = [message for message in row.history if keep(message)]
        row.history_tombstones = list(tombstones)
        db.add(row)
        db.commit()


async def test_a_deleted_pair_is_not_named_missing_and_a_dropped_one_is(chat_engine):
    session, events, writer, candidates = _minion_chat(chat_engine, "one", "two")
    first, second = writer.present_inputs(session.id)
    gone = input_ref(session.id, first)
    repair = HistoryPairRepair(writer, events=events)

    _keep(chat_engine, lambda m: m.history_ref.ref != gone, [{"kind": CODEMINION_REF_KIND, "ref": gone}])
    assert repair.missing(candidates) == []

    _keep(chat_engine, lambda m: m.role == "User", [{"kind": CODEMINION_REF_KIND, "ref": gone}])  # half a pair
    assert repair.missing(candidates) == [session.id]
    repair.repair_one(session.id)
    with Session(chat_engine) as db:
        refs = [(m.role, m.history_ref.ref) for m in db.get(Conversation, "chat-1").history]
    assert refs == [("User", input_ref(session.id, second)), ("Assistant", input_ref(session.id, second))]


async def test_naming_the_missing_sessions_of_a_page_costs_two_queries(chat_engine):
    session, events, writer, candidates = _minion_chat(chat_engine, "one", "two", "three")
    seen: list[str] = []

    def record(conn, cursor, statement, *args) -> None:
        if statement not in ("BEGIN", "COMMIT", "ROLLBACK"):  # the SQLite harness's explicit transactions
            seen.append(statement)

    event.listen(chat_engine, "before_cursor_execute", record)
    try:
        assert HistoryPairRepair(writer, events=events).missing(candidates) == []
    finally:
        event.remove(chat_engine, "before_cursor_execute", record)

    assert len(seen) == 2


# --- a turn end that failed is re-run by the next pass, once -----------------------------------------------------


class _Settle:
    """The turn-end cost settlement: fails its first ``failures`` calls, counts the ones that settled."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.settled = 0

    def __call__(self, _conversation) -> None:
        if self.failures:
            self.failures -= 1
            raise RuntimeError("ledger down")
        self.settled += 1


async def test_a_turn_end_that_failed_is_sent_by_the_next_pass_and_settled_once(chat_engine, fake_runtime, fake_host):
    sessions = CodeMinionsSessionRepository(engine=chat_engine, admit=no_admit)
    events = CodeMinionsEventRepository(engine=chat_engine)
    session = sessions.insert_session(
        user_id="u-1", task="t", configuration={}, assistant_id="a-1", conversation_id="chat-1"
    )
    _chat_row(chat_engine, "chat-1")
    _Feed(events, session.id)(("user.message", {"text": "hi"}), ("agent.turn_end", {}))
    writer = HistoryPairWriter(events, sessions.get, NoConversationLock(), engine=chat_engine)
    settle = _Settle(failures=1)
    step = TurnEndStep(
        events,
        sessions.get,
        NoConversationLock(),
        users=lambda user_id: User(id=user_id, username="user", name="user"),
        assistants=lambda assistant_id: SimpleNamespace(id=assistant_id, project="proj", llm_model_type="gpt-x"),
        settle=settle,
        engine=chat_engine,
    )
    sweep = HistoryPairSweep(HistoryPairRepair(writer, events=events, turn_end=step))
    [boundary] = events.finished_turns(session.id)

    with patch(f"{_SERVICE}.ConversationMonitoringService.send_conversation_metric") as metric:
        writer.write(session.id)
        with pytest.raises(RuntimeError):  # the commit-time run fails: no done marker
            step.handle(session.id, boundary)
        await _reconciler(sessions, fake_runtime, fake_host, sweep).run_pass()
        await _reconciler(sessions, fake_runtime, fake_host, sweep).run_pass()

    assert settle.settled == 1
    metric.assert_called_once()
    assert CodeMinionsTurnEndRepository(chat_engine).done_turns(session.id) == {0}
    assert HistoryPairRepair(writer, events=events, turn_end=step).missing(sessions.sweep_candidates(10, None)) == []


# --- AC8: a turn id a whole-history write dropped is recorded again on the entry holding its turn end -------------


def _turn_end_chat(
    chat_engine: Engine, *turn_ends: dict[str, Any]
) -> tuple[CodeMinionsSession, CodeMinionsEventRepository, HistoryPairRepair, list[SweepCandidate]]:
    """A session of chat-1 with one input per payload in ``turn_ends`` (its ``agent.turn_end`` after it), every pair
    written and every turn end marked done, but no turn id on any entry (as after a whole-history write)."""
    sessions = CodeMinionsSessionRepository(engine=chat_engine, admit=no_admit)
    events = CodeMinionsEventRepository(engine=chat_engine)
    session = sessions.insert_session(
        user_id="u-1", task="t", configuration={}, assistant_id="a-1", conversation_id="chat-1"
    )
    _chat_row(chat_engine, "chat-1")
    feed = _Feed(events, session.id)
    for payload in turn_ends:
        feed(("user.message", {"text": "hi"}), ("agent.turn_end", payload))
    writer = HistoryPairWriter(events, sessions.get, NoConversationLock(), engine=chat_engine)
    writer.write(session.id)
    done = CodeMinionsTurnEndRepository(chat_engine)
    for index in range(len(turn_ends)):
        done.mark(session.id, index)
    step = TurnEndStep(
        events,
        sessions.get,
        NoConversationLock(),
        users=lambda user_id: User(id=user_id, username="user", name="user"),
        assistants=lambda assistant_id: SimpleNamespace(id=assistant_id, project="proj", llm_model_type="gpt-x"),
        settle=_Settle(failures=0),
        engine=chat_engine,
    )
    candidates = [c for c in sessions.sweep_candidates(10, None) if c.session_id == session.id]
    return session, events, HistoryPairRepair(writer, events=events, turn_end=step), candidates


def _assistant_turn_ids(chat_engine) -> dict[str, list[str] | None]:
    with Session(chat_engine) as db:
        history = db.get(Conversation, "chat-1").history
    return {m.history_ref.ref: m.turn_ids for m in history if m.role == "Assistant"}


async def test_a_dropped_turn_id_is_named_and_recorded_again_on_the_entry_holding_its_turn_end(chat_engine):
    session, events, repair, candidates = _turn_end_chat(chat_engine, {"input_message_id": "m-1"}, {})
    first, second = (b.ordinal for b in events.finished_turns(session.id))
    turn_id = events.finished_turns(session.id)[0].turn_id
    holding = input_ref(session.id, first - 1)

    assert repair.missing(candidates) == [session.id]  # its turn end is done, yet its id is in no entry
    repair.repair_one(session.id)

    assert _assistant_turn_ids(chat_engine) == {holding: [turn_id], input_ref(session.id, second - 1): None}
    assert repair.missing(candidates) == []
    repair.repair_one(session.id)  # idempotent
    assert _assistant_turn_ids(chat_engine)[holding] == [turn_id]


async def test_a_turn_end_naming_no_input_is_not_considered(chat_engine):
    _, _, repair, candidates = _turn_end_chat(chat_engine, {})

    assert repair.missing(candidates) == []


async def test_a_tombstoned_holding_entry_is_not_named(chat_engine):
    session, events, repair, candidates = _turn_end_chat(chat_engine, {"input_message_id": "m-1"})
    gone = input_ref(session.id, events.finished_turns(session.id)[0].ordinal - 1)

    _keep(chat_engine, lambda m: m.history_ref.ref != gone, [{"kind": CODEMINION_REF_KIND, "ref": gone}])

    assert repair.missing(candidates) == []


async def test_a_turn_id_in_a_refused_chat_is_not_named(chat_engine):
    _, _, repair, candidates = _turn_end_chat(chat_engine, {"input_message_id": "m-1"})
    with Session(chat_engine) as db:
        row = db.get(Conversation, "chat-1")
        row.finished_at = datetime(2026, 1, 2)
        db.add(row)
        db.commit()

    assert repair.missing(candidates) == []


async def test_a_turn_id_held_by_a_live_entry_is_not_named(chat_engine):
    session, events, repair, candidates = _turn_end_chat(chat_engine, {"input_message_id": "m-1"})
    repair.repair_one(session.id)

    assert repair.missing(candidates) == []
