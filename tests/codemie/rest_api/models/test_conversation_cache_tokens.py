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

"""Provider prompt-cache token counts on the messages of a saved chat turn."""

from codemie.rest_api.models.conversation import ChatTurnData, Conversation


def a_chat_turn(**overrides) -> ChatTurnData:
    fields = {
        "user_query": "User Msg",
        "user_query_raw": "User Msg",
        "assistant_id": "assistant-id",
        "assistant_response": "AI Msg",
        "thoughts": [],
        "history_index": 0,
        "time_elapsed": 0.0,
        "input_tokens": 5141,
        "output_tokens": 6,
        "file_names": [],
        "money_spent": 0.0,
    }
    fields.update(overrides)
    return ChatTurnData(**fields)


def saved_messages(turn: ChatTurnData) -> dict:
    """The turn's user and assistant messages exactly as GET /v1/conversations/{id} returns them."""
    conversation = Conversation(conversation_id="test_id", history=[])
    conversation.update_chat_history(turn, project="test-project")
    user, assistant = conversation.history[-2:]
    return {"user": user.model_dump(by_alias=True), "assistant": assistant.model_dump(by_alias=True)}


class TestAssistantMessageCacheTokens:
    def test_carries_the_cache_read_and_write_counts(self):
        assistant = saved_messages(a_chat_turn(cache_read_input_tokens=5131, cache_creation_input_tokens=8))[
            "assistant"
        ]

        assert assistant["cacheReadInputTokens"] == 5131
        assert assistant["cacheCreationInputTokens"] == 8

    def test_reports_zero_when_nothing_was_cached(self):
        assistant = saved_messages(a_chat_turn())["assistant"]

        assert assistant["cacheReadInputTokens"] == 0
        assert assistant["cacheCreationInputTokens"] == 0


class TestUserMessageCacheTokens:
    def test_has_no_cache_counts(self):
        user = saved_messages(a_chat_turn(cache_read_input_tokens=5131, cache_creation_input_tokens=8))["user"]

        assert user["cacheReadInputTokens"] is None
        assert user["cacheCreationInputTokens"] is None
