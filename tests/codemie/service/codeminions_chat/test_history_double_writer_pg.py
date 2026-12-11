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

"""Two history writers on one chat, on a real PostgreSQL: an assistant's turn-bound history save (the end-of-turn
write of a turn the row holds) changes only its own entry, whatever the CodeMinion writers (the pair writer, the
turn-end step) wrote between the save's load and its write.

Needs an isolated PostgreSQL database (``HOSTED_TEST_DATABASE_URL``).
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import text, update
from sqlmodel import Session

from codemie.core.constants import ChatRole
from codemie.rest_api.models.codeminions import CodeMinionsTurnEnd
from codemie.rest_api.models.conversation import ChatTurnData, Conversation, GeneratedMessage
from codemie.rest_api.security.user import User
from codemie.service.codeminions_chat.codeminion_turn_materializer import CODEMINION_REF_KIND
from codemie.service.codeminions_chat.conversation_lock import ConversationLock
from codemie.service.codeminions_chat.history_pairs import HistoryPairWriter
from codemie.service.codeminions_chat.turn_end import TurnEndStep
from codemie.service.conversation.history_write_guard import update_unless_fenced
from tests.codemie.service.codeminions_chat.test_history_pairs_pg import _event, engine, minion  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

_TURN = "assistant-turn"


@pytest.fixture
def owned():
    """This process claimed ``_TURN``: its end-of-turn save is turn-bound."""
    with patch("codemie.service.conversation.history_write_guard.turns.owned", return_value=object()):
        yield


def _hold_turn(db_engine, chat: str) -> None:
    with Session(db_engine) as db:
        db.exec(update(Conversation).where(Conversation.id == chat).values(active_turn_id=_TURN))
        db.commit()


def _assistant_turn(conversation: Conversation, index: int, *, replace: bool = False) -> None:
    conversation.update_chat_history(
        ChatTurnData(
            user_query=f"q{index}",
            user_query_raw=f"q{index}",
            assistant_id="a-1",
            assistant_response=f"answer {index}",
            thoughts=[],
            history_index=index,
            time_elapsed=1.0,
            input_tokens=3,
            output_tokens=4,
            file_names=[],
            money_spent=0.5,
            request_id=_TURN,
        ),
        project="proj",
        replace_latest_variant=replace,
    )


def _stored(db_engine, chat: str) -> list[GeneratedMessage]:
    with Session(db_engine) as db:
        return list(db.get(Conversation, chat).history)


def _turn_end_step(db_engine, events, sessions) -> TurnEndStep:
    return TurnEndStep(
        events,
        sessions.get,
        ConversationLock(db_engine),
        users=lambda user_id: User(id=user_id, username="user", name="user"),
        assistants=lambda assistant_id: SimpleNamespace(id=assistant_id, project="proj", llm_model_type="gpt-x"),
        settle=lambda _conversation: None,
        engine=db_engine,
    )


def _end_turns(minion_, step: TurnEndStep) -> None:
    _, session_id, events, _ = minion_
    done = step.done_counts([session_id]).get(session_id, 0)
    for boundary in events.finished_turns(session_id)[done:]:
        step.handle(session_id, boundary)


@pytest.fixture
def turn_ends(engine):  # noqa: F811
    """The turn-end step's done markers live in their own table, which the shared ``engine`` fixture does not create."""
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('history_pairs_pg'))"))
        CodeMinionsTurnEnd.__table__.create(conn, checkfirst=True)


@pytest.fixture
def no_metrics():
    with patch("codemie.service.codeminions_chat.turn_end._send_metrics"):
        yield


def test_a_turn_bound_save_keeps_a_pair_the_minion_writer_appended_meanwhile(engine, minion, owned):  # noqa: F811
    chat, session_id, events, sessions = minion
    _hold_turn(engine, chat)
    conversation = Conversation.find_by_id(chat)
    _assistant_turn(conversation, 0)

    events.store_events(session_id, 1, [_event(1, "user.message", {"text": "minion"})])
    HistoryPairWriter(events, sessions.get, ConversationLock(engine), engine=engine).write(session_id)
    assert update_unless_fenced(conversation, _TURN, in_progress=False) is True

    stored = _stored(engine, chat)
    assert [(m.role, m.message, m.history_ref is not None) for m in stored] == [
        (ChatRole.USER.value, "minion", True),
        (ChatRole.ASSISTANT.value, "", True),
        (ChatRole.USER.value, "q0", False),
        (ChatRole.ASSISTANT.value, "answer 0", False),
    ]


def test_a_turn_bound_save_keeps_the_turn_ids_the_turn_end_step_wrote_meanwhile(
    engine,  # noqa: F811
    minion,  # noqa: F811
    owned,
    no_metrics,
    turn_ends,
):
    chat, session_id, events, sessions = minion
    step = _turn_end_step(engine, events, sessions)
    events.store_events(session_id, 1, [_event(1, "user.message", {"text": "minion"}), _event(2, "agent.turn_end")])
    HistoryPairWriter(events, sessions.get, ConversationLock(engine), engine=engine).write(session_id)
    _end_turns(minion, step)
    _hold_turn(engine, chat)
    with patch("codemie.service.external_agent.turns.is_replay_v2_enabled", return_value=True):
        conversation = Conversation.find_by_id(chat)
    _assistant_turn(conversation, 1)

    events.store_events(session_id, 1, [_event(3, "agent.turn_end")])
    _end_turns(minion, step)
    [first, second] = events.finished_turns(session_id)
    assert update_unless_fenced(conversation, _TURN, in_progress=False) is True

    minion_answer = next(m for m in _stored(engine, chat) if m.history_ref and m.role == ChatRole.ASSISTANT)
    assert minion_answer.history_ref.kind == CODEMINION_REF_KIND
    assert (minion_answer.request_id, minion_answer.turn_ids) == (first.turn_id, [first.turn_id, second.turn_id])
    assert [m.message for m in _stored(engine, chat) if m.history_ref is None] == ["q1", "answer 1"]


@pytest.mark.parametrize("replace", [False, True], ids=["append", "replace_latest_variant"])
def test_with_no_other_writer_a_turn_bound_save_writes_what_it_wrote_before(engine, minion, owned, replace):  # noqa: F811
    chat = minion[0]
    seeded = Conversation.find_by_id(chat)
    _assistant_turn(seeded, 0)
    seeded.update()
    _hold_turn(engine, chat)
    conversation = Conversation.find_by_id(chat)
    _assistant_turn(conversation, 0 if replace else 1, replace=replace)
    expected = [m.model_dump_for_storage(mode="json") for m in conversation.history]
    in_memory = list(conversation.history)

    assert update_unless_fenced(conversation, _TURN, in_progress=False) is True

    assert [m.model_dump_for_storage(mode="json") for m in _stored(engine, chat)] == expected
    assert conversation.history == in_memory
