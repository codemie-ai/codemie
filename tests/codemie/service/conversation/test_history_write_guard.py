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

"""The end-of-turn history write of a turn this process claimed commits only while the row still holds that turn
(fencing after a listener connection loss); writes of generations that claimed no turn are unchanged."""

import json
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlmodel import Session

from codemie.core.models import AssistantChatRequest, TokensUsage
from codemie.rest_api.models.conversation import Conversation, TurnFenced
from codemie.service.conversation import turns
from codemie.service.conversation.history_write_guard import update_unless_fenced
from codemie.service.conversation_service import ConversationService, UpsertChatHistoryParams

ROW = "conv-1"
T1 = "turn-1"
T2 = "turn-2"


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture()
def engine(monkeypatch):
    engine = create_engine("sqlite:///:memory:", json_serializer=lambda value: json.dumps(value, default=str))
    Conversation.__table__.create(engine)
    monkeypatch.setattr(Conversation, "get_engine", classmethod(lambda cls: engine))
    monkeypatch.setattr(turns, "_TURNS", {})
    Conversation(id=ROW, conversation_id=ROW, user_id="u-1", history=[]).save()
    return engine


@pytest.fixture()
def service(engine):
    def find(id_, **_kwargs):
        with Session(engine) as session:
            found = session.get(Conversation, id_)
            if found is not None:
                session.expunge(found)
            return found

    with (
        patch.object(Conversation, "find_by_id", side_effect=find),
        patch("codemie.service.conversation_service.AgentWorkspaceService") as workspace,
        patch.object(ConversationService, "_handle_turn_completion") as completion,
    ):
        workspace.return_value.turn_artifact_tokens.return_value = []
        yield MagicMock(workspace=workspace.return_value, completion=completion)


def _set_turn(engine, turn_id: str | None) -> None:
    with Session(engine) as session:
        session.execute(text("UPDATE conversations SET active_turn_id = :t WHERE id = :c"), {"t": turn_id, "c": ROW})
        session.commit()


def _history_len(engine) -> int:
    with Session(engine) as session:
        return len(session.get(Conversation, ROW).history)


def _claim_here(turn_id: str) -> None:
    turns._TURNS[turn_id] = turns.OwnedTurn(ROW, "assistant", turns.TurnState.RUNNING, fenced=True)


def _write(request_id: str | None, *, in_progress: bool = False) -> None:
    assistant = MagicMock(id="a-1", project="p", llm_model_type="m")
    user = MagicMock(id="u-1")
    user.name = "user"
    ConversationService.upsert_chat_history(
        UpsertChatHistoryParams(
            request=AssistantChatRequest(conversation_id=ROW, text="hi", history=[], file_names=[]),
            assistant=assistant,
            user=user,
            assistant_response="late answer",
            tokens_usage=TokensUsage(input_tokens=0, output_tokens=0, money_spent=0.0),
            request_id=request_id,
            in_progress=in_progress,
        )
    )


def test_a_claimed_turn_write_over_a_foreign_turn_writes_nothing(engine, service):
    _claim_here(T1)
    _set_turn(engine, T2)  # another process claimed T2 after this one lost its lock

    _write(T1)

    assert _history_len(engine) == 0
    service.workspace.sync_uploaded_files.assert_not_called()
    service.completion.assert_not_called()


def test_a_claimed_turn_write_over_an_idle_row_writes_nothing(engine, service):
    _claim_here(T1)
    _set_turn(engine, None)  # T1 was cleared as dead by another process

    _write(T1)

    assert _history_len(engine) == 0
    service.completion.assert_not_called()


def test_a_claimed_turn_write_over_its_own_turn_writes(engine, service):
    _claim_here(T1)
    _set_turn(engine, T1)

    _write(T1)

    assert _history_len(engine) == 2
    service.completion.assert_called_once()
    with Session(engine) as session:
        assert session.get(Conversation, ROW).active_turn_id == T1  # the write leaves the turn columns alone


def test_an_unclaimed_write_is_unchanged_whatever_the_row_holds(engine, service):
    _set_turn(engine, T2)  # a legacy route or a public resume: this process claimed no turn for this request

    _write(T1)

    assert _history_len(engine) == 2
    service.completion.assert_called_once()


def test_an_in_progress_write_of_a_claimed_turn_is_not_guarded(engine, service):
    _claim_here(T1)
    _set_turn(engine, T2)

    _write(T1, in_progress=True)

    assert _history_len(engine) == 2


def test_the_guard_module_skips_a_fenced_write_and_writes_an_own_turn(engine):
    """CR-003: the guard lives in a module of its own, called by ``upsert_chat_history``."""
    _claim_here(T1)
    _set_turn(engine, T2)
    fenced = Conversation(id=ROW, conversation_id=ROW, user_id="u-1", pinned=True)
    assert update_unless_fenced(fenced, T1, in_progress=False) is False
    assert fenced._merge_row_lock() is None  # unbound again

    _set_turn(engine, T1)
    own = Conversation(id=ROW, conversation_id=ROW, user_id="u-1", pinned=True)
    assert update_unless_fenced(own, T1, in_progress=False) is True
    with Session(engine) as session:
        assert session.get(Conversation, ROW).pinned is True


def test_conversation_update_raises_turn_fenced_when_the_row_holds_another_turn(engine):
    _set_turn(engine, T2)
    conversation = Conversation(id=ROW, conversation_id=ROW, user_id="u-1", pinned=True)
    conversation.expect_turn(T1)

    with pytest.raises(TurnFenced):
        conversation.update()

    with Session(engine) as session:
        assert session.get(Conversation, ROW).pinned is False


def test_conversation_merge_locks_the_row_only_when_a_turn_is_expected():
    conversation = Conversation(id=ROW, conversation_id=ROW)
    assert conversation._merge_row_lock() is None
    conversation.expect_turn(T1)
    assert conversation._merge_row_lock() is not None
