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

"""Registry of the clear participants of ``DELETE /v1/conversations/{id}/history``.

``ConversationService.clear_conversation`` clears every chat in ONE database transaction. What a kind of chat has more
to end than its history (a workflow chat's executions, a CodeMinion's agent session) is done by a participant found
here: ``clear_in(db, conversation)`` runs in the clear's own session, before the history is emptied, and never commits.
A chat that no participant selects (a regular assistant chat) has only its history cleared.

The conversation side owns the registry and imports no product code; the product that owns a kind of chat fills it at
start-up. Participants run in registration order, which is the lock order of the clear.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from sqlmodel import Session

    from codemie.rest_api.models.conversation import Conversation


class ClearParticipant(Protocol):
    """The kind-specific part of a Clear, done in the clear's transaction."""

    def clear_in(self, db: Session, conversation: Conversation) -> None:
        """End what the chat has besides its history, using ``db``; never commit."""
        ...


_PARTICIPANTS: dict[str, tuple[Callable[[Conversation], bool], ClearParticipant]] = {}


def register(name: str, applies: Callable[[Conversation], bool], participant: ClearParticipant) -> None:
    """Register (or replace, keeping its place) the participant ``name`` for the chats ``applies`` accepts."""
    _PARTICIPANTS[name] = (applies, participant)


def participants_for(conversation: Conversation) -> list[ClearParticipant]:
    """The participants that apply to ``conversation``, in registration order; empty for a regular chat."""
    return [participant for applies, participant in _PARTICIPANTS.values() if applies(conversation)]
