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

"""The conversation detail's assistant entry carries ``supports_files`` for a CodeMinion assistant (EPMCDME-18557,
decision 4): true before any session exists, the binding's capability after. Other assistants carry no value."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from codemie.rest_api.models.assistant import AssistantType
from codemie.rest_api.routers.conversation import retrieval

RETRIEVAL = "codemie.rest_api.routers.conversation.retrieval"
CONVERSATION_ID = "conv-1"


def _assistant(assistant_type: AssistantType) -> SimpleNamespace:
    return SimpleNamespace(
        id="a-1",
        type=assistant_type,
        name="Minion",
        icon_url=None,
        context=None,
        conversation_starters=[],
        hide_tool_outputs=False,
        toolkits=[],
    )


def _details(assistant_type: AssistantType, takes_files: bool) -> tuple[object, MagicMock]:
    conversation = SimpleNamespace(is_workflow_conversation=False, assistant_ids=["a-1"], assistant_data=None)
    with (
        patch(f"{RETRIEVAL}.Assistant") as assistant_class,
        patch(f"{RETRIEVAL}.sandbox_takes_files", return_value=takes_files) as takes,
    ):
        assistant_class.get_by_ids.return_value = [_assistant(assistant_type)]
        retrieval._enrich_conversation_with_assistant_or_workflow_data(conversation, CONVERSATION_ID, MagicMock())
    return conversation.assistant_data[0], takes


def test_a_codeminion_assistant_carries_the_sandbox_capability_of_the_conversation():
    detail, takes = _details(AssistantType.CODEMINION, takes_files=False)

    assert detail.supports_files is False
    takes.assert_called_once_with(CONVERSATION_ID)


def test_a_codeminion_assistant_with_a_file_taking_sandbox_supports_files():
    detail, _ = _details(AssistantType.CODEMINION, takes_files=True)

    assert detail.supports_files is True


def test_an_assistant_that_is_not_a_codeminion_carries_no_supports_files_value():
    detail, takes = _details(AssistantType.CODEMIE, takes_files=False)

    assert detail.supports_files is None
    takes.assert_not_called()
