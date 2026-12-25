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

"""The CodeMinion's share of the conversation's one turn (``conversation.turns``).

The bridge claims the conversation's turn row (``turns.claim_row_only``) with one stable id per conversation
(``turn_id_for``), in its own call before each delivery: start, continue, answer, message and the step after a decided
approval. A message during the CodeMinion's own turn claims the id it already holds, a no-op, and is queued by the
runtime as before. Another source's running turn refuses the claim (``TurnRunning``, 409 ``turn_running``).

A first message claims twice: before delivery (the 409 gate), and again right after its session and first
``user.message`` are written (``claim_after_insert``, the core's session inserted slot), so from then on the row is
alive and another source is refused. A takeover between the two is logged, never refused. The reconcile pass asks
``notice_gate`` before it writes a notice for a session in a conversation: another source's live turn defers it.

The id is constant per conversation, not per turn, so the row is never cleared at a turn's end: ``turns.clear`` matches
by id and could not tell the ending turn from the next one already claimed under the same id. Nothing clears it here:
not ingest, not a turn boundary, not the deciding transaction. The row is released by its liveness (``turn_alive``):
a live session (``POLLABLE_STATES``) with an open opener. The next claim of any source asks it and takes over a row
that is not running; while an opener is open the row keeps blocking other sources.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.repository.codeminions_lease_repository import POLLABLE_STATES
from codemie.repository.codeminions_turn_boundaries import open_openers
from codemie.rest_api.models.codeminions import CodeMinionsSession
from codemie.service.codeminions_chat.feed_minion_source import MINION_SOURCE
from codemie.service.conversation import turns
from codemie.service.conversation.turns import TurnRow, TurnRunning

# The namespace of the CodeMinion's turn ids (uuid5 of the conversation id); fixed, so every pod derives the same id.
_TURN_NAMESPACE = uuid.UUID("6f0e2a54-8b7d-4c1e-9a3f-2d5b7c9e1f40")

_S = CodeMinionsSession


def turn_id_for(conversation_id: str) -> str:
    """The CodeMinion's one turn id in the conversation: the same for every delivery and on every pod."""
    return str(uuid.uuid5(_TURN_NAMESPACE, conversation_id))


def claim(conversation_id: str) -> None:
    """Claim the conversation's turn row for the CodeMinion (blocking). The id it already holds is a no-op; a row
    that is not running is taken over; ``TurnRunning`` while another live turn holds it. A conversation with no row
    runs unclaimed, as the assistant's legacy routes do."""
    try:
        turns.claim_row_only(conversation_id, turn_id_for(conversation_id), MINION_SOURCE)
    except LookupError:
        return


def claim_after_insert(conversation_id: str, session_id: str) -> None:
    """The second claim of a first message, right after its session and first ``user.message`` are written. A row
    another source took over since the pre-delivery claim and still runs is logged (conversation, session, holding
    source) and the message goes on."""
    try:
        claim(conversation_id)
    except TurnRunning:
        holder = turns.read(conversation_id).source
        logger.warning(
            f"CodeMinion turn of conversation {conversation_id} (session {session_id}) was taken over before its "
            f"session was written; holding source {holder}"
        )


def claim_for_background(conversation_id: str, session_id: str) -> None:
    """Best-effort claim of the conversation's turn row when a background turn starts. A row held by another live
    source is logged and the background turn continues without raising."""
    try:
        claim(conversation_id)
    except TurnRunning:
        holder = turns.read(conversation_id).source
        logger.warning(
            f"CodeMinion background turn of conversation {conversation_id} (session {session_id}) could not claim "
            f"turn row; holding source {holder}"
        )


def notice_gate(conversation_id: str) -> bool:
    """The reconcile pass's gate before a notice: claim the row; False (defer) while another source's turn runs."""
    try:
        claim(conversation_id)
    except TurnRunning:
        return False
    return True


def turn_alive(row: TurnRow) -> bool:
    """Whether the CodeMinion's turn on ``row`` still runs: the conversation's session is in a polled state
    (``POLLABLE_STATES``) and has an open turn opener (``open_openers``, the session's turn pairing). The owner lease
    plays no part. Otherwise the next claim takes the row over."""
    with get_session() as db:
        session_id = db.execute(
            select(_S.id).where(_S.conversation_id == row.conversation_id, _S.state.in_(POLLABLE_STATES))
        ).scalar()
        return session_id is not None and bool(open_openers(db, session_id))


def register() -> None:
    """Judge the CodeMinion's turns with ``turn_alive`` (idempotent)."""
    turns.register_liveness(MINION_SOURCE, turn_alive)
