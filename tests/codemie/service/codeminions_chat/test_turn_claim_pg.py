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

"""The CodeMinion's claim of the conversation's one turn on a real PostgreSQL (``turn_claim``): the bridge claims the
row with one stable id per conversation, an assistant turn is refused while the CodeMinion's turn is live, the
CodeMinion is refused while an assistant turn runs, and a row whose session is idle (no open turn opener) or not
polled is taken over by the next claim; the owner lease plays no part. Ingest never touches the row.

Needs an isolated PostgreSQL database (``HOSTED_TEST_DATABASE_URL``).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import Engine, create_engine, delete, select, text, update
from sqlmodel import Session

from codemie.configs.logger import logger
from codemie.core.lease import db_expiry
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOutboxMessage,
    CodeMinionsOwnerLease,
    CodeMinionsSession,
    SessionPhase,
    SessionState,
)
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.routers.conversation import decisions as decisions_router
from codemie.service.codeminions import feature
from codemie.service.codeminions.sessions import reconcile_channel
from codemie.service.codeminions.sessions import session_inserted
from codemie.service.codeminions_chat import turn_claim
from codemie.service.codeminions_chat.feed_minion_source import MINION_SOURCE, MinionFeedDeps, MinionFeedSource
from codemie.service.conversation import turns
from codemie.service.conversation.turns import TurnRunning
from tests.codemie.repository.test_codeminions_event_scan import TABLES as EVENT_TABLES
from tests.codemie.codeminions_approval_rows import DECISION_TABLES
from tests.codemie.service.codeminions_chat.store_support import TABLES, json_serializer

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

_USER = "u-1"
_ASSISTANT = "a-1"
_TIME = "2026-12-08T00:00:00Z"
_OTHER = "assistant"  # an assistant turn: a source with no liveness check here is taken as alive


@pytest.fixture
def engine(monkeypatch):
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], json_serializer=json_serializer)
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('turn_claim_pg'))"))
        for table in [*TABLES, *EVENT_TABLES, CodeMinionsOutboxMessage.__table__, *DECISION_TABLES]:
            table.create(conn, checkfirst=True)
    monkeypatch.setattr("codemie.clients.postgres.PostgresClient.get_engine", lambda: engine)
    monkeypatch.setattr(turns, "_TURNS", {})
    yield engine
    engine.dispose()


class _Minion:
    """A chat and its CodeMinion session: polled (``work``), with an unexpired lease and an open user message unless a
    test changes it."""

    def __init__(self, engine: Engine, before_session: Callable[[str], None] | None = None) -> None:
        self.engine = engine
        self.chat = f"c-{uuid.uuid4()}"
        with Session(engine) as db:
            db.add(
                Conversation(
                    id=self.chat,
                    conversation_id=self.chat,
                    user_id=_USER,
                    initial_assistant_id=_ASSISTANT,
                    conversation_name="",
                )
            )
            db.commit()
        if before_session is not None:
            before_session(self.chat)
        session = CodeMinionsSessionRepository(engine=engine).insert_session(
            user_id=_USER, task="t", configuration={}, assistant_id=_ASSISTANT, conversation_id=self.chat
        )
        self.session_id = session.id
        self.events = CodeMinionsEventRepository(engine=engine)
        assert self.events.open_generation(self.session_id, 0, "st-1", 0) is True
        self.seq = 0
        self.state(SessionState.WORK)
        self.lease(60)
        self.message()

    def state(self, state: str) -> None:
        with Session(self.engine) as db:
            db.exec(
                update(CodeMinionsSession)
                .where(CodeMinionsSession.id == self.session_id)
                .values(state=state, phase=SessionPhase.WORK)
            )
            db.commit()

    def lease(self, ttl: float | None) -> None:
        """An owner lease expiring ``ttl`` seconds from the database's now (negative: expired); None: no lease row."""
        with Session(self.engine) as db:
            db.exec(delete(CodeMinionsOwnerLease).where(CodeMinionsOwnerLease.session_id == self.session_id))
            if ttl is not None:
                expires = db.execute(select(db_expiry("postgresql", ttl))).scalar_one()
                db.add(CodeMinionsOwnerLease(session_id=self.session_id, owner_id="pod-1", expires_at=expires))
            db.commit()

    def message(self, message_id: str | None = None) -> None:
        """A user message the backend wrote: an opener (a follow-up names its outbox ``message_id``)."""
        self.user("user.message", {"text": "go", **({"message_id": message_id} if message_id else {})})

    def user(self, kind: str, payload: dict[str, Any]) -> None:
        """An input the backend wrote on the user's behalf."""
        with Session(self.engine) as db:
            self.events.insert_gateway_event_in(db, self.session_id, kind, payload, _TIME, "user")
            db.commit()

    def agent(self, kind: str, payload: dict[str, Any]) -> None:
        """A host event (ingest)."""
        self.seq += 1
        event = {"seq": self.seq, "time": _TIME, "kind": kind, "source": "agent", "payload": payload}
        self.events.store_events(self.session_id, 1, [event])

    def turn_end(self, input_message_id: str | None = None) -> None:
        """The host's turn end (ingest, ``rotate_turns``): it closes the opener it names, or the oldest one."""
        self.agent("agent.turn_end", {"input_message_id": input_message_id} if input_message_id else {})

    def reply(self) -> str:
        """The owner's ``reply`` state of the conversation, read through the feed's CodeMinion source."""
        deps = MinionFeedDeps(
            self.events,
            CodeMinionsApprovalRepository(engine=self.engine),
            CodeMinionsSessionRepository(engine=self.engine),
            lambda ids: {},
        )
        with patch.object(feature, "codeminions_enabled", return_value=True):
            page = MinionFeedSource(lambda: deps).page(
                SimpleNamespace(id=self.chat), SimpleNamespace(id=_USER), None, 100
            )
        return page.state.reply

    def remove(self) -> None:
        with Session(self.engine) as db:
            db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == self.session_id))
            row = db.get(Conversation, self.chat)
            if row:
                db.delete(row)
            db.commit()


@pytest.fixture
def minion(engine):
    found = _Minion(engine)
    yield found
    found.remove()


def _row(minion: _Minion) -> turns.TurnRow:
    return turns.read(minion.chat)


def test_the_minion_claims_the_row_with_its_stable_id(minion):
    turn_claim.claim(minion.chat)

    row = _row(minion)
    assert (row.turn_id, row.source, row.owner) == (turn_claim.turn_id_for(minion.chat), MINION_SOURCE, None)
    assert turns.owned(row.turn_id) is None  # a row-only claim: no entry in this process's registry


def test_a_message_during_the_minions_own_turn_claims_again_without_refusal(minion):
    turn_claim.claim(minion.chat)

    turn_claim.claim(minion.chat)  # continue, answer, approval: the same id, a no-op

    assert _row(minion).turn_id == turn_claim.turn_id_for(minion.chat)


def test_an_assistant_turn_is_refused_while_the_minions_turn_is_live(minion):
    turn_claim.claim(minion.chat)

    assert turns.alive(_row(minion)) is True
    with pytest.raises(TurnRunning):
        turns.claim(minion.chat, str(uuid.uuid4()), _OTHER, None)
    assert _row(minion).source == MINION_SOURCE


def test_the_minion_is_refused_while_an_assistant_turn_runs(minion):
    turns.claim(minion.chat, "assistant-turn", _OTHER, None)

    with pytest.raises(TurnRunning):
        turn_claim.claim(minion.chat)
    assert _row(minion).turn_id == "assistant-turn"


@pytest.mark.parametrize(
    "idle",
    [
        pytest.param(lambda m: m.turn_end(), id="no-open-turn"),
        pytest.param(lambda m: m.state(SessionState.SUSPENDED), id="not-polled-suspended"),
        pytest.param(lambda m: m.state(SessionState.STOPPED), id="not-polled-stopped"),
    ],
)
def test_a_row_whose_session_is_not_live_is_taken_over_by_the_next_claim(minion, idle):
    turn_claim.claim(minion.chat)
    idle(minion)

    assert turns.alive(_row(minion)) is False
    turns.claim(minion.chat, "assistant-turn", _OTHER, None)

    assert (_row(minion).turn_id, _row(minion).source) == ("assistant-turn", _OTHER)


@pytest.mark.parametrize(
    "ttl",
    [pytest.param(60, id="unexpired-lease"), pytest.param(-5, id="expired-lease"), pytest.param(None, id="no-lease")],
)
def test_a_live_session_with_an_open_opener_is_alive_whatever_its_lease(minion, ttl):
    """AC6: liveness is the polled state and an open opener; the owner lease plays no part."""
    turn_claim.claim(minion.chat)
    minion.lease(ttl)

    assert turns.alive(_row(minion)) is True
    with pytest.raises(TurnRunning):
        turns.claim(minion.chat, str(uuid.uuid4()), _OTHER, None)


def test_an_answered_question_ends_with_the_turn_end_naming_the_message_and_frees_the_row(minion):
    """AC1: message, question, answer, then the turn end naming the message: idle, not alive, and an assistant claims."""
    minion.turn_end()  # the fixture's first message is done
    turn_claim.claim(minion.chat)
    minion.message("m-2")
    minion.agent("agent.question", {"question_id": "q-1"})
    minion.user("user.answer", {"question_id": "q-1", "answer": "yes"})
    assert (minion.reply(), turns.alive(_row(minion))) == ("running", True)

    minion.turn_end("m-2")

    assert minion.reply() == "idle"
    assert turns.alive(_row(minion)) is False
    turns.claim(minion.chat, "assistant-turn", _OTHER, None)
    assert (_row(minion).turn_id, _row(minion).source) == ("assistant-turn", _OTHER)


def test_an_asleep_session_with_an_open_opener_is_neither_running_nor_alive(minion):
    """AC16: the opener stays open across sleep; the session state outside the polled ones makes it not running."""
    turn_claim.claim(minion.chat)
    minion.state(SessionState.SUSPENDED)

    assert minion.reply() != "running"
    assert turns.alive(_row(minion)) is False


def test_a_minion_row_with_no_session_is_not_live(engine, minion):
    turn_claim.claim(minion.chat)
    with Session(engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == minion.session_id))
        db.commit()

    assert turns.alive(_row(minion)) is False


def test_ingest_of_a_boundary_leaves_the_row_untouched(minion):
    """``rotate_turns`` (the boundary at ingest) never clears or re-claims the conversation's turn row."""
    turn_claim.claim(minion.chat)
    before = _row(minion)

    minion.turn_end()

    assert _row(minion) == before


def test_the_decide_route_refuses_an_assistant_item_but_not_the_minions_own_during_its_turn(minion):
    turn_claim.claim(minion.chat)

    assert decisions_router._turn_running(minion.chat, MINION_SOURCE) is False  # noqa: SLF001 - the route's rule
    assert decisions_router._turn_running(minion.chat, _OTHER) is True  # noqa: SLF001


def test_the_decide_route_refuses_a_minion_item_while_an_assistant_turn_runs(minion):
    turns.claim(minion.chat, "assistant-turn", _OTHER, None)

    assert decisions_router._turn_running(minion.chat, MINION_SOURCE) is True  # noqa: SLF001


# --- the second claim after the session insert, and the reconcile notice gate (EPMCDME-17754 AR-2) -----------------


def _inserted(minion: _Minion) -> None:
    """The core's session inserted slot, as ``CodeMinionsSessionService.start`` runs it after ``_insert_session``."""
    session_inserted.after_insert(SimpleNamespace(id=minion.session_id, conversation_id=minion.chat))


def _taken_over_and_ended(chat: str) -> None:
    """The pre-delivery claim, then another source takes the row over (no session yet: not alive) and ends its turn."""
    turn_claim.claim(chat)
    turns.claim(chat, "assistant-turn", _OTHER, None)
    turns.clear(chat, "assistant-turn")


def _taken_over(chat: str) -> None:
    """The pre-delivery claim, then another source takes the row over and still runs its turn."""
    turn_claim.claim(chat)
    turns.claim(chat, "assistant-turn", _OTHER, None)


def test_after_the_session_insert_another_source_is_refused_until_the_first_turn_end(engine):
    """AC17: the second claim right after the insert holds the row, so another source's claim is refused (409)."""
    minion = _Minion(engine, before_session=_taken_over_and_ended)
    try:
        _inserted(minion)

        with pytest.raises(TurnRunning):
            turns.claim(minion.chat, str(uuid.uuid4()), _OTHER, None)
        assert _row(minion).turn_id == turn_claim.turn_id_for(minion.chat)

        minion.turn_end()
        turns.claim(minion.chat, "assistant-turn-2", _OTHER, None)
        assert _row(minion).source == _OTHER
    finally:
        minion.remove()


def test_a_takeover_before_the_insert_is_logged_and_the_message_is_not_refused(engine, monkeypatch):
    """AC17: the window from the pre-delivery claim to the insert: the second claim logs the conversation, the session
    and the holding source, and raises nothing."""
    warnings = []
    monkeypatch.setattr(logger, "warning", warnings.append)
    minion = _Minion(engine, before_session=_taken_over)
    try:
        _inserted(minion)

        assert _row(minion).turn_id == "assistant-turn"
        lines = [w for w in warnings if minion.chat in w]
        assert len(lines) == 1
        assert minion.session_id in lines[0] and _OTHER in lines[0]
    finally:
        minion.remove()


def test_the_notice_gate_defers_while_another_sources_turn_holds_the_row(minion):
    """AC7: the reconcile pass's notice gate claims the row for the CodeMinion; another live turn defers the notice."""
    minion.turn_end()
    turns.claim(minion.chat, "assistant-turn", _OTHER, None)

    assert reconcile_channel._notice_gate(minion.chat) is False  # noqa: SLF001
    assert _row(minion).turn_id == "assistant-turn"


def test_the_notice_gate_claims_a_free_row_for_the_minion(minion):
    minion.turn_end()
    turns.claim(minion.chat, "assistant-turn", _OTHER, None)
    turns.clear(minion.chat, "assistant-turn")

    assert reconcile_channel._notice_gate(minion.chat) is True  # noqa: SLF001
    assert (_row(minion).turn_id, _row(minion).source) == (turn_claim.turn_id_for(minion.chat), MINION_SOURCE)
