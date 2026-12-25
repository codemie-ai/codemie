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

"""The post-commit pair writer: each committed user input of a CodeMinion session adds its User + Assistant reference
pair to the session's chat (AC1, AC23), idempotent on the input's reference and never re-adding a tombstoned one; and
the turn-end step that bills a turn on the entry holding its boundary. Real repositories and the real
``Conversation`` row on a SQLite engine."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import delete
from sqlmodel import Session, SQLModel, select

from codemie.core.constants import ChatRole
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.repository.codeminions_turn_end_repository import CodeMinionsTurnEndRepository
from codemie.repository.codeminions_turn_boundaries import Boundary
from codemie.rest_api.models.base import ConversationStatus
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    CodeMinionsTurnEnd,
)
from codemie.rest_api.models.conversation import Conversation, ConversationMetrics, GeneratedMessage, HistoryRef
from codemie.rest_api.security.user import User
from codemie.service.codeminions_chat import wake
from codemie.service.codeminions_chat.codeminion_turn_materializer import CODEMINION_REF_KIND, input_ref
from codemie.service.codeminions_chat.conversation_lock import NoConversationLock
from codemie.service.codeminions_chat.history_pairs import HistoryPairWriter, PairOutcome, PairScheduler
from codemie.service.codeminions_chat.turn_end import TurnEndOutcome, TurnEndStep
from codemie.service.spend.ledger import CopyMark, RequestCost
from codemie.service.spend.spend_service import MarkRead
from tests.codemie.service.codeminions_chat.store_support import TABLES as CHAT_TABLES
from tests.codemie.service.codeminions_chat.store_support import json_serializer
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.service.codeminions._support.admission import no_admit

_USER = "u-1"
_ASSISTANT = "a-1"
_CHAT = "chat-1"
_REFERENCE_KEYS = {"role", "history_index", "date", "request_id", "history_ref"}
_SERVICE = "codemie.service.conversation_service"

EVENT_TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
    CodeMinionsTurnEnd.__table__,
    CodeMinionsOutboxMessage.__table__,  # the turn-end step reads the turn pairing
]


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    engine.dialect._json_serializer = json_serializer
    SQLModel.metadata.create_all(engine, tables=[*CHAT_TABLES, *EVENT_TABLES])
    with patch("codemie.clients.postgres.PostgresClient.get_engine", return_value=engine):
        yield engine
    engine.dispose()


class _Feed:
    """Stores host events of one session, one ``store_events`` batch per call, with increasing seqs."""

    def __init__(self, repo: CodeMinionsEventRepository, session_id: str) -> None:
        self._repo = repo
        self._session_id = session_id
        self._seq = 0
        assert repo.open_generation(session_id, 0, "st-1", 0) is True

    def __call__(self, *events: tuple[str, dict | None]) -> None:
        batch = []
        for kind, payload in events:
            self._seq += 1
            batch.append(
                {"seq": self._seq, "time": "2026-12-01T00:00:01Z", "kind": kind, "source": "agent", "payload": payload}
            )
        self._repo.store_events(self._session_id, 1, batch)


def _chat(engine, **overrides: Any) -> None:
    values = {
        "id": _CHAT,
        "conversation_id": _CHAT,
        "user_id": _USER,
        "initial_assistant_id": _ASSISTANT,
        "assistant_ids": [],
        "conversation_name": "fix the bug",
    }
    values.update(overrides)
    with Session(engine) as db:
        db.add(Conversation(**values))
        db.commit()


def _stored(engine) -> list[dict[str, Any]]:
    with Session(engine) as db:
        row = db.get(Conversation, _CHAT)
        return [message.model_dump_for_storage(mode="json", exclude_none=True) for message in row.history]


def _row(engine) -> Conversation:
    with Session(engine) as db:
        return db.get(Conversation, _CHAT)


def _ref(session_id: str, ordinal: int) -> dict[str, str]:
    return {"kind": CODEMINION_REF_KIND, "ref": input_ref(session_id, ordinal)}


def _inputs(writer: HistoryPairWriter, session_id: str) -> list[int]:
    return writer.present_inputs(session_id)


def _shape(engine) -> list[tuple[str, int, str]]:
    """``(role, history_index, ref)`` of each stored entry; an ordinary entry's ref is ""."""
    return [(m["role"], m["history_index"], (m.get("history_ref") or {}).get("ref", "")) for m in _stored(engine)]


@pytest.fixture
def world(engine):
    sessions = CodeMinionsSessionRepository(engine=engine, admit=no_admit)
    events = CodeMinionsEventRepository(engine=engine)
    session = sessions.insert_session(
        user_id=_USER, task="fix the bug", configuration={}, assistant_id=_ASSISTANT, conversation_id=_CHAT
    )
    writer = HistoryPairWriter(events, sessions.get, NoConversationLock(), engine=engine)
    yield session, _Feed(events, session.id), writer, sessions
    with Session(engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == session.id))
        db.commit()


def test_a_user_message_adds_a_reference_pair(engine, world):
    session, feed, writer, _ = world
    _chat(engine)
    feed(("user.message", {"text": "hello"}))

    assert writer.write(session.id) is PairOutcome.WRITTEN

    stored = _stored(engine)
    [ordinal] = _inputs(writer, session.id)
    ref = _ref(session.id, ordinal)
    assert [(m["role"], m["history_index"], m["history_ref"]) for m in stored] == [
        (ChatRole.USER.value, 0, ref),
        (ChatRole.ASSISTANT.value, 0, ref),
    ]
    user, assistant = stored
    assert user["message"] == "hello"
    assert "request_id" not in assistant  # the turn-end step bills the entry that holds the boundary
    with Session(engine) as db:
        stored_at = db.exec(select(CodeMinionsSessionEvent.stored_at)).first()
    dates = {datetime.fromisoformat(m["date"]) for m in stored}
    assert dates == {stored_at.replace(tzinfo=timezone.utc)}  # aware UTC, as every history date
    assert set(user) <= _REFERENCE_KEYS | {"message"}
    assert set(assistant) <= _REFERENCE_KEYS  # no answer, thoughts or usage: no full turn


def test_a_rerun_adds_nothing(engine, world):
    session, feed, writer, _ = world
    _chat(engine)
    feed(("user.message", {"text": "hello"}))
    writer.write(session.id)
    before = _stored(engine)

    again = HistoryPairWriter(writer._events, writer._sessions, NoConversationLock(), engine=engine)
    assert again.write(session.id) is PairOutcome.ALREADY_WRITTEN
    assert _stored(engine) == before


def test_each_input_gets_its_own_pair_at_the_next_index(engine, world):
    session, feed, writer, _ = world
    _chat(engine)
    feed(("user.message", {"text": "hello"}), ("agent.update", {}), ("agent.turn_end", {}))
    writer.write(session.id)

    assert writer.write(session.id) is PairOutcome.UNCHANGED  # a boundary is not an input
    assert len(_stored(engine)) == 2

    feed(("user.message", {"text": "go on"}))
    assert writer.write(session.id) is PairOutcome.WRITTEN

    first, second = _inputs(writer, session.id)
    assert _shape(engine) == [
        (ChatRole.USER.value, 0, input_ref(session.id, first)),
        (ChatRole.ASSISTANT.value, 0, input_ref(session.id, first)),
        (ChatRole.USER.value, 1, input_ref(session.id, second)),
        (ChatRole.ASSISTANT.value, 1, input_ref(session.id, second)),
    ]
    assert _stored(engine)[2]["message"] == "go on"
    assert all("request_id" not in m for m in _stored(engine))


def test_a_message_sent_mid_turn_gets_its_own_pair(engine, world):
    session, feed, writer, _ = world
    _chat(engine)
    feed(("user.message", {"text": "hello"}), ("agent.update", {}), ("user.message", {"text": "and this"}))

    assert writer.write(session.id) is PairOutcome.WRITTEN

    assert [m["history_index"] for m in _stored(engine)] == [0, 0, 1, 1]
    assert [m.get("message") for m in _stored(engine) if m["role"] == ChatRole.USER.value] == ["hello", "and this"]


def test_missing_pairs_are_appended_in_input_order(engine, world):
    session, feed, writer, _ = world
    _chat(engine)
    feed(("user.message", {"text": "one"}), ("agent.turn_end", {}), ("user.message", {"text": "two"}))
    feed(("agent.turn_end", {}), ("user.answer", {"answer": "three"}))

    writer.write(session.id)

    assert [(m["history_index"], m.get("message")) for m in _stored(engine) if m["role"] == ChatRole.USER.value] == [
        (0, "one"),
        (1, "two"),
        (2, "three"),
    ]


def test_a_stop_right_after_a_turn_end_opens_no_turn(engine, world):
    session, feed, writer, _ = world
    _chat(engine)
    feed(("user.message", {"text": "hello"}), ("agent.turn_end", {}), ("session.stopped", {}))

    writer.write(session.id)

    assert [m["history_index"] for m in _stored(engine)] == [0, 0]


def test_a_turn_opened_by_an_answer_takes_the_answer_text(engine, world):
    session, feed, writer, _ = world
    _chat(engine)
    feed(("user.message", {"text": "hello"}), ("agent.turn_end", {}), ("user.answer", {"answer": "yes"}))

    writer.write(session.id)

    assert [m.get("message") for m in _stored(engine) if m["role"] == ChatRole.USER.value] == ["hello", "yes"]


def test_agent_work_after_a_turn_end_adds_no_pair(engine, world):
    session, feed, writer, _ = world
    _chat(engine)
    feed(("user.message", {"text": "hello"}), ("agent.turn_end", {}), ("agent.update", {}))

    writer.write(session.id)

    assert [m["history_index"] for m in _stored(engine)] == [0, 0]


def test_a_session_with_no_input_gets_its_virtual_pair_once_it_opens(engine, world):
    session, feed, writer, _ = world
    _chat(engine)
    feed(("setup.done", {}))

    assert writer.present_inputs(session.id) == []
    assert writer.write(session.id) is PairOutcome.NO_TURN

    feed(("agent.update", {}))
    assert writer.write(session.id) is PairOutcome.WRITTEN

    assert _shape(engine) == [
        (ChatRole.USER.value, 0, input_ref(session.id, 0)),
        (ChatRole.ASSISTANT.value, 0, input_ref(session.id, 0)),
    ]
    assert _stored(engine)[0]["message"] == "fix the bug"  # the task


def test_a_tombstoned_input_is_never_put_back(engine, world):
    session, feed, writer, _ = world
    feed(("user.message", {"text": "hello"}))
    [ordinal] = _inputs(writer, session.id)
    _chat(engine, history_tombstones=[_ref(session.id, ordinal)])

    assert writer.write(session.id) is PairOutcome.ALREADY_WRITTEN
    assert _stored(engine) == []

    feed(("agent.turn_end", {}), ("user.message", {"text": "again"}))
    assert writer.write(session.id) is PairOutcome.WRITTEN

    second = _inputs(writer, session.id)[1]
    assert _shape(engine) == [
        (ChatRole.USER.value, 0, input_ref(session.id, second)),
        (ChatRole.ASSISTANT.value, 0, input_ref(session.id, second)),
    ]


def test_a_new_pair_goes_after_an_ordinary_exchange(engine, world):
    session, feed, writer, _ = world
    date = datetime(2026, 12, 1, tzinfo=timezone.utc)
    ordinary = [
        GeneratedMessage(role=ChatRole.USER, message="plain", history_index=4, date=date),
        GeneratedMessage(role=ChatRole.ASSISTANT, message="reply", history_index=4, date=date),
    ]
    _chat(engine, history=ordinary)
    feed(("user.message", {"text": "hello"}))

    writer.write(session.id)

    [ordinal] = _inputs(writer, session.id)
    assert _shape(engine) == [
        (ChatRole.USER.value, 4, ""),
        (ChatRole.ASSISTANT.value, 4, ""),
        (ChatRole.USER.value, 5, input_ref(session.id, ordinal)),
        (ChatRole.ASSISTANT.value, 5, input_ref(session.id, ordinal)),
    ]


def test_only_the_missing_role_is_appended_at_the_held_index(engine, world):
    session, feed, writer, _ = world
    feed(("user.message", {"text": "hello"}))
    [ordinal] = _inputs(writer, session.id)
    ref = HistoryRef(kind=CODEMINION_REF_KIND, ref=input_ref(session.id, ordinal))
    kept = GeneratedMessage(
        role=ChatRole.USER, message="kept", history_index=3, date=datetime(2026, 12, 1), history_ref=ref
    )
    _chat(engine, history=[kept])

    assert writer.write(session.id) is PairOutcome.WRITTEN

    stored = _stored(engine)
    assert [(m["role"], m["history_index"], m.get("message")) for m in stored] == [
        (ChatRole.USER.value, 3, "kept"),
        (ChatRole.ASSISTANT.value, 3, None),
    ]


def test_the_first_input_names_an_unnamed_chat(engine, world):
    session, feed, writer, _ = world
    _chat(engine, conversation_name=None)
    feed(("user.message", {"text": "x" * 80}))

    writer.write(session.id)

    assert _row(engine).conversation_name == "x" * 50 + "..."


def test_a_named_chat_keeps_its_name(engine, world):
    session, feed, writer, _ = world
    _chat(engine, conversation_name="mine")
    feed(("user.message", {"text": "hello"}))

    writer.write(session.id)

    assert _row(engine).conversation_name == "mine"


def test_the_chat_lists_the_session_assistant(engine, world):
    session, feed, writer, _ = world
    _chat(engine, assistant_ids=["other"])
    feed(("user.message", {"text": "hello"}))

    writer.write(session.id)

    assert _row(engine).assistant_ids == [_ASSISTANT, "other"]


def test_a_finished_chat_gets_no_pair(engine, world):
    session, feed, writer, _ = world
    _chat(engine, finished_at=datetime(2026, 12, 1))
    feed(("user.message", {"text": "hello"}))

    assert writer.write(session.id) is PairOutcome.FINISHED
    assert _stored(engine) == []


def test_another_owners_chat_gets_no_pair(engine, world):
    session, feed, writer, _ = world
    _chat(engine, user_id="someone-else")
    feed(("user.message", {"text": "hello"}))

    assert writer.write(session.id) is PairOutcome.NOT_OWNER
    assert _stored(engine) == []


def test_a_missing_chat_is_skipped(engine, world):
    session, feed, writer, _ = world
    feed(("user.message", {"text": "hello"}))

    assert writer.write(session.id) is PairOutcome.NO_CHAT


class _HeldLock:
    @contextmanager
    def acquire(self, conversation_id: str):
        yield False


def test_a_lock_held_elsewhere_writes_nothing(engine, world):
    session, feed, writer, sessions = world
    _chat(engine)
    feed(("user.message", {"text": "hello"}))
    held = HistoryPairWriter(writer._events, sessions.get, _HeldLock(), engine=engine)

    assert held.write(session.id) is PairOutcome.HELD_ELSEWHERE
    assert _stored(engine) == []


# --- the post-commit schedule --------------------------------------------------------------------------------------


class _Recorder:
    def __init__(self, outcomes: list[Any] | None = None) -> None:
        self.calls: list[str] = []
        self._outcomes = list(outcomes or [])

    def write(self, session_id: str) -> PairOutcome:
        self.calls.append(session_id)
        outcome = self._outcomes.pop(0) if self._outcomes else PairOutcome.WRITTEN
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.mark.asyncio
async def test_the_schedule_retries_a_lock_held_elsewhere():
    writer = _Recorder([PairOutcome.HELD_ELSEWHERE, PairOutcome.WRITTEN])
    schedule = PairScheduler(writer, retry_delay=0)

    schedule({"s-1"})
    await schedule.idle()

    assert writer.calls == ["s-1", "s-1"]


@pytest.mark.asyncio
async def test_a_failing_write_is_logged_and_never_raised():
    writer = _Recorder([RuntimeError("boom")])
    schedule = PairScheduler(writer, retry_delay=0)

    with patch("codemie.service.codeminions_chat.history_pairs.logger") as log:
        schedule({"s-1"})
        await schedule.idle()

    assert writer.calls == ["s-1"]
    assert "RuntimeError" in log.warning.call_args.args[0]
    assert "boom" not in log.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_a_commit_during_a_write_runs_the_session_once_more():
    started, release = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    calls: list[str] = []

    class _Slow:
        def write(self, session_id: str) -> PairOutcome:
            calls.append(session_id)
            if len(calls) == 1:
                loop.call_soon_threadsafe(started.set)
                asyncio.run_coroutine_threadsafe(release.wait(), loop).result()
            return PairOutcome.WRITTEN

    schedule = PairScheduler(_Slow(), retry_delay=0)
    schedule({"s-1"})
    await started.wait()
    schedule({"s-1"})
    schedule({"s-1"})
    release.set()
    await schedule.idle()

    assert calls == ["s-1", "s-1"]


@pytest.mark.asyncio
async def test_an_event_commit_schedules_the_pair_writer(engine, world):
    session, feed, writer, _ = world
    _chat(engine)
    schedule = PairScheduler(writer, retry_delay=0)
    wake.install_pairs(schedule, asyncio.get_running_loop())
    try:
        await asyncio.to_thread(feed, ("user.message", {"text": "hello"}))
        for _ in range(100):
            await asyncio.sleep(0.01)
            await schedule.idle()
            if _stored(engine):
                break
    finally:
        wake.uninstall_pairs(schedule)

    assert [m["history_index"] for m in _stored(engine)] == [0, 0]


def test_the_commit_hook_never_raises_when_the_pairs_loop_is_closed(engine, world):
    session, feed, writer, _ = world
    loop = asyncio.new_event_loop()
    loop.close()
    wake.install_pairs(PairScheduler(writer), loop)
    try:
        feed(("user.message", {"text": "hello"}))
    finally:
        wake.uninstall_pairs()


# --- the turn-end step (AC23) --------------------------------------------------------------------------------------


@dataclass
class _Sent:
    conversation: MagicMock
    routing: MagicMock
    headroom: MagicMock
    files: MagicMock


@pytest.fixture
def sent():
    """The monitoring sends and the workspace lookup the turn-end step reaches through the conversation service; the
    ledger has no row for any turn."""
    workspace = MagicMock()
    workspace.turn_artifact_tokens.return_value = []
    spend = MagicMock()
    spend.copied_through = AsyncMock(return_value=MarkRead(state="absent"))
    with (
        patch(f"{_SERVICE}.ConversationMonitoringService.send_conversation_metric") as conversation,
        patch(f"{_SERVICE}.RoutingMonitoringService.send_routing_metric") as routing,
        patch(f"{_SERVICE}.HeadroomMonitoringService.send_compaction_metric") as headroom,
        patch(f"{_SERVICE}.AgentWorkspaceService", return_value=workspace),
        patch(f"{_SERVICE}.spend_service", spend),
    ):
        yield _Sent(conversation, routing, headroom, workspace.turn_artifact_tokens)


def _step(engine, world, lock=None) -> TurnEndStep:
    _, _, writer, sessions = world
    return TurnEndStep(
        writer._events,
        sessions.get,
        lock or NoConversationLock(),
        users=lambda user_id: User(id=user_id, username="user", name="user"),
        assistants=lambda assistant_id: SimpleNamespace(id=assistant_id, project="proj", llm_model_type="gpt-x"),
        engine=engine,
    )


def _one_turn(engine, world) -> Boundary:
    """Turn 0 with its pair written and its boundary stored."""
    session, feed, writer, _ = world
    _chat(engine)
    feed(("user.message", {"text": "hello"}))
    writer.write(session.id)
    feed(("agent.update", {}), ("agent.turn_end", {}))
    [boundary] = writer._events.finished_turns(session.id)
    return boundary


def test_turn_end_sends_the_conversation_metrics(engine, world, sent):
    session, *_ = world
    boundary = _one_turn(engine, world)

    assert _step(engine, world).handle(session.id, boundary) is TurnEndOutcome.SENT

    sent.conversation.assert_called_once()
    args, kwargs = sent.conversation.call_args
    assert args[0].id == _USER and args[1].id == _ASSISTANT
    assert args[4:7] == (_CHAT, "gpt-x", ConversationStatus.SUCCESS)
    assert kwargs["request_id"] == boundary.turn_id
    assert args[2].money_spent_pending is True  # the ledger fills the turn by its id
    sent.headroom.assert_called_once()
    assert sent.headroom.call_args.kwargs["request_id"] == boundary.turn_id
    sent.routing.assert_not_called()  # a minion turn carries no routing


def test_turn_end_upserts_the_conversation_metrics_row(engine, world, sent):
    session, *_ = world
    boundary = _one_turn(engine, world)

    _step(engine, world).handle(session.id, boundary)

    with Session(engine) as db:
        [row] = db.exec(select(ConversationMetrics)).all()
    assert (row.conversation_id, row.user_id) == (_CHAT, _USER)
    assert row.number_of_messages == 2
    assert row.money_spent_pending is True


def test_turn_end_records_the_turn_id_and_file_names_on_the_assistant_reference(engine, world, sent):
    session, *_ = world
    boundary = _one_turn(engine, world)
    sent.files.return_value = ["tok-1"]

    _step(engine, world).handle(session.id, boundary)

    sent.files.assert_called_once_with(_CHAT, _USER, boundary.turn_id)
    user, assistant = _stored(engine)
    assert (assistant["request_id"], assistant["file_names"]) == (boundary.turn_id, ["tok-1"])
    assert assistant["turn_ids"] == [boundary.turn_id]
    assert set(assistant) <= _REFERENCE_KEYS | {"file_names", "turn_ids"}
    assert "turn_models" not in assistant  # the model goes to the metrics only (AR-9)
    assert "file_names" not in user and "request_id" not in user


def test_a_turn_without_generated_files_records_only_its_id(engine, world, sent):
    session, *_ = world
    boundary = _one_turn(engine, world)

    _step(engine, world).handle(session.id, boundary)

    user, assistant = _stored(engine)
    assert assistant["request_id"] == boundary.turn_id
    assert "file_names" not in assistant


def test_a_turn_spanning_two_inputs_is_billed_on_the_entry_holding_its_boundary(engine, world, sent):
    session, feed, writer, _ = world
    _chat(engine)
    feed(("user.message", {"text": "hello"}), ("agent.update", {}), ("user.message", {"text": "and this"}))
    writer.write(session.id)
    feed(("agent.turn_end", {}))
    [boundary] = writer._events.finished_turns(session.id)

    _step(engine, world).handle(session.id, boundary)

    assert [m.get("request_id") for m in _stored(engine)] == [None, None, None, boundary.turn_id]


def test_a_rerun_of_a_turn_end_sends_nothing(engine, world, sent):
    session, *_ = world
    boundary = _one_turn(engine, world)
    step = _step(engine, world)
    step.handle(session.id, boundary)

    assert step.handle(session.id, boundary) is TurnEndOutcome.ALREADY_SENT
    sent.conversation.assert_called_once()


def test_a_turn_end_another_process_sent_is_not_sent_again(engine, world, sent):
    session, *_ = world
    boundary = _one_turn(engine, world)
    _step(engine, world).handle(session.id, boundary)

    assert _step(engine, world).handle(session.id, boundary) is TurnEndOutcome.ALREADY_SENT  # a fresh process
    sent.conversation.assert_called_once()


def test_a_failed_turn_end_leaves_no_done_marker_and_a_rerun_sends_it(engine, world, sent):
    session, *_ = world
    boundary = _one_turn(engine, world)
    sent.conversation.side_effect = [RuntimeError("monitoring down"), None]
    markers = CodeMinionsTurnEndRepository(engine)

    with pytest.raises(RuntimeError):
        _step(engine, world).handle(session.id, boundary)
    assert markers.done_turns(session.id) == set()

    assert _step(engine, world).handle(session.id, boundary) is TurnEndOutcome.SENT
    assert markers.done_turns(session.id) == {0}


def test_a_turn_end_held_elsewhere_leaves_no_done_marker(engine, world, sent):
    session, *_ = world
    boundary = _one_turn(engine, world)

    assert _step(engine, world, lock=_HeldLock()).handle(session.id, boundary) is TurnEndOutcome.HELD_ELSEWHERE
    assert CodeMinionsTurnEndRepository(engine).done_turns(session.id) == set()


def test_a_finished_chat_sends_no_turn_end_metrics(engine, world, sent):
    session, feed, *_ = world
    _chat(engine, finished_at=datetime(2026, 12, 1))
    feed(("user.message", {"text": "hello"}), ("agent.turn_end", {}))
    [boundary] = CodeMinionsEventRepository(engine=engine).finished_turns(session.id)

    assert _step(engine, world).handle(session.id, boundary) is TurnEndOutcome.FINISHED
    sent.conversation.assert_not_called()
    assert CodeMinionsTurnEndRepository(engine).done_turns(session.id) == {0}  # nothing to report: done


def test_a_turn_end_keeps_a_settled_reference_turn_settled(engine, world, sent):
    session, feed, writer, _ = world
    first = _one_turn(engine, world)
    feed(("user.message", {"text": "go on"}))
    writer.write(session.id)
    feed(("agent.turn_end", {}))
    second = writer._events.finished_turns(session.id)[1]
    future = datetime.now(timezone.utc) + timedelta(days=1)
    answers = {first.turn_id: RequestCost.settled(Decimal("0.5")), second.turn_id: RequestCost.pending()}
    ledger = MagicMock()
    ledger.cost_for_request = AsyncMock(side_effect=lambda *, request_id: answers[request_id])
    step = _step(engine, world)

    with patch("codemie.service.spend.hydration.spend_service", ledger):
        sent_spend = patch(
            f"{_SERVICE}.spend_service.copied_through",
            AsyncMock(return_value=MarkRead(state="present", mark=CopyMark(updated_at=future, watermark=future))),
        )
        with sent_spend:
            step.handle(session.id, first)
            step.handle(session.id, second)

    with Session(engine) as db:
        [row] = db.exec(select(ConversationMetrics)).all()
    assert row.total_money_spent == pytest.approx(0.5)  # the settled turn 0 is not regressed by turn 1's upsert
    assert row.money_spent_pending is True  # turn 1 is still coming
    assert all("money_spent" not in message for message in _stored(engine))  # settled into the row only


@pytest.mark.asyncio
async def test_a_boundary_commit_hands_its_turn_end_to_the_schedule(engine, world):
    session, feed, *_ = world
    calls: list[tuple[Any, ...]] = []
    schedule = lambda *args: calls.append(args)  # noqa: E731 - a recording schedule
    wake.install_pairs(schedule, asyncio.get_running_loop())
    try:
        await asyncio.to_thread(feed, ("user.message", {"text": "hello"}))
        await asyncio.to_thread(feed, ("agent.update", {}), ("agent.turn_end", {}))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if len(calls) == 2:
                break
    finally:
        wake.uninstall_pairs(schedule)

    [boundary] = CodeMinionsEventRepository(engine=engine).finished_turns(session.id)
    assert calls == [({session.id},), ({session.id}, {session.id: [boundary]})]


@pytest.mark.asyncio
async def test_the_schedule_runs_a_turn_end_after_the_pair_write():
    order: list[str] = []
    boundary = Boundary(3, "agent.turn_end", "turn-0")

    class _Writer:
        def write(self, session_id: str) -> PairOutcome:
            order.append("pair")
            return PairOutcome.WRITTEN

    class _TurnEnd:
        def handle(self, session_id: str, ended: Boundary) -> TurnEndOutcome:
            order.append(f"end:{ended.turn_id}")
            return TurnEndOutcome.SENT

    schedule = PairScheduler(_Writer(), turn_end=_TurnEnd(), retry_delay=0)
    schedule({"s-1"}, {"s-1": [boundary]})
    await schedule.idle()

    assert order == ["pair", "end:turn-0"]


@pytest.mark.asyncio
async def test_a_failing_turn_end_is_logged_and_never_raised():
    class _Failing:
        def handle(self, session_id: str, ended: Boundary) -> TurnEndOutcome:
            raise RuntimeError("boom")

    schedule = PairScheduler(_Recorder(), turn_end=_Failing(), retry_delay=0)
    with patch("codemie.service.codeminions_chat.history_pairs.logger") as log:
        schedule({"s-1"}, {"s-1": [Boundary(3, "agent.turn_end", "turn-0")]})
        await schedule.idle()

    assert "RuntimeError" in log.warning.call_args.args[0]
    assert "boom" not in log.warning.call_args.args[0]


class _FlakyTurnEnd:
    """Raises (or reports the chat held elsewhere) for the first ``failures`` calls, then sends."""

    def __init__(self, failures: list) -> None:
        self.failures = list(failures)
        self.calls: list[int] = []

    def handle(self, session_id: str, ended: Boundary) -> TurnEndOutcome:
        self.calls.append(ended.ordinal)
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure
        return TurnEndOutcome.SENT


async def _settle(schedule: PairScheduler) -> None:
    for _ in range(50):
        await asyncio.sleep(0.01)
        await schedule.idle()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("boom"), TurnEndOutcome.HELD_ELSEWHERE])
async def test_a_turn_end_that_failed_or_stayed_held_is_queued_again_and_sent_later(failure):
    turn_end = _FlakyTurnEnd([failure] * 2)  # with retries=1 the first run uses both held attempts
    schedule = PairScheduler(_Recorder(), turn_end=turn_end, retries=1, retry_delay=0, defer_delay=0)

    schedule({"s-1"}, {"s-1": [Boundary(3, "agent.turn_end", "turn-0")]})
    await _settle(schedule)

    assert turn_end.calls[-1] == 3
    assert not turn_end.failures  # every failure was consumed, then the boundary was sent


@pytest.mark.asyncio
async def test_a_turn_end_that_keeps_failing_is_given_up_after_its_deferrals():
    turn_end = _FlakyTurnEnd([RuntimeError("boom")] * 10)
    schedule = PairScheduler(_Recorder(), turn_end=turn_end, retry_delay=0, defer_delay=0, deferrals=2)

    with patch("codemie.service.codeminions_chat.history_pairs.logger") as log:
        schedule({"s-1"}, {"s-1": [Boundary(3, "agent.turn_end", "turn-0")]})
        await _settle(schedule)

    assert turn_end.calls == [3, 3, 3]  # the first run and two deferred ones
    assert any("given up" in call.args[0] for call in log.warning.call_args_list)


@pytest.mark.parametrize(
    ("cleared_before", "outcome", "written"), [(0, PairOutcome.ALREADY_WRITTEN, 0), (-1, PairOutcome.WRITTEN, 2)]
)
def test_a_pair_is_judged_against_the_session_row_read_for_share_in_the_write(
    engine, world, cleared_before, outcome, written
):
    session, feed, writer, _ = world
    _chat(engine)
    feed(("user.message", {"text": "hello"}))
    [ordinal] = _inputs(writer, session.id)
    with Session(engine) as db:  # a Clear marked the stored row; the writer's own read of the session is stale
        db.get(CodeMinionsSession, session.id).reset_seq = ordinal + cleared_before
        db.commit()
    stale = session.model_copy(update={"reset_seq": None})
    racing = HistoryPairWriter(writer._events, lambda _id: stale, NoConversationLock(), engine=engine)

    assert racing.write(session.id) is outcome

    assert len(_stored(engine)) == written


def test_the_writer_reads_the_session_row_for_share_before_it_locks_the_chat_row(engine, world, monkeypatch):
    """The fence of a Clear in flight (CR-002): the session row FOR SHARE first, the chat row FOR UPDATE second, as a
    Clear takes them. SQLite ignores both, so the statements are compiled for PostgreSQL."""
    from sqlalchemy.dialects import postgresql

    session, feed, writer, _ = world
    feed(("user.message", {"text": "hello"}))
    seen: list[str] = []
    real_exec = Session.exec

    def recording_exec(self, statement, *args, **kwargs):
        seen.append(str(statement.compile(dialect=postgresql.dialect())).replace("\n", " "))
        return real_exec(self, statement, *args, **kwargs)

    _chat(engine)
    monkeypatch.setattr(Session, "exec", recording_exec)

    assert writer.write(session.id) is PairOutcome.WRITTEN

    locks = [sql for sql in seen if "FOR SHARE" in sql or "FOR UPDATE" in sql]
    assert len(locks) == 2
    assert "codeminions_sessions" in locks[0].split("FROM")[1] and locks[0].rstrip().endswith("FOR SHARE")
    assert "conversations" in locks[1].split("FROM")[1] and locks[1].rstrip().endswith("FOR UPDATE")
