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

"""The turn-end done marker on a real PostgreSQL: a failed turn end is repaired by the reconcile repair and its cost is
settled exactly once, also when two runners (the commit-time schedule and the reconciler) reach the same turn.

Needs an isolated PostgreSQL database (``HOSTED_TEST_DATABASE_URL``).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import Engine, create_engine, event, select, text
from sqlmodel import Session

from codemie.core.constants import ChatRole
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.repository.codeminions_turn_end_repository import CodeMinionsTurnEndRepository
from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile
from codemie.rest_api.models.codeminions import CodeMinionsOutboxMessage, CodeMinionsTurnEnd, OutboxState
from codemie.rest_api.models.conversation import Conversation, ConversationMetrics, GeneratedMessage
from codemie.rest_api.security.user import User
from codemie.service.codeminions_chat.conversation_lock import ConversationLock
from codemie.service.codeminions_chat.history_pairs import HistoryPairWriter
from codemie.service.codeminions_chat.history_repair import HistoryPairRepair
from codemie.repository.codeminions_turn_boundaries import Boundary
from codemie.service.codeminions_chat.turn_end import TurnEndOutcome, TurnEndStep, _load_chat
from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.conversation_service import ConversationService
from codemie.service.spend.ledger import LedgerUsage, RequestCost
from codemie.service.spend.spend_service import MarkRead, spend_service
from tests.codemie.repository.test_codeminions_event_scan import TABLES as EVENT_TABLES
from tests.codemie.service.codeminions_chat.store_support import TABLES, json_serializer
from tests.codemie.service.codeminions_chat.test_history_pairs_pg import _event, minion  # noqa: F401 - fixture

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

_SERVICE = "codemie.service.conversation_service"
# The ``minion`` fixture: the chat id, the session id and the session's event and session repositories.
_MinionFixture = tuple[str, str, CodeMinionsEventRepository, CodeMinionsSessionRepository]


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], json_serializer=json_serializer)
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('history_pairs_pg'))"))
        for table in [
            *TABLES,
            *EVENT_TABLES,
            CodeMinionsTurnEnd.__table__,
            CodeMinionsOutboxMessage.__table__,
            AgentWorkspace.__table__,  # the live-file links of the turn's history read the workspace files
            AgentWorkspaceFile.__table__,
        ]:
            table.create(conn, checkfirst=True)
    with patch("codemie.clients.postgres.PostgresClient.get_engine", return_value=engine):
        yield engine
    engine.dispose()


@pytest.fixture
def metric() -> Iterator[MagicMock]:
    """The conversation metric a turn end sends; the workspace has no published file."""
    workspace = MagicMock()
    workspace.turn_artifact_tokens.return_value = []
    with (
        patch(f"{_SERVICE}.ConversationMonitoringService.send_conversation_metric") as conversation,
        patch(f"{_SERVICE}.HeadroomMonitoringService.send_compaction_metric"),
        patch(f"{_SERVICE}.AgentWorkspaceService", return_value=workspace),
    ):
        yield conversation


class _Settle:
    """The cost settlement: fails its first ``failures`` calls, waits ``delay`` and counts the settled ones."""

    def __init__(self, failures: int = 0, delay: float = 0.0) -> None:
        self.failures = failures
        self.delay = delay
        self.settled = 0
        self.chats: list = []
        self._guard = threading.Lock()

    def __call__(self, _conversation) -> None:
        with self._guard:
            if self.failures:
                self.failures -= 1
                raise RuntimeError("ledger down")
        time.sleep(self.delay)
        with self._guard:
            self.settled += 1
            self.chats.append(_conversation)


def _step(
    engine: Engine,
    events: CodeMinionsEventRepository,
    sessions: CodeMinionsSessionRepository,
    settle: _Settle | None = None,
) -> TurnEndStep:
    """The step; ``settle`` None: the real cost settlement (``ConversationService.settle_pending_turns``)."""
    return TurnEndStep(
        events,
        sessions.get,
        ConversationLock(engine),
        users=lambda user_id: User(id=user_id, username="user", name="user"),
        assistants=lambda assistant_id: SimpleNamespace(id=assistant_id, project="proj", llm_model_type="gpt-x"),
        **({} if settle is None else {"settle": settle}),
        engine=engine,
    )


class _Ledger:
    """The spend ledger: a settled figure per turn id (``figures``), every ledger row copied; counts each id asked."""

    def __init__(self) -> None:
        self.figures: dict[str, Decimal] = {}
        self.asked: list[str] = []

    async def cost_for_request(self, *, run_id=None, request_id=None) -> RequestCost:
        self.asked.append(request_id)
        if request_id not in self.figures:
            return RequestCost.pending()
        return RequestCost.settled(self.figures[request_id], LedgerUsage(10, 5, None, None))


@pytest.fixture
def ledger() -> Iterator[_Ledger]:
    fake = _Ledger()
    with (
        patch.object(spend_service, "cost_for_request", fake.cost_for_request),
        patch.object(spend_service, "copied_through", AsyncMock(return_value=MarkRead(state="absent"))),
        patch.object(ConversationService, "_is_final", return_value=True),
        patch.object(ConversationService, "_emit_routing_metrics"),
    ):
        yield fake


def _agent(seq: int, kind: str, payload: dict[str, Any] | None = None, source: str = "agent") -> dict[str, Any]:
    return {**_event(seq, kind, payload), "source": source}


def _end_every_turn(
    engine: Engine, minion_: _MinionFixture, batch: list[dict[str, Any]], generation: int = 1
) -> list[Boundary]:
    """Store ``batch`` (host ``generation``), write the pairs and run the real turn-end step for every boundary, in
    order."""
    _, session_id, events, sessions = minion_
    events.store_events(session_id, generation, batch)
    HistoryPairWriter(events, sessions.get, ConversationLock(engine), engine=engine).write(session_id)
    boundaries = events.finished_turns(session_id)
    step = _step(engine, events, sessions)
    assert [step.handle(session_id, boundary) for boundary in boundaries] == [TurnEndOutcome.SENT] * len(boundaries)
    return boundaries


def _stored_answers(engine: Engine, chat: str) -> list[GeneratedMessage]:
    with Session(engine) as db:
        return [m for m in db.get(Conversation, chat).history if m.role == ChatRole.ASSISTANT]


def _settled_light_chat(chat: str) -> Conversation:
    conversation = _load_chat(chat)
    asyncio.run(ConversationService.settle_pending_turns(conversation))
    return conversation


def _ended_turn(engine: Engine, minion_: _MinionFixture) -> tuple[HistoryPairWriter, Boundary]:
    chat, session_id, events, sessions = minion_
    events.store_events(session_id, 1, [_event(1, "user.message", {"text": "hi"}), _event(2, "agent.turn_end")])
    writer = HistoryPairWriter(events, sessions.get, ConversationLock(engine), engine=engine)
    writer.write(session_id)
    [boundary] = events.finished_turns(session_id)
    return writer, boundary


class _BlobStore:
    """The blob store of the turn's artifact copy: an in-memory dict keyed by (owner, name)."""

    def __init__(self, store: dict[tuple[str, str], bytes]) -> None:
        self.store = store

    def write(self, *, owner: str, name: str, mime_type: str, data: bytes) -> None:
        self.store[(owner, name)] = data

    def read(self, *, owner: str, name: str, mime_type: str) -> bytes:
        return self.store[(owner, name)]


def test_a_turn_end_copies_the_workspace_file_to_the_turn_and_names_it_in_the_turn(
    engine,
    minion,  # noqa: F811
    metric,
    ledger,
):
    """CR-010: a file the sandbox made in the turn gets an ``artifacts/<turn_id>/`` row, and its token is one of the
    turn's file names on the Assistant reference entry that holds the turn."""
    chat, session_id, events, sessions = minion
    _, boundary = _ended_turn(engine, minion)
    with Session(engine) as db:
        user_id = db.get(Conversation, chat).user_id
    repository = AgentWorkspaceRepository()
    workspace = repository.save_workspace(AgentWorkspace(conversation_id=chat, user_id=user_id))
    content = b"# report"
    owner = f"workspace-{workspace.id}"
    blobs = _BlobStore({(owner, "reports/summary.md"): content})
    repository.save_file(
        AgentWorkspaceFile(
            workspace_id=workspace.id,
            path="reports/summary.md",
            blob_owner=owner,
            blob_name="reports/summary.md",
            mime_type="text/markdown",
            checksum=hashlib.sha256(content).hexdigest(),
            size=len(content),
            version=1,
            sync_state="synced",
            confirmed_sha256=hashlib.sha256(content).hexdigest(),
        )
    )
    service = object.__new__(AgentWorkspaceService)
    service.repository = repository

    with (
        patch("codemie.service.codeminions_chat.workspace_sync.RepositoryBlobStore", return_value=blobs),
        patch(f"{_SERVICE}.AgentWorkspaceService", return_value=service),
    ):
        outcome = _step(engine, events, sessions).handle(session_id, boundary)

    assert outcome is TurnEndOutcome.SENT
    assert repository.get_file(workspace.id, f"artifacts/{boundary.turn_id}/summary.md") is not None
    tokens = service.turn_artifact_tokens(chat, user_id, boundary.turn_id)
    assert len(tokens) == 1
    with Session(engine) as db:
        entries = [
            m
            for m in db.get(Conversation, chat).history
            if m.role == ChatRole.ASSISTANT and boundary.turn_id in (m.turn_ids or [])
        ]
    assert entries and tokens[0] in entries[-1].file_names


def test_a_failed_turn_end_is_repaired_by_reconcile_and_settled_once(engine, minion, metric):  # noqa: F811
    _, session_id, events, sessions = minion
    writer, boundary = _ended_turn(engine, minion)
    settle = _Settle(failures=1)
    step = _step(engine, events, sessions, settle)
    repair = HistoryPairRepair(writer, events=events, turn_end=step)
    candidates = [c for c in sessions.sweep_candidates(1000, None) if c.session_id == session_id]

    with pytest.raises(RuntimeError):  # the commit-time run fails
        step.handle(session_id, boundary)
    assert repair.missing(candidates) == [session_id]
    repair.repair_one(session_id)  # one reconcile pass
    assert repair.missing(candidates) == []
    repair.repair_one(session_id)  # a later pass, and the schedule's deferred retry
    assert step.handle(session_id, boundary) is TurnEndOutcome.ALREADY_SENT

    assert settle.settled == 1
    metric.assert_called_once()
    assert CodeMinionsTurnEndRepository(engine).done_turns(session_id) == {0}


def test_two_runners_of_one_turn_end_settle_it_once(engine, minion, metric):  # noqa: F811
    _, session_id, events, sessions = minion
    _, boundary = _ended_turn(engine, minion)
    settle = _Settle(delay=0.3)
    runners = [_step(engine, events, sessions, settle) for _ in range(2)]

    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(lambda step: step.handle(session_id, boundary), runners))
    rerun = [step.handle(session_id, boundary) for step in runners]

    assert outcomes.count(TurnEndOutcome.SENT) == 1
    assert set(outcomes) <= {TurnEndOutcome.SENT, TurnEndOutcome.HELD_ELSEWHERE, TurnEndOutcome.ALREADY_SENT}
    assert rerun == [TurnEndOutcome.ALREADY_SENT, TurnEndOutcome.ALREADY_SENT]
    assert settle.settled == 1
    metric.assert_called_once()


def test_a_turn_end_bills_the_entry_holding_its_boundary_and_settles_the_light_chat(engine, minion, metric):  # noqa: F811
    chat, session_id, events, sessions = minion
    _, boundary = _ended_turn(engine, minion)
    settle = _Settle()

    assert _step(engine, events, sessions, settle).handle(session_id, boundary) is TurnEndOutcome.SENT

    [settled] = settle.chats
    assert settled.id == chat
    user, assistant = settled.history
    assert (assistant.request_id, assistant.money_spent, assistant.money_spent_pending) == (boundary.turn_id, 0.0, True)
    assert not assistant.thoughts and not assistant.message  # the light load expands no turn content
    assert user.message == "hi"  # the stored input text


def test_the_turn_end_chat_load_reads_no_event(engine, minion):  # noqa: F811
    chat, session_id, events, sessions = minion
    _ended_turn(engine, minion)
    seen: list[str] = []

    def record(conn, cursor, statement, *args) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        _load_chat(chat)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert not [statement for statement in seen if "codeminions_session_events" in statement]


def test_approve_then_a_second_turn_bills_both_turns_on_the_entry(engine, minion, metric, ledger):  # noqa: F811
    chat = minion[0]
    requested = {"approval_id": "apr-1", "kind": "git.push", "scope": {"ref": "main"}}
    first, second = _end_every_turn(
        engine,
        minion,
        [
            _agent(1, "user.message", {"text": "push it"}, "user"),
            _agent(2, "approval.requested", requested, "gateway"),
            _agent(3, "agent.turn_end", {"stopReason": "end_turn"}),
            _agent(4, "approval.decided", {"approval_id": "apr-1", "decision": "approved"}, "gateway"),
            _agent(5, "agent.turn_end", {"stopReason": "end_turn"}),
        ],
    )
    ledger.figures = {first.turn_id: Decimal("1.25"), second.turn_id: Decimal("2.5")}

    [stored] = _stored_answers(engine, chat)  # a decided approval opens no entry
    assert (stored.request_id, stored.turn_ids) == (first.turn_id, [first.turn_id, second.turn_id])
    ledger.asked.clear()
    [answer] = [m for m in _settled_light_chat(chat).history if m.role == ChatRole.ASSISTANT]
    assert (answer.money_spent, answer.money_spent_pending) == (3.75, False)
    assert (answer.input_tokens, answer.output_tokens) == (20, 10)
    assert sorted(ledger.asked) == sorted([first.turn_id, second.turn_id])  # each id once

    # the metrics row the last turn end recomputed from history keeps both turns
    ConversationService._upsert_conversation_metrics(
        chat, User(id="u-1", username="user", name="user"), "a-1", _settled_light_chat(chat)
    )
    assert ConversationMetrics.get_by_conversation_id(chat).total_money_spent == 3.75


def test_an_interrupt_with_two_dropped_inputs_brings_every_turn_id_to_spend(engine, minion, metric, ledger):  # noqa: F811
    chat = minion[0]
    cancelled = {"stopReason": "cancelled"}
    turns = _end_every_turn(
        engine,
        minion,
        [
            _agent(1, "user.message", {"text": "one"}, "user"),
            _agent(2, "user.message", {"text": "two"}, "user"),
            _agent(3, "user.message", {"text": "three"}, "user"),
            _agent(4, "agent.turn_end", cancelled),
            _agent(5, "agent.turn_end", cancelled),
            _agent(6, "agent.turn_end", cancelled),
        ],
    )
    ids = [turn.turn_id for turn in turns]
    assert len(set(ids)) == 3
    ledger.figures = dict(zip(ids, [Decimal(1), Decimal(2), Decimal(4)], strict=True))

    stored = _stored_answers(engine, chat)  # each queued input's entry starts after the turn before it ends
    assert [(m.request_id, m.turn_ids) for m in stored] == [(turn_id, [turn_id]) for turn_id in ids]
    answers = [m for m in _settled_light_chat(chat).history if m.role == ChatRole.ASSISTANT]
    assert [m.money_spent for m in answers] == [1.0, 2.0, 4.0]
    assert set(ledger.asked) == set(ids)


def _sent(engine: Engine, session_id: str, message_id: str, state: OutboxState | None = None) -> None:
    """The outbox row a follow-up reached the host with; ``state`` moves it on (``lost``: the host dropped it)."""
    with Session(engine) as db:
        assert outbox_repo.insert_message(db, session_id, message_id, "session.message", {})
        if state is not None:
            row = db.exec(
                select(CodeMinionsOutboxMessage).where(
                    CodeMinionsOutboxMessage.session_id == session_id, CodeMinionsOutboxMessage.message_id == message_id
                )
            ).scalar_one()
            assert outbox_repo.set_state(db, row, state)
        db.commit()


def _full_answers(chat: str) -> list[GeneratedMessage]:
    with patch("codemie.service.external_agent.turns.is_replay_v2_enabled", return_value=True):
        return [m for m in Conversation.find_by_id(chat).history if m.role == ChatRole.ASSISTANT]


def _text(seq: int, text_: str) -> dict[str, Any]:
    update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text_}}
    return _agent(seq, "agent.update", {"update": update})


def _follow_up(seq: int, text_: str) -> dict[str, Any]:
    return _agent(seq, "user.message", {"text": text_, "message_id": f"m-{text_}"}, "user")


def _named_end(seq: int, message_id: str) -> dict[str, Any]:
    return _agent(seq, "agent.turn_end", {"stopReason": "end_turn", "input_message_id": message_id})


def test_a_follow_up_behind_a_running_turn_and_a_refused_one_bills_and_shows_its_own_turn(
    engine,
    minion,  # noqa: F811
    metric,
):
    chat = minion[0]
    error = {"code": "message.invalid", "message": "no", "retryable": False}
    first, last = _end_every_turn(
        engine,
        minion,
        [
            _follow_up(1, "a"),
            _follow_up(2, "b"),
            _follow_up(3, "c"),
            _agent(4, "message.refused", {"message_id": "m-b", "error": error}, "host"),  # b refused while queued
            _text(5, "a done"),
            _named_end(6, "m-a"),
            _text(7, "c done"),
            _named_end(8, "m-c"),
        ],
    )

    stored = _stored_answers(engine, chat)
    assert [m.turn_ids for m in stored] == [[first.turn_id], None, [last.turn_id]]
    assert [(m.message, m.request_id) for m in _full_answers(chat)] == [
        ("a done", first.turn_id),
        ("", None),
        ("c done", last.turn_id),
    ]


def _recorded(events: CodeMinionsEventRepository, session_id: str, text_: str) -> None:
    """A follow-up recorded by the backend, as the user API records one (not a host event)."""
    with Session(events._engine) as db:
        payload = {"text": text_, "message_id": f"m-{text_}"}
        events.insert_gateway_event_in(db, session_id, "user.message", payload, "2026-12-01T00:00:00Z", source="user")
        db.commit()


def test_a_follow_up_queued_behind_a_lost_input_starts_at_the_host_restart(engine, minion, metric):  # noqa: F811
    chat, session_id, events, _ = minion
    _sent(engine, session_id, "m-a", OutboxState.LOST)
    _sent(engine, session_id, "m-b")
    events.store_events(session_id, 1, [_agent(1, "agent.update", {})])  # the host is up before a is sent
    _recorded(events, session_id, "a")
    _recorded(events, session_id, "b")
    events.store_events(session_id, 1, [_text(2, "a partial")])
    assert events.open_generation(session_id, 1, "st-2", 0) is True  # the host restarts without a's input
    [turn] = _end_every_turn(engine, minion, [_text(1, "b done"), _named_end(2, "m-b")], generation=2)

    stored = _stored_answers(engine, chat)[-2:]  # after the virtual entry of the host's first event
    assert [m.turn_ids for m in stored] == [None, [turn.turn_id]]
    assert [(m.message, m.request_id) for m in _full_answers(chat)[-2:]] == [
        ("a partial", None),
        ("b done", turn.turn_id),
    ]


def test_the_full_read_carries_every_turn_id_of_the_entry(engine, minion, metric, ledger):  # noqa: F811
    chat = minion[0]
    first, second = _end_every_turn(
        engine,
        minion,
        [
            _agent(1, "user.message", {"text": "hi"}, "user"),
            _agent(2, "agent.turn_end", {"stopReason": "end_turn"}),
            _agent(3, "agent.turn_end", {"stopReason": "end_turn"}),
        ],
    )

    with patch("codemie.service.external_agent.turns.is_replay_v2_enabled", return_value=True):
        [answer] = [m for m in Conversation.find_by_id(chat).history if m.role == ChatRole.ASSISTANT]
    assert (answer.request_id, answer.turn_ids, answer.money_spent_pending) == (
        first.turn_id,
        [first.turn_id, second.turn_id],
        True,
    )
