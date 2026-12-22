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

from collections.abc import AsyncIterator, Callable

from codemie.core.ability import Ability, Action
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.security.user import User
from codemie.service.assistant.tool_output_visibility import strip_history_for_conversation
from codemie.service.monitoring.conversation_monitoring_service import ConversationMonitoringService


conversation_monitoring_service = ConversationMonitoringService()


CONVERSATION_NOT_FOUND_MSG = "Conversation not found"


async def close_lines(lines: AsyncIterator[str]) -> None:
    """Close a turn's streamed lines once their response ended, also when the client went before the body was read
    (a never-read stream ends its turn only on its close). The response's background task."""
    close = getattr(lines, "aclose", None)
    if close is not None:
        await close()


def refuse_before_expansion(conversation_id: str, user: User, action: Action, deny: Callable[[], None]) -> None:
    """Check ``action`` on the raw row (``find_owner_ref``: id and owner, no history) and call ``deny`` when it fails.

    Runs before any expanding load (``Conversation.find_by_id`` / ``get_by_id`` / the history slice): expansion reads
    session events and writes the fold cache, so it must never run for a conversation the user may not touch. A
    missing row is left to the route's own not-found handling.
    """
    ref = Conversation.find_owner_ref(conversation_id)
    if ref is not None and not Ability(user).can(action, ref):
        deny()


def initial_assistant_type(conversation: Conversation | None) -> str | None:
    """The type value of the assistant the chat was created with (``initial_assistant_id``, never rewritten after
    creation); None for a chat with none, a workflow's or one whose assistant is gone."""
    assistant_id = getattr(conversation, "initial_assistant_id", None)
    try:
        assistant = Assistant.find_by_id(assistant_id) if assistant_id else None
    except KeyError:  # a virtual (IDE) assistant or a workflow id has no assistant row
        assistant = None
    value = getattr(assistant, "type", None)
    return getattr(value, "value", value)


def _with_stripped_history(conversation: Conversation) -> Conversation:
    """Copy of the conversation with hidden-assistant thoughts removed. Never persist the copy."""
    if not conversation:
        return conversation
    return conversation.model_copy(update={"history": strip_history_for_conversation(conversation)})
