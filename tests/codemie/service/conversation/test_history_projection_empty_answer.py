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


"""Stored empty-answer failures are not replayed to the model (EPMCDME-17344)."""

import pytest

from codemie.configs import config
from codemie.core.constants import ChatRole
from codemie.rest_api.models.conversation import Conversation, GeneratedMessage
from codemie.service.conversation.history_projection_service import (
    NATIVE_TOOLS_MODE,
    PLAIN_CHAT_MODE,
    ConversationHistoryProjectionService,
)


def _conversation(failed_message: str = config.AGENT_MSG_EMPTY_ANSWER, failed_status: str = "error") -> Conversation:
    return Conversation(
        conversation_id="conv-1",
        history=[
            GeneratedMessage(role=ChatRole.USER, message="First question", history_index=0),
            GeneratedMessage(role=ChatRole.ASSISTANT, message="First answer", history_index=0, status="success"),
            GeneratedMessage(role=ChatRole.USER, message="Second question", history_index=1),
            GeneratedMessage(role=ChatRole.ASSISTANT, message=failed_message, history_index=1, status=failed_status),
            GeneratedMessage(role=ChatRole.USER, message="Third question", history_index=2),
            GeneratedMessage(role=ChatRole.ASSISTANT, message="Third answer", history_index=2, status="success"),
        ],
    )


def _contents(mode: str, conversation: Conversation) -> list[str]:
    messages = ConversationHistoryProjectionService.build_for_request(conversation, mode)
    return [m.content for m in messages]


@pytest.mark.parametrize("mode", [PLAIN_CHAT_MODE, NATIVE_TOOLS_MODE])
def test_failed_empty_answer_pair_is_skipped_and_earlier_turns_kept(mode):
    contents = _contents(mode, _conversation())

    assert contents == ["First question", "First answer", "Third question", "Third answer"]


@pytest.mark.parametrize("mode", [PLAIN_CHAT_MODE, NATIVE_TOOLS_MODE])
def test_other_error_turn_is_still_replayed(mode):
    contents = _contents(mode, _conversation(failed_message=config.AGENT_MSG_TIMEOUT))

    assert config.AGENT_MSG_TIMEOUT in contents
    assert "Second question" in contents


@pytest.mark.parametrize("mode", [PLAIN_CHAT_MODE, NATIVE_TOOLS_MODE])
def test_empty_answer_text_with_success_status_is_still_replayed(mode):
    contents = _contents(mode, _conversation(failed_status="success"))

    assert "Second question" in contents


def test_to_chat_history_skips_failed_pair():
    messages = _conversation().to_chat_history()

    assert [m.message for m in messages] == ["First question", "First answer", "Third question", "Third answer"]


def test_failure_replaced_by_later_answer_at_same_index_is_replayed():
    conversation = _conversation()
    conversation.history.append(
        GeneratedMessage(role=ChatRole.ASSISTANT, message="Recovered", history_index=1, status="success")
    )

    assert "Recovered" in _contents(PLAIN_CHAT_MODE, conversation)
