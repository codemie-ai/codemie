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

"""Tests for ConversationService delete, edit, and clear operations on Assistant-only history entries."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

from codemie.core.constants import ChatRole
from codemie.core.models import UpdateAiMessageRequest
from codemie.rest_api.models.conversation import Conversation, GeneratedMessage, HistoryRef
from codemie.service.conversation_service import ConversationService


def _make_conversation() -> Conversation:
    now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
    conv = Conversation(
        id="c-ao-1",
        conversation_id="c-ao-1",
        user_id="u-1",
        initial_assistant_id="a-1",
        conversation_name="bg",
        history=[
            GeneratedMessage(
                role=ChatRole.USER,
                message="run build",
                history_index=0,
                date=now,
                history_ref=HistoryRef(kind="codeminion", ref="s-1:1"),
            ),
            GeneratedMessage(
                role=ChatRole.ASSISTANT,
                message="started",
                history_index=0,
                date=now,
                history_ref=HistoryRef(kind="codeminion", ref="s-1:1"),
            ),
            # Assistant-only background turn entry at history_index=1
            GeneratedMessage(
                role=ChatRole.ASSISTANT,
                message="build finished",
                history_index=1,
                date=now,
                history_ref=HistoryRef(kind="codeminion", ref="s-1:3"),
            ),
            GeneratedMessage(
                role=ChatRole.USER,
                message="thanks",
                history_index=2,
                date=now,
                history_ref=HistoryRef(kind="codeminion", ref="s-1:5"),
            ),
            GeneratedMessage(
                role=ChatRole.ASSISTANT,
                message="welcome",
                history_index=2,
                date=now,
                history_ref=HistoryRef(kind="codeminion", ref="s-1:5"),
            ),
        ],
    )
    return conv


def test_conversation_service_delete_edit_clear_assistant_only():
    conv = _make_conversation()

    # 1. Edit Assistant-only entry at history_index=1 (must not IndexError and must append only Assistant).
    with patch.object(Conversation, "update", return_value=conv):
        ConversationService.update_conversation_ai_message(
            conv, 1, UpdateAiMessageRequest(message="build finished (edited)", message_index=0)
        )
    idx1 = [m for m in conv.history if m.history_index == 1]
    assert len(idx1) == 2
    assert all(m.role == ChatRole.ASSISTANT for m in idx1)
    assert [m.message for m in idx1] == ["build finished", "build finished (edited)"]

    # Editing a second time on the Assistant-only entry also works.
    with patch.object(Conversation, "update", return_value=conv):
        ConversationService.update_conversation_ai_message(
            conv, 1, UpdateAiMessageRequest(message="build finished (v3)", message_index=1)
        )
    idx1 = [m for m in conv.history if m.history_index == 1]
    assert len(idx1) == 3
    assert idx1[-1].message == "build finished (v3)"

    # Editing a normal User+Assistant pair at history_index=0 still appends both User and Assistant.
    with patch.object(Conversation, "update", return_value=conv):
        ConversationService.update_conversation_ai_message(
            conv, 0, UpdateAiMessageRequest(message="started (edited)", message_index=0)
        )
    idx0 = [m for m in conv.history if m.history_index == 0]
    assert [m.role for m in idx0] == [ChatRole.USER, ChatRole.ASSISTANT, ChatRole.USER, ChatRole.ASSISTANT]
    assert idx0[-1].message == "started (edited)"

    # 2. Delete Assistant-only entry at history_index=1 tombstones its ref and renumbers index 2 -> 1.
    with (
        patch.object(Conversation, "update", return_value=conv),
        patch.object(Conversation, "update_conversation_assistants"),
        patch.object(
            Conversation, "add_history_tombstones", side_effect=lambda cid, refs: list(refs)
        ) as add_tombstones,
    ):
        ConversationService.remove_conversation_history_index(conv, 1)
    assert add_tombstones.called
    tombstoned = [item["ref"] for item in add_tombstones.call_args[0][1]]
    assert "s-1:3" in tombstoned
    remaining_indices = sorted({m.history_index for m in conv.history})
    assert remaining_indices == [0, 1]
    assert all(m.history_ref.ref != "s-1:3" for m in conv.history)

    # 3. Clear conversation history empties history cleanly.
    with (
        patch.object(ConversationService, "clear_conversation", return_value=conv),
        patch.object(Conversation, "update_conversation_assistants"),
    ):
        ConversationService.clear_conversation_history(conv)
    assert conv.history == []
