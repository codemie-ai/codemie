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
"""The CodeMinion's part of a chat's Clear (``DELETE /v1/conversations/{id}/history``).

It runs in the Clear's own database transaction (``ConversationService.clear_conversation``), before the history is
emptied, and commits nothing: a Clear is all of it or none. The chat's session row is locked ``FOR UPDATE``; its reset
epoch is bumped (a Clear's number, the fence of the inputs and agent message ids) and the host's reset is owed, never
sent. A host that holds an agent (``host_holds_agent``: its newest ``agent.state`` is ``work``) gets the epoch's first
``session.interrupt`` and ``session.reset`` rows here; a pass that finds none (a Clear during a reconnect or a step)
writes them later. A sleeping or woken host gets none: delivery writes the reset ahead of its next input. The
approvals pending, or approved and not yet used, before the Clear are closed (a later decision on one is stale, and an
approval cannot be consumed after the Clear), the queued inputs and every earlier reset or interrupt row are lost, so
a woken host gets none of them. A chat with no session has nothing to end:
the participant returns.
"""

from __future__ import annotations

from sqlalchemy import func, update
from sqlmodel import Session, select

from codemie.service.codeminions.quota import pending_answers
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.repository.codeminions_session_repository import lock_conversation_session_in
from codemie.repository.conversation_decision_repository import CLOSED_BY_RESET, ConversationDecisionRepository
from codemie.rest_api.models.codeminions import CodeMinionsSession
from codemie.rest_api.models.conversation import Conversation
from codemie.service.codeminions.channel.outbox import epoch_reset_message_id, host_holds_agent
from codemie.service.codeminions.channel.pending_reset import insert_reset_rows
from codemie.service.codeminions.channel.reset_marks import OWED_RESET, newest_ordinal
from codemie.service.feed_wake import mark, session_key

_S = CodeMinionsSession


class CodeMinionClear:
    """The clear participant of a chat that has a CodeMinion session; any other chat has none and is left alone."""

    def clear_in(self, db: Session, conversation: Conversation) -> None:
        """Lock order as the code takes it: the conversation's session-create advisory lock (serializing with the
        first session insert even when no session row exists yet), the session row (``FOR UPDATE``), the pending
        decisions (executions), the outbox rows; the caller then locks the conversation row. The binding row and the
        event counter row are not taken (the newest event ordinal is read without a lock)."""
        lock_conversation_session_in(db, conversation.id)
        session_id = db.exec(select(_S.id).where(_S.conversation_id == conversation.id).with_for_update()).first()
        if session_id is None:
            return
        db.exec(
            update(_S)
            .where(_S.id == session_id)
            .values(
                reset_epoch=func.coalesce(_S.reset_epoch, 0) + 1,
                reset_seq=newest_ordinal(db, session_id),
                reset_owed=OWED_RESET,  # from NULL, ``reset`` or ``start``: a new Clear owes the whole reset again
            )
            .execution_options(synchronize_session=False)
        )
        ConversationDecisionRepository.cancel_pending_in(
            db, CLOSED_BY_RESET, session_id=session_id, include_approved=True
        )
        pending_answers.drop(db, session_id)
        outbox_repo.lose_inputs(db, session_id)
        outbox_repo.lose_reset_rows(db, session_id)
        row = db.exec(select(_S).where(_S.id == session_id).execution_options(populate_existing=True)).one()
        if host_holds_agent(db, row):  # a sleeping or woken host waits for its first input (S1)
            epoch = row.reset_epoch or 0
            insert_reset_rows(db, session_id, epoch_reset_message_id(session_id, epoch, 0), True, epoch)
        mark(db, session_key(session_id))
