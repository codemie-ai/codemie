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

"""The assistant kind of a conversation decision: a shown call of a tool-call pause.

Always on (spec Part 3, AR-11): registered from app start-up, outside the CodeMinions wiring, and blind to its flag.
A pause is one group of ``conversation_decisions`` rows (``ConversationCheckpointService.write_pause``). Once the last
of them is decided the decide outcome is ``group_complete`` and the route continues the turn through the sender's
``continue_after``, which consumes the decisions recorded on the rows. The hooks return no follow-up; a same-action
repeat on a complete pause not yet used (its resume failed to start, or was lost with its pod) continues the same way,
and the use is single (``ConversationCheckpointService.consume``), so a second resume finds nothing and runs nothing.
"""

from __future__ import annotations

from sqlmodel import Session

from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource
from codemie.service.conversation import decisions

ASSISTANT_DECISIONS = DecisionSource.ASSISTANT.value


class AssistantDecisionHooks:
    """The ``assistant`` kind's hooks: always on; a complete pause continues through ``continue_after``."""

    display_name = "Assistant"

    def enabled(self) -> bool:
        return True

    def on_group_complete(self, db: Session, group: list[ConversationDecision]) -> None:  # noqa: ARG002  # NOSONAR - signature fixed by the SourceHooks Protocol
        return None


def register() -> None:
    """Register the ``assistant`` hooks; calling it again replaces the entry."""
    decisions.register(ASSISTANT_DECISIONS, AssistantDecisionHooks())
