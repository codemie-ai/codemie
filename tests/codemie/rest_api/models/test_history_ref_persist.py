# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""A history reference entry reloads from JSONB as reference fields only (AC20)."""

from datetime import datetime, timezone
from unittest.mock import patch

from codemie.core.models import ChatRole
from codemie.rest_api.models.conversation import (
    ChatTurnData,
    Conversation,
    GeneratedMessage,
    HistoryRef,
)

REF = HistoryRef(kind="codeminion", ref="sess-1:2")
DATE = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
REFERENCE_KEYS = {"role", "history_index", "date", "request_id", "history_ref"}


def _expanded_pair(history_index: int = 0) -> list[GeneratedMessage]:
    """The pair as the materializer returns it: reference fields plus expanded content."""
    user = GeneratedMessage(
        role=ChatRole.USER,
        message="do the thing",
        message_raw="do the thing",
        history_index=history_index,
        date=DATE,
        history_ref=REF,
        file_names=["f.txt"],
    )
    assistant = GeneratedMessage(
        role=ChatRole.ASSISTANT,
        message="the full expanded answer",
        history_index=history_index,
        date=DATE,
        request_id="turn-1",
        history_ref=REF,
        assistant_id="a1",
        response_time=3.5,
        input_tokens=10,
        output_tokens=20,
        money_spent=0.5,
        status="done",
    )
    return [user, assistant]


def _persisted(conversation: Conversation) -> list[dict]:
    column_type = Conversation.__table__.c.history.type
    return column_type.process_bind_param(conversation.history, None)


def _chat_turn(**overrides) -> ChatTurnData:
    fields = {
        "user_query": "next",
        "user_query_raw": "next",
        "assistant_id": "a1",
        "assistant_response": "reply",
        "thoughts": [],
        "history_index": 1,
        "time_elapsed": 0.0,
        "input_tokens": 1,
        "output_tokens": 2,
        "file_names": [],
        "money_spent": 0.0,
    }
    fields.update(overrides)
    return ChatTurnData(**fields)


def _assert_reference_only(persisted: list[dict]) -> None:
    refs = [entry for entry in persisted if entry.get("history_ref")]
    assert len(refs) == 2
    user, assistant = refs
    assert set(user) <= REFERENCE_KEYS | {"message"}
    assert user["message"] == "do the thing"
    assert user["history_ref"] == {"kind": "codeminion", "ref": "sess-1:2"}
    assert set(assistant) <= REFERENCE_KEYS
    assert assistant["request_id"] == "turn-1"
    assert assistant["history_ref"] == user["history_ref"]
    assert user["date"] == assistant["date"] == DATE


def test_expanded_entries_dump_as_reference_fields_only():
    conversation = Conversation(conversation_id="c1", history=_expanded_pair())

    _assert_reference_only(_persisted(conversation))


def test_update_chat_history_persists_references_not_copies():
    conversation = Conversation(conversation_id="c1", history=_expanded_pair(0))

    conversation.update_chat_history(_chat_turn(), project="p")

    persisted = _persisted(conversation)
    _assert_reference_only(persisted)
    assert persisted[-1]["message"] == "reply"  # ordinary entries keep everything
    assert persisted[-1]["assistant_id"] == "a1"


def test_history_item_delete_persists_references_not_copies():
    conversation = Conversation(conversation_id="c1", history=[*_expanded_pair(1), *_expanded_pair(2)])
    conversation.history[2].history_ref = HistoryRef(kind="codeminion", ref="sess-1:3")
    conversation.history[3].history_ref = conversation.history[2].history_ref
    from codemie.service.conversation_service import ConversationService

    with patch.object(Conversation, "update"), patch.object(Conversation, "update_conversation_assistants"):
        ConversationService.remove_conversation_history_index(conversation, 0)

    persisted = _persisted(conversation)
    assert [entry["history_index"] for entry in persisted] == [0, 0, 1, 1]
    assert all(set(entry) <= REFERENCE_KEYS | {"message"} for entry in persisted)


def test_reloaded_reference_round_trips():
    conversation = Conversation(conversation_id="c1", history=_expanded_pair())

    reloaded = Conversation.__table__.c.history.type.process_result_value(_persisted(conversation), None)

    assert [m.history_ref for m in reloaded] == [REF, REF]
    assert reloaded[1].message == ""  # nothing stored, nothing copied back
    assert reloaded[1].request_id == "turn-1"


def test_entries_without_history_ref_dump_unchanged():
    message = GeneratedMessage(role=ChatRole.ASSISTANT, message="hi", history_index=0, assistant_id="a1")

    persisted = _persisted(Conversation(conversation_id="c1", history=[message]))

    assert persisted == [message.model_dump()]
