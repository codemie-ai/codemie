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

"""The CodeMinion kind of a conversation decision: an approval of a sandbox action, a group of its own.

A CodeMinion approval is a ``conversation_decisions`` row like an assistant call (``ApprovalService.request`` writes
it); the conversation's ``DecisionService`` shows and decides it with no branch on the kind. These hooks are all that
is CodeMinion here. The kind follows the CodeMinions flag at call time: while it is off its rows are neither shown nor
decided. ``on_group_complete`` runs ``approvals.decided_in`` in the deciding transaction only (the session must be
live; an approval gets its expiry; ``approval.decided`` is appended) and returns nothing: the sender's
``continue_after`` sends the ``session.approval`` notice and resumes a suspended session after the decide response is
sent, and the reconcile pass recovers a lost one. A session that has ended refuses the decision (409); its pending
approvals are closed by the next touch of the session.
"""

from __future__ import annotations

from sqlmodel import Session

from codemie.configs.logger import logger
from codemie.repository.conversation_decision_repository import CLOSED_BY_RESET
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource
from codemie.service.codeminions import feature
from codemie.service.codeminions.approvals import (
    ApprovalConflict,
    ApprovalNotFound,
    decided_in,
)
from codemie.service.codeminions.sessions.events import BackendEventRefused
from codemie.service.codeminions.sessions.refusals import StaleAfterReset
from codemie.service.conversation.decisions import DecisionNotPending

MINION_DECISIONS = DecisionSource.CODEMINION.value


class MinionDecisionHooks:
    """The ``codeminion`` kind's hooks."""

    display_name = "CodeMinion"

    def enabled(self) -> bool:
        return feature.codeminions_enabled_fresh()

    def on_group_complete(self, db: Session, group: list[ConversationDecision]) -> None:
        [row] = group
        try:
            decided_in(db, row)
        except (ApprovalConflict, ApprovalNotFound, BackendEventRefused) as exc:  # ended, revoked, gone or refused
            logger.info(f"CodeMinions approval decision refused: approval={row.id} error={type(exc).__name__}")
            raise DecisionNotPending("The decision is no longer pending") from exc

    def not_pending_reason(self, row: ConversationDecision) -> str | None:
        """A decision a Clear of the chat closed is stale, not just closed."""
        return StaleAfterReset.reason if row.decided_by == CLOSED_BY_RESET else None
