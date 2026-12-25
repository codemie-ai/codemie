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

"""Send a message to a conversation and stop its turn: ``POST /v1/conversations/{conversation_id}/messages`` and
``POST /v1/conversations/{conversation_id}/stop``.

One route for every kind of assistant, with no branch on the kind: the route picks the addressed assistant
(``assistant_id``, else the conversation's own) and hands the whole chat request to the turn sender of its type
(``turn_senders``: a CodeMinion's, else the default, the assistant chat). The sender starts the turn and the response
streams the generation's lines as NDJSON, one result a line (for the assistant chat, its ``StreamedGenerationResult``
lines as the assistant streaming response sends them, the last with ``last``). Access: the conversation owner with WRITE
(404 for a missing or foreign conversation, 403 without WRITE); the assistant's own checks follow.

Stop stops whoever is answering in the conversation (AR-4): every sender is asked to stop what it runs there (the
assistant chat's running turn, a CodeMinion's session), then what no sender covers is aborted as ``/abort`` does (one
stop function, review AR-1). A send while a live assistant turn runs in the conversation is 409 with
``details.reason`` ``turn_running`` (the default sender's refusal, review AR-9).
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from codemie.core.errors import ErrorDetailLevel
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import AssistantChatRequest, BaseResponse
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.routers.conversation._common import CONVERSATION_NOT_FOUND_MSG, close_lines
from codemie.rest_api.routers.conversation.events import STREAM_HEADERS
from codemie.rest_api.routers.conversation.streaming import stop_conversation_work
from codemie.rest_api.routers.utils import (
    NDJSON_MEDIA_TYPE,
    get_assistant_by_id_or_raise,
    own_conversation_for_write,
    raise_forbidden,
)
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.conversation import turn_senders
from codemie.service.conversation.turn_senders import TurnMessage

router = APIRouter()

NO_ASSISTANT_MSG = "The conversation has no assistant to send to"
NO_SENDER_MSG = "Sending is not available"


def _hide_stream_format(schema: dict[str, Any]) -> None:
    """The conversation stream is always NDJSON, so the inherited ``stream_format`` is not part of its contract."""
    for name in ("stream_format", "streamFormat"):
        schema.get("properties", {}).pop(name, None)


class ConversationMessageRequest(AssistantChatRequest):
    """The assistant chat request, plus the assistant it addresses. ``conversation_id`` is the path's; the response
    always streams (NDJSON; ``stream_format`` is ignored)."""

    model_config = ConfigDict(json_schema_extra=_hide_stream_format)

    assistant_id: str | None = Field(
        default=None, description="The assistant to send to; the conversation's own assistant when none"
    )


@router.post(
    "/conversations/{conversation_id}/messages",
    response_class=StreamingResponse,
    responses={
        200: {"content": {NDJSON_MEDIA_TYPE: {}}, "description": "The generation's lines, one JSON object each"}
    },
)
async def send_conversation_message(  # noqa: PLR0913 - explicit collaborators and keyword options, no natural parameter object
    raw_request: Request,
    conversation_id: str,
    body: ConversationMessageRequest,
    user: User = Depends(authenticate),  # noqa: B008 - FastAPI dependency injection
    include_tool_errors: bool = Query(False, description="Include tool error details in the response"),
    error_detail_level: ErrorDetailLevel = Query(ErrorDetailLevel.STANDARD, description="Error verbosity level"),  # noqa: B008 - FastAPI dependency injection
):
    """Send ``body.text`` to the conversation and stream the lines of the generation it starts."""
    conversation = await _writable_conversation(conversation_id, user)
    own = None if conversation.is_workflow_conversation else conversation.initial_assistant_id
    assistant_id = body.assistant_id or own
    if not assistant_id:
        raise ExtendedHTTPException(code=422, message=NO_ASSISTANT_MSG)
    assistant = await asyncio.to_thread(get_assistant_by_id_or_raise, assistant_id)
    sender = turn_senders.sender_for(assistant)
    if sender is None:
        raise ExtendedHTTPException(code=503, message=NO_SENDER_MSG)
    chat = AssistantChatRequest.model_validate(
        {
            **body.model_dump(exclude={"assistant_id"}, exclude_unset=True),
            "conversation_id": conversation_id,
            "stream": True,
            # The conversation stream is NDJSON; stream_format wins over an Accept: text/event-stream header.
            "stream_format": "ndjson",
            "background_task": False,
        }
    )
    lines = await sender.send(
        TurnMessage(
            conversation_id=conversation_id,
            assistant=assistant,
            user=user,
            chat=chat,
            request=raw_request,
            include_tool_errors=include_tool_errors,
            error_detail_level=error_detail_level,
        )
    )
    return StreamingResponse(
        lines, media_type=NDJSON_MEDIA_TYPE, headers=STREAM_HEADERS, background=BackgroundTask(close_lines, lines)
    )


STOPPED_MSG = "Conversation stopped"


class StopConversationRequest(BaseModel):
    """Optional body for ``POST /v1/conversations/{conversation_id}/stop``: ``scope="turn"`` cancels only the
    active foreground reply (keeping a CodeMinion sandbox and its background tasks alive), while ``scope="session"``
    (default) stops the entire session."""

    scope: Literal["session", "turn"] = "session"


@router.post("/conversations/{conversation_id}/stop", response_model=BaseResponse)
async def stop_conversation(
    raw_request: Request,
    conversation_id: str,
    body: StopConversationRequest | None = None,
    user: User = Depends(authenticate),  # noqa: B008 - FastAPI dependency injection
) -> BaseResponse:
    """Stop whoever is answering in the conversation; nothing running is no error. With ``scope="session"``
    (default, the same stop as ``/abort``) every sender stops what it runs there; with ``scope="turn"`` each sender
    that supports ``interrupt`` cancels only the active foreground turn. Then the rest is aborted (other generations,
    workflow executions, the in-progress entry marked interrupted); the first sender refusal is raised after all of
    it."""
    await _writable_conversation(conversation_id, user)
    scope: Literal["session", "turn"] = body.scope if body is not None else "session"
    await stop_conversation_work(conversation_id, user, raw_request, scope=scope)
    return BaseResponse(message=STOPPED_MSG)


async def _writable_conversation(conversation_id: str, user: User) -> Conversation:
    """The conversation's owner reference when ``user`` owns it and may WRITE it: 404 for a missing or foreign one,
    403 without WRITE (``own_conversation_for_write``, the rule the legacy routes' turn admission shares)."""
    conversation, writable = await asyncio.to_thread(own_conversation_for_write, conversation_id, user)
    if conversation is None:
        raise ExtendedHTTPException(
            code=status.HTTP_404_NOT_FOUND,
            message=CONVERSATION_NOT_FOUND_MSG,
            details=f"The conversation with ID [{conversation_id}] could not be found in the system.",
        )
    if not writable:
        raise_forbidden("write")
    return conversation
