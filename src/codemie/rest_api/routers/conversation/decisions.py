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

"""Decide one pending decision of a conversation: ``POST /v1/conversations/{conversation_id}/decisions``.

Always on; one decide path for every kind (``DecisionService``), and the route never branches on the kind: the
conversation owner with WRITE on the conversation (checked first, for every kind), then READ on the assistant that
asked; what a kind adds is its hooks'. An item id grants nothing: the item's conversation comes from its stored row,
and one that is not this conversation is 404.

The answer is NDJSON, as ``/messages``: first the ack, a ``StreamedGenerationResult`` with empty text and
``context.decision`` (the item after the decision); then, when the decision completed its pause group
(``DecideOutcome.group_complete``), the lines of the turn the requesting assistant's sender continues
(``continue_after``, AC9, AC19), the last with ``last``. The ack claims ``last`` only when nothing follows it. A live
turn in the conversation is 409 ``turn_running`` before anything is recorded; once the decision is recorded every
failure to continue is a line after the ack: a claim race lost (``turn_running``, a same-action repeat runs it again)
or a refused or failed resume (``resume_refused``, AC18). The turn is claimed and its resume started before the
response is returned (AR-10); the response closes the continued lines when it ends. A sender without
``continue_after`` streams nothing here.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Literal, NoReturn

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from codemie.chains.base import StreamedGenerationResult
from codemie.configs.logger import logger
from codemie.core.ability import Ability, Action
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.routers.conversation._common import CONVERSATION_NOT_FOUND_MSG, close_lines
from codemie.rest_api.routers.conversation.events import STREAM_HEADERS
from codemie.rest_api.routers.utils import NDJSON_MEDIA_TYPE, raise_forbidden
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.conversation import turn_senders, turns
from codemie.service.conversation.decisions import (
    DecideOutcome,
    DecisionContext,
    DecisionItemNotFound,
    DecisionNotPending,
    DecisionService,
    PendingDecision,
)
from codemie.service.conversation.turns import TURN_RUNNING_MSG, TURN_RUNNING_REASON, TurnRunning

router = APIRouter()

DECISION_NOT_FOUND_MSG = "Decision not found"
DECISION_NOT_PENDING_MSG = "The decision is no longer pending"
RESUME_REFUSED = "resume_refused"


class DecideRequest(BaseModel):
    """One decision; ``scope`` is ``once`` only (a decision covers the one call)."""

    item_id: str
    action: Literal["allow", "deny"]
    scope: Literal["once"] = "once"


def _decision_not_found(item_id: str) -> NoReturn:
    raise ExtendedHTTPException(
        code=status.HTTP_404_NOT_FOUND,
        message=DECISION_NOT_FOUND_MSG,
        details=f"The decision [{item_id}] could not be found in this conversation.",
    )


@router.post(
    "/conversations/{conversation_id}/decisions",
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {NDJSON_MEDIA_TYPE: {}},
            "description": "The ack line (context.decision), then the resumed turn's lines, one JSON object each",
        }
    },
)
async def decide(
    raw_request: Request,
    conversation_id: str,
    body: DecideRequest,
    user: User = Depends(authenticate),  # noqa: B008 - FastAPI dependency injection
):
    """Allow or deny one pending item of the conversation and stream the ack, then the turn it continues. 404 for a
    missing or foreign conversation, an unknown item or one of another conversation; 403 without conversation WRITE
    or assistant READ; 409 ``turn_running`` while a live turn runs in the conversation; 409 when the item is no longer
    pending, except a same-action repeat on a decision not yet used (which continues the turn again when its group is
    complete); 409 for an assistant item outside the conversation's current new-form pause group (no pause, a legacy
    pause, which resumes only through the legacy resume route, or another group)."""
    conversation = await asyncio.to_thread(Conversation.find_owner_ref, conversation_id)
    if conversation is None or not conversation.is_owned_by(user):
        raise ExtendedHTTPException(
            code=status.HTTP_404_NOT_FOUND,
            message=CONVERSATION_NOT_FOUND_MSG,
            details=f"The conversation with ID [{conversation_id}] could not be found in the system.",
        )
    if not Ability(user).can(Action.WRITE, conversation):
        raise_forbidden("write")
    service = DecisionService()
    item = await asyncio.to_thread(service.resolve, body.item_id)
    if item is None or item.conversation_id != conversation.id:
        _decision_not_found(body.item_id)
    assistant = await asyncio.to_thread(Assistant.find_by_id, item.assistant_id) if item.assistant_id else None
    if assistant is None:
        _decision_not_found(body.item_id)
    if not Ability(user).can(Action.READ, assistant):
        raise_forbidden("view")
    if await asyncio.to_thread(_turn_running, conversation.id, item.source):
        raise ExtendedHTTPException(
            code=status.HTTP_409_CONFLICT, message=TURN_RUNNING_MSG, details={"reason": TURN_RUNNING_REASON}
        )
    try:
        outcome = await asyncio.to_thread(service.decide, item, body.action, user.id)
    except DecisionNotPending as exc:
        reason = await asyncio.to_thread(service.not_pending_reason, item)
        raise ExtendedHTTPException(
            code=status.HTTP_409_CONFLICT,
            message=DECISION_NOT_PENDING_MSG,
            details={"reason": reason} if reason else None,
        ) from exc
    except DecisionItemNotFound:
        _decision_not_found(body.item_id)
    lines, failure = await _continue(outcome, assistant, DecisionContext(user, raw_request, conversation.id))
    return StreamingResponse(
        _answer(outcome.item, lines, failure),
        media_type=NDJSON_MEDIA_TYPE,
        headers=STREAM_HEADERS,
        background=None if lines is None else BackgroundTask(close_lines, lines),
    )


def _turn_running(conversation_id: str, item_source: str) -> bool:
    """Whether a live turn refuses the decision: not when it is the item's own source's turn and that source decides
    during its own turn."""
    row = turns.read(conversation_id)
    if row.turn_id is None or not turns.alive(row):
        return False
    return not (row.source == item_source and turn_senders.decides_during_own_turn(item_source))


async def _continue(
    outcome: DecideOutcome, assistant: Assistant, context: DecisionContext
) -> tuple[AsyncIterator[str] | None, dict | None]:
    """Start the continuation of a completed group (claim and resume start, before the response: AR-10): its lines,
    or the line that ends the answer instead when the decision is recorded but the turn does not continue."""
    if not outcome.group_complete:
        return None, None
    continue_after = getattr(turn_senders.sender_for(assistant), "continue_after", None)
    if continue_after is None:
        return None, None
    try:
        return await continue_after(outcome, context), None
    except TurnRunning:
        return None, {"execution_error": TURN_RUNNING_REASON, "last": True}
    except ExtendedHTTPException as exc:
        details = {"code": exc.code, "message": exc.message}
        return None, {"execution_error": RESUME_REFUSED, "error_details": details, "last": True}
    except Exception as exc:  # noqa: BLE001 - the decision is recorded: any failure to continue is a line after the ack
        logger.warning(f"Decision recorded but its turn did not continue: {type(exc).__name__}")
        return None, {"execution_error": RESUME_REFUSED, "last": True}


async def _answer(item: PendingDecision, lines: AsyncIterator[str] | None, failure: dict | None) -> AsyncIterator[str]:
    """The ack, ``last`` only when nothing follows it; then the continued turn's lines or the failure line."""
    ack = StreamedGenerationResult(generated="", context={"decision": item.model_dump(mode="json")})
    ack.last = lines is None and failure is None
    try:
        yield ack.model_dump_json(exclude_none=True) + "\n"
        if failure is not None:
            yield json.dumps(failure) + "\n"
        if lines is None:
            return
        async for line in lines:
            yield line
    finally:
        if lines is not None:
            await close_lines(lines)
