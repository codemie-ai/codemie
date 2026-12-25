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

import asyncio
import queue
from typing import Literal

from fastapi import APIRouter, Depends, Request, status
from starlette.responses import StreamingResponse

from codemie.configs import logger
from codemie.core.ability import Ability, Action
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import (
    BaseResponse,
)
from codemie.rest_api.models.conversation import (
    Conversation,
)
from codemie.rest_api.routers.conversation._common import CONVERSATION_NOT_FOUND_MSG, refuse_before_expansion
from codemie.rest_api.routers.utils import raise_access_denied, NDJSON_MEDIA_TYPE
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.assistant.tool_output_visibility import is_any_hidden, strip_stream
from codemie.service.conversation import turn_senders, turns
from codemie.service.generation_manager import GenerationManager
from codemie.service.workflow_execution.workflow_execution_service import WorkflowExecutionService


router = APIRouter()


CONVERSATION_ABORTED_SUCCESS_MSG = "Conversation generation aborted successfully"
LIVE_STREAM_QUEUE_TIMEOUT_SECONDS = 60.0


@router.post(
    "/conversations/{conversation_id}/abort",
    response_model=BaseResponse,
)
async def abort_conversation_generation(
    raw_request: Request, conversation_id: str, user: User = Depends(authenticate)
) -> BaseResponse:
    """
    Abort conversation generation by ID: the same stop as ``/stop`` (``stop_conversation_work``).
    """
    refuse_before_expansion(conversation_id, user, Action.WRITE, lambda: raise_access_denied("edit"))
    conversation = await asyncio.to_thread(Conversation.find_by_id, conversation_id)
    if not conversation:
        raise ExtendedHTTPException(
            code=status.HTTP_404_NOT_FOUND,
            message=CONVERSATION_NOT_FOUND_MSG,
            details=f"Conversation {conversation_id} was not found.",
        )

    if not Ability(user).can(Action.WRITE, conversation):
        raise_access_denied("edit")

    await stop_conversation_work(conversation_id, user, raw_request, conversation)
    return BaseResponse(message=CONVERSATION_ABORTED_SUCCESS_MSG)


async def _stop_sender(
    sender: turn_senders.TurnSender,
    conversation_id: str,
    user: User,
    request: Request,
    scope: Literal["session", "turn"],
) -> None:
    if scope == "turn":
        interrupt = getattr(sender, "interrupt", None)
        if interrupt is not None:
            await interrupt(conversation_id, user, request)
            return
    await sender.stop(conversation_id, user, request)


async def stop_conversation_work(
    conversation_id: str,
    user: User,
    request: Request,
    conversation: Conversation | None = None,
    *,
    scope: Literal["session", "turn"] = "session",
) -> None:
    """Stop whoever answers in the conversation; the one stop of ``/stop`` and ``/abort`` (review AR-1).

    Every turn sender is asked first: with ``scope="session"`` (default), each sender stops what it runs in the
    conversation (the assistant's server-side turns are flagged and stop on their pods; a CodeMinion's session stops);
    with ``scope="turn"``, senders that expose ``interrupt`` cancel only the active foreground turn (falling back to
    ``stop`` otherwise). Then what no sender covers: this pod's other generations of the conversation (a turn started
    on the routes kept for API clients; the server-side turns are left to their own flag), the conversation's workflow
    executions, and an in-progress last history entry marked interrupted. The first sender refusal is raised after all
    of it ran. Access is the caller's.
    """
    refused: ExtendedHTTPException | None = None
    for sender in turn_senders.all_senders():
        try:
            await _stop_sender(sender, conversation_id, user, request, scope)
        except ExtendedHTTPException as exc:
            refused = refused or exc
    await asyncio.to_thread(_abort_the_rest, conversation_id, user, conversation)
    if refused is not None:
        raise refused


def _abort_the_rest(conversation_id: str, user: User, conversation: Conversation | None) -> None:
    aborted = GenerationManager().abort(conversation_id, skip=turns.owned_here().keys())
    logger.info(f"Explicitly aborted conversation generation for id={conversation_id}, aborted={aborted}")

    try:
        aborted_executions, failed_executions = WorkflowExecutionService.abort_by_conversation_id(conversation_id, user)
        logger.info(
            f"Aborted {aborted_executions} workflow execution(s), failed to abort {failed_executions}, "
            f"for conversation id={conversation_id}"
        )
    except Exception as wf_exc:
        logger.error(f"Error aborting workflow executions for conversation {conversation_id}: {str(wf_exc)}")

    try:
        from codemie.rest_api.models.base import ConversationStatus

        conversation = conversation or Conversation.find_by_id(conversation_id)
        if conversation is not None and conversation.history:
            last_msg = conversation.history[-1]
            if last_msg.in_progress:
                last_msg.in_progress = False
                last_msg.status = ConversationStatus.INTERRUPTED.value
                conversation.update()
                logger.info(f"Marked conversation {conversation_id} last message as INTERRUPTED in DB.")
    except Exception as update_exc:
        logger.error(f"Error marking conversation as aborted in DB: {str(update_exc)}")


def empty_stream():
    yield from ()


def _format_chunk(chunk: str) -> str:
    return chunk if chunk.endswith("\n") else f"{chunk}\n"


def _drain_live_stream(gen, sub_queue, conversation_id):
    while True:
        try:
            item = sub_queue.get(timeout=LIVE_STREAM_QUEUE_TIMEOUT_SECONDS)
            if item is StopIteration:
                break
            if isinstance(item, BaseException):
                logger.error(f"Stream error for conversation {conversation_id}: {item}")
                break
            yield _format_chunk(item)
        except queue.Empty:
            if gen.is_closed():
                break


def stream_generator(gen, history_snapshot, sub_queue, is_closed, conversation_id):
    try:
        for chunk in history_snapshot:
            yield _format_chunk(chunk)

        if not is_closed:
            yield from _drain_live_stream(gen, sub_queue, conversation_id)
    finally:
        gen.unsubscribe(sub_queue)


@router.get(
    "/conversations/{conversation_id}/stream",
    response_class=StreamingResponse,
)
def get_conversation_stream(
    conversation_id: str,
    user: User = Depends(authenticate),
) -> StreamingResponse:
    """
    Subscribe to the live streaming response of an ongoing generation for a conversation.
    Replays all chunks generated so far, then yields live chunks as they arrive.
    """
    refuse_before_expansion(conversation_id, user, Action.READ, lambda: raise_access_denied("view"))
    conversation = Conversation.find_by_id(conversation_id)
    if not conversation:
        raise ExtendedHTTPException(
            code=status.HTTP_404_NOT_FOUND,
            message=CONVERSATION_NOT_FOUND_MSG,
            details=f"Conversation {conversation_id} was not found.",
        )

    if not Ability(user).can(Action.READ, conversation):
        raise_access_denied("view")

    gen = GenerationManager().get_generator(conversation_id)
    # A stream handle (an A2A or hedged turn) stands in for a generator and has no live stream to replay.
    if not gen or not hasattr(gen, "subscribe"):
        return StreamingResponse(empty_stream(), media_type=NDJSON_MEDIA_TYPE)

    history_snapshot, sub_queue, is_closed = gen.subscribe()
    body = stream_generator(gen, history_snapshot, sub_queue, is_closed, conversation_id)
    # Workflow calls are out of scope (see spec); also, initial_assistant_id is a WorkflowConfig id
    # there, not an assistant id. A single live turn can't be attributed to one assistant from here
    # (handoffs reorder assistant_ids mid-conversation), so hide if any assistant on this conversation hides.
    if not conversation.is_workflow_conversation and is_any_hidden(
        (conversation.assistant_ids or []) + [conversation.initial_assistant_id]
    ):
        body = strip_stream(body)
    return StreamingResponse(
        body,
        media_type=NDJSON_MEDIA_TYPE,
    )
