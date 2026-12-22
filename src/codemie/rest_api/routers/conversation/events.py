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

"""The conversation's event stream: ``GET /v1/conversations/{conversation_id}/events``, Server-Sent Events.

One SSE event per feed item, named by the item's ``type`` (``turn_frames``, ``conversation_state``, ``decision``), its
``data`` the item's JSON. The pages come from ``FeedService.page``, the feed's scan and wake loop, called with the
heartbeat as its wait: a page with nothing new to send becomes a ``: keep-alive`` comment. The last event of each
page carries the page's cursor as its ``id``, so ``Last-Event-ID`` (or the ``cursor`` query; the header wins) resumes
after the whole page; a reconnect inside a page replays the page's start, which the frame ids make harmless. A
decision item is sent again only when it changed since this connection last sent it (the feed page carries every
open item each time). The stream ends after ``STREAM_MAX_S``, at shutdown or, with ``event: resync``, when the
live-wake listener is down (``feed_live``); a new stream then gets 503 ``events_unavailable`` with ``Retry-After``.
The client reconnects with its last
event id: every connection runs the same checks as its first. Access is the feed's: the conversation owner with READ;
404 for a missing or foreign conversation, 403 without READ, 422 for a malformed cursor or another conversation's.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Sequence

from fastapi import APIRouter, Depends, Header, Query, status
from starlette.responses import JSONResponse, Response, StreamingResponse

from codemie.core.ability import Ability, Action
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.routers.conversation._common import CONVERSATION_NOT_FOUND_MSG
from codemie.rest_api.routers.utils import raise_forbidden
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.conversation.decisions import DecisionFeedItem
from codemie.service.conversation.feed_cursor import FeedCursor, decode_cursor, encode_cursor
from codemie.service.conversation.feed_service import MAX_LIMIT, FeedService, ListenerDown
from codemie.service.conversation.feed_sources import ConversationStateItem, FeedConversation, FeedItem, FeedReader
from codemie.service.live_wake import hub as live_hub, runtime as live_runtime

router = APIRouter()

SSE_MEDIA_TYPE = "text/event-stream"
# The headers the streaming routes send so proxies pass the stream through unbuffered.
STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
HEARTBEAT_S = 15.0
STREAM_MAX_S = 300.0
RETRY_MS = 3000
KEEP_ALIVE = ": keep-alive\n\n"
RETRY_AFTER_S = 2
# Sent with no ``id`` when the feed stops being live: the client reconnects with its last real event id.
RESYNC = 'event: resync\ndata: {"reason":"listener_down"}\n\n'
UNAVAILABLE_BODY = {"error": "events_unavailable", "retry_after": RETRY_AFTER_S}


async def readable_conversation(conversation_id: str, user: User) -> Conversation:
    """The conversation's owner reference when ``user`` owns it and may READ it: 404 for a missing or foreign one,
    403 without READ."""
    conversation = await asyncio.to_thread(Conversation.find_owner_ref, conversation_id)
    if conversation is None or not conversation.is_owned_by(user):
        raise ExtendedHTTPException(
            code=status.HTTP_404_NOT_FOUND,
            message=CONVERSATION_NOT_FOUND_MSG,
            details=f"The conversation with ID [{conversation_id}] could not be found in the system.",
        )
    if not Ability(user).can(Action.READ, conversation):
        raise_forbidden("read")
    return conversation


@router.get(
    "/conversations/{conversation_id}/events",
    response_class=StreamingResponse,
    responses={
        200: {"content": {SSE_MEDIA_TYPE: {}}, "description": "The conversation's feed items as SSE events"},
        503: {
            "description": "The live feed is not available (its wake listener is down); retry after the delay",
            "content": {"application/json": {"example": UNAVAILABLE_BODY}},
            "headers": {"Retry-After": {"schema": {"type": "string"}, "description": "Seconds to wait"}},
        },
    },
)
async def stream_conversation_events(
    conversation_id: str,
    cursor: str | None = Query(None, description="Resume after this event id; Last-Event-ID wins when both are set"),
    last_event_id: str | None = Header(None, alias="Last-Event-ID"),
    user: User = Depends(authenticate),  # noqa: B008 - FastAPI dependency injection
) -> Response:
    """The conversation's live items as Server-Sent Events, for its owner. Without a cursor the stream starts at the
    open turn. 503 with ``Retry-After`` while the feed is not live, before any access check."""
    if not live_hub.feed_live(live_hub.current()):
        return JSONResponse(
            UNAVAILABLE_BODY,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            headers={"Retry-After": str(RETRY_AFTER_S)},
        )
    conversation = await readable_conversation(conversation_id, user)
    token = last_event_id or cursor
    position = decode_cursor(token, conversation_id) if token else FeedCursor()
    return StreamingResponse(
        conversation_events(conversation, user, position), media_type=SSE_MEDIA_TYPE, headers=STREAM_HEADERS
    )


@router.get("/conversations/{conversation_id}/state", response_model=ConversationStateItem)
async def get_conversation_state(conversation_id: str, user: User = Depends(authenticate)) -> ConversationStateItem:  # noqa: B008 - FastAPI dependency injection
    """The ``conversation_state`` item ``/events`` sends, on demand for a client with no stream open: ``reply`` is
    ``waiting`` while a decision is pending, ``running`` while a live turn runs, else ``idle``."""
    conversation = await readable_conversation(conversation_id, user)
    return await FeedService(with_state=True).current_state(conversation, user)


async def conversation_events(
    conversation: FeedConversation,
    reader: FeedReader,
    cursor: FeedCursor,
    service: FeedService | None = None,
) -> AsyncIterator[str]:
    """The SSE body: the retry hint, then a batch of events or a keep-alive per page until ``STREAM_MAX_S`` or
    shutdown; a feed that stops being live ends it with one ``resync`` event."""
    service = service or FeedService(coalesce=True)  # one scan per wake, not a re-scan after each page (AR-8)
    shutdown = live_runtime.shutdown()
    deadline = time.monotonic() + STREAM_MAX_S
    sent: dict[str, str] = {}
    covered = dict(cursor.decision_states)  # open items the client already holds, in the state it holds them
    yield f"retry: {RETRY_MS}\n\n"
    try:
        while True:
            wait = max(0.0, min(HEARTBEAT_S, deadline - time.monotonic()))
            try:
                page = await service.page(conversation, reader, cursor, MAX_LIMIT, wait)
            except ListenerDown:
                yield RESYNC
                return
            cursor = page.cursor
            fresh = _unsent(page.items, sent, covered)
            covered = {}  # only the first page can repeat what the cursor held
            yield sse_batch(fresh, encode_cursor(cursor, conversation.id)) if fresh else KEEP_ALIVE
            if time.monotonic() >= deadline or shutdown.is_set():
                return
    finally:
        service.close()


def _unsent(
    items: Sequence[FeedItem | DecisionFeedItem], sent: dict[str, str], covered: dict[str, str] | None = None
) -> list[FeedItem | DecisionFeedItem]:
    """The items to send: every live item, and each decision item whose JSON differs from the one last sent. A decision
    item the cursor covered (``covered``: id -> state the client holds) is not sent while it is in that state."""
    fresh: list[FeedItem | DecisionFeedItem] = []
    for item in items:
        if isinstance(item, DecisionFeedItem):
            shown = item.model_dump_json()
            held = covered is not None and covered.get(item.item.item_id) == item.item.state
            if sent.get(item.item.item_id) == shown:
                continue
            sent[item.item.item_id] = shown
            if held:
                continue
        fresh.append(item)
    return fresh


def sse_batch(items: Sequence[FeedItem | DecisionFeedItem], event_id: str) -> str:
    """One page's events; the last one carries ``event_id``."""
    events = []
    for index, item in enumerate(items):
        lines = [f"event: {item.type}"]
        if index == len(items) - 1:
            lines.append(f"id: {event_id}")
        lines.append(f"data: {item.model_dump_json()}")
        events.append("\n".join(lines) + "\n\n")
    return "".join(events)
