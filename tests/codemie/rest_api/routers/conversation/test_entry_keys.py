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

"""AR-6: every history entry of ``GET /v1/conversations/{id}`` carries the key its live frames carry in
``history_ref``, one rule for both kinds."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from codemie.core.constants import ChatRole
from codemie.rest_api.main import app
from codemie.rest_api.models.conversation import Conversation, GeneratedMessage, HistoryRef
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.conversation.feed_sources import assistant_ref
from codemie.service.conversation_service import with_entry_keys

USER = User(id="u-1", username="owner", name="Owner")
H = {"Authorization": "Bearer t"}
DATE = datetime(2026, 12, 1, tzinfo=UTC)
MINION_REF = HistoryRef(kind="codeminion", ref="sess-1:1")


@pytest.fixture(autouse=True)
def as_owner():
    app.dependency_overrides[authenticate] = lambda: USER
    yield
    app.dependency_overrides = {}


def _exchange(index: int, request_id: str | None, text: str = "q") -> list[GeneratedMessage]:
    return [
        GeneratedMessage(role=ChatRole.USER, message=text, history_index=index, date=DATE),
        GeneratedMessage(
            role=ChatRole.ASSISTANT,
            message="a",
            history_index=index,
            date=DATE,
            request_id=request_id,
            assistant_id="a",
        ),
    ]


def _minion(index: int) -> list[GeneratedMessage]:
    return [
        GeneratedMessage(role=role, history_index=index, date=DATE, history_ref=MINION_REF)
        for role in (ChatRole.USER, ChatRole.ASSISTANT)
    ]


def _get(conversation: Conversation) -> dict:
    with (
        patch.object(Conversation, "find_by_id", return_value=conversation),
        patch("codemie.core.ability.Ability.can", return_value=True),
        patch("codemie.rest_api.models.assistant.Assistant.get_by_ids", return_value=[]),
        patch(
            "codemie.service.assistant.tool_output_visibility.Assistant.get_by_ids_no_permission_check",
            return_value=[],
        ),
    ):
        response = TestClient(app).get(f"/v1/conversations/{conversation.id}", headers=H)
    assert response.status_code == 200, response.text
    return response.json()


def _keys(body: dict) -> list[dict | None]:
    assert all("entry_key" not in entry for entry in body["history"])  # camelCase, as ``historyRef``
    return [entry["entryKey"] for entry in body["history"]]


def test_every_entry_carries_the_key_its_frames_carry_for_both_kinds():
    conversation = Conversation(
        id="c1",
        conversation_id="c1",
        user_id=USER.id,
        history=[*_minion(0), *_exchange(1, "req-1"), *_exchange(2, None)],
    )

    keys = _keys(_get(conversation))

    minion, answered = MINION_REF.model_dump(), assistant_ref("req-1", "turn-1")
    assert keys == [minion, minion, answered, answered, None, None]
    assert "entry_key" not in conversation.history[2].model_dump_for_storage()  # never stored


def test_the_nth_question_at_an_index_pairs_with_the_nth_answer_in_either_order():
    history = [*_exchange(0, "old"), *_exchange(0, "new")]

    forward = [entry.entry_key.ref for entry in with_entry_keys(history)]
    backward = [entry.entry_key.ref for entry in with_entry_keys(list(reversed(history)))]

    assert forward == ["old", "old", "new", "new"]
    assert backward == ["new", "new", "old", "old"]


def test_a_question_whose_answer_is_not_on_the_page_has_no_key():
    [question, _answer] = _exchange(0, "req-1")

    assert with_entry_keys([question])[0].entry_key is None


def test_an_answer_is_keyed_by_its_history_key_else_its_request_id():
    resumed = _exchange(0, "turn-2")
    resumed[1].history_key = "paused-1"
    history = [*resumed, *_exchange(1, "req-1")]

    assert [entry.entry_key.ref for entry in with_entry_keys(history)] == ["paused-1", "paused-1", "req-1", "req-1"]


def test_get_shows_a_resumed_entry_under_the_paused_key():
    resumed = _exchange(0, "turn-2")
    resumed[1].history_key = "paused-1"
    conversation = Conversation(id="c1", conversation_id="c1", user_id=USER.id, history=resumed)

    assert _keys(_get(conversation)) == [assistant_ref("paused-1", "turn-2")] * 2
