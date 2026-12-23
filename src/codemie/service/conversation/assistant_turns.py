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


"""Assistant turns, run in this process and streamed straight back to the sender, as on main.

``AssistantTurnSender.send`` claims the conversation's turn (``turns.claim``) under a fresh request id, the id the
generation registers under, then starts the assistant chat on a request detached from the caller's
(``detached_request``) and returns the generation's own NDJSON lines, stamped: the generator's chunks carry
``frame_id`` ``assistant:<turn_id>:<n>`` (its stamper, set when it registers, which also wakes the conversation's
local ``/events`` waiters), any other line ``assistant:<turn_id>:x<k>``, the first ``history_ref``. The turn is
cleared when the generation ends (``GenerationManager.on_end``, registered before the start): on success, error, abort
and also when the client went, since the generation runs on, as on main. A start that raises, or that answers without
a stream (no generator was registered, so its end never comes), clears the turn itself; so does the end of a stream
that registered no generator (A2A, hedged; a ``_StreamHandle`` registers in its stead, so a stop ends it too), and the
close of lines never read (the generation, never iterated, is aborted: the routes close the lines after their
response, also when the client went before the body was read). Streaming writes nothing else to the database. On
PostgreSQL the turn's owner is this process's lock key (``process_lock.PROCESS_KEY``), else none.

The turn is claimed ``hold`` (``held`` in the turn registry, ``turns.owned``) until its generator registered
(``turns.release``), so the owner never clears a turn still starting; then its row is re-read once and a stop that
landed meanwhile (or a takeover) aborts the generation. A stream with no generator likewise, once its stream handle
registered. Every end
goes through ``turns.end``: the turn is ``ended`` here before its clear, and stays so when the clear fails.

``continue_after`` continues a paused turn whose decision group is complete the same way: it claims the turn under a
fresh request id and starts the recorded resume (``resume_assistant_tool_call(..., recorded=True)``, streamed) on a
detached request, returning its lines. ``TurnRunning`` is raised, not answered: ``/decisions`` has recorded the
decision by then and ends its stream with a ``turn_running`` line.

``stop`` flags the running assistant turn (``turns.request_stop``; its owner aborts it); an assistant turn no live
process runs any more is cleared instead. Another source's turn is left alone: the stop route asks every sender.

``register`` judges assistant turns with ``turn_alive``: a turn this process owns (its ``PROCESS_KEY`` on the row) is
alive exactly while it is in the turn registry and not ``ended`` (``held`` counts), whether the listener holds the lock
now or not; another owner is alive while it holds its process lock (``process_lock.owner_alive``). Every assistant
``turns.alive`` caller goes through it: ``claim``, the feed source, ``stop`` and ``/decisions``.

``AssistantFeedSource`` is the ``assistant`` live source: its ``page`` gives no ``turn_frames``, only the state of an
assistant turn from the columns (``running`` while it is alive, ``stopping`` once its stop is requested); another
source's turn is not its to report. Its ``open`` gives a feed stream the live text of the turn when this process owns
it (``assistant_live_text.AssistantTextStream``).
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from codemie.configs.logger import logger
from pydantic import BaseModel

from codemie.core.error_constants import ErrorCode
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import BaseModelResponse
from codemie.rest_api.middleware.disconnect import detached_request
from codemie.rest_api.routers.utils import run_in_thread_pool
from codemie.service.conversation import clear_participants, feed_sources, turn_senders, turns
from codemie.service.conversation.assistant_frame_stamping import LineStamper, frame_stamper
from codemie.service.conversation.assistant_live_text import ASSISTANT_SOURCE, AssistantTextStream
from codemie.service.conversation.feed_sources import FeedConversation, FeedReader, SourcePage, SourceState
from codemie.service.conversation.turn_senders import TurnMessage
from codemie.service.conversation.turns import TURN_RUNNING_MSG, TURN_RUNNING_REASON, TurnRow, TurnRunning, TurnState
from codemie.service.external_agent import frames
from codemie.service.feed_wake import conversation_key
from codemie.service.live_wake import process_lock, runtime as live_runtime
from codemie.service.live_wake.hub import wake_local_threadsafe

if TYPE_CHECKING:
    from starlette.requests import Request

    from codemie.core.thread import ThreadedGenerator

    from codemie.rest_api.security.user import User
    from codemie.service.conversation.decisions import DecideOutcome, DecisionContext
    from codemie.service.generation_manager import GenerationManager

_RUNNING = SourceState(reply="running", can_stop=True, status="running")
_STOPPING = SourceState(reply="running", can_stop=False, stop_phase="stopping", status="stopping")

_FAILED_MESSAGE = "The assistant could not complete the request."
StartGeneration = Callable[[], Awaitable[Any]]
_AFTER: set[asyncio.Task[None]] = set()


class AssistantFeedSource:
    """The feed registry's ``assistant`` live source: ``page`` gives no frames (``open`` taps the live text), only the
    state of the conversation's assistant turn read from its columns. ``running`` while the turn is alive,
    ``stopping`` (no longer stoppable) once its stop is requested; nothing for an idle row or another source's turn,
    neither checked for liveness. Reading never clears a dead turn: the next send or stop does (RUN-8). A claim, clear
    or stop marks the conversation key, which wakes the feed by itself."""

    def wake_keys(self, conversation: FeedConversation) -> list[str]:  # noqa: ARG002 - the conversation key suffices
        return []

    def page(self, conversation: FeedConversation, reader: FeedReader, position: int | None, limit: int) -> SourcePage:  # noqa: ARG002  # NOSONAR - signature fixed by the LiveSource Protocol
        row = turns.read(conversation.id)
        if row.turn_id is None or row.source != ASSISTANT_SOURCE or not turns.alive(row):
            return SourcePage(position=position)
        return SourcePage(position=position, state=_STOPPING if row.stop_requested else _RUNNING)

    def tail_position(self, conversation: FeedConversation, reader: FeedReader) -> int | None:  # noqa: ARG002  # NOSONAR - signature fixed by the LiveSource Protocol
        """None: this source keeps no items, so it has no position."""
        return None

    def open(self) -> AssistantTextStream:
        """A new per-stream tap on the live text of the conversation's running assistant turn owned here (the feed
        opens one per stream; ``page`` never does)."""
        return AssistantTextStream()


def _chat_start(message: TurnMessage, detached: Request, background: Any) -> StartGeneration:
    async def start() -> Any:
        from codemie.rest_api.routers.assistant.execution import ask_assistant_by_id_admitted  # noqa: PLC0415 - app layer

        options: dict[str, Any] = {"include_tool_errors": message.include_tool_errors}
        if message.error_detail_level is not None:
            options["error_detail_level"] = message.error_detail_level
        # the internal by-id chat: this sender has claimed the turn, the public route would claim it again
        return await ask_assistant_by_id_admitted(
            detached, message.assistant.id, background, message.chat, message.user, **options
        )

    return start


def _resume_start(
    outcome: DecideOutcome, context: DecisionContext, detached: Request, background: Any
) -> StartGeneration:
    async def start() -> Any:
        from codemie.rest_api.models.assistant import ToolCallResumeRequest  # noqa: PLC0415 - app layer
        from codemie.rest_api.routers.assistant.execution import resume_assistant_tool_call  # noqa: PLC0415

        return await resume_assistant_tool_call(
            detached,
            outcome.item.requested_by.id,
            background,
            ToolCallResumeRequest(conversation_id=context.conversation_id, stream_format="ndjson"),
            context.user,
            recorded=True,
            admitted=True,
        )

    return start


def _owner() -> int | None:
    """This process's lock key on PostgreSQL, even while the listener does not hold the lock now (AC6); else none."""
    return process_lock.PROCESS_KEY if live_runtime.listens_on_postgres() else None


def _generations() -> GenerationManager:
    from codemie.service.generation_manager import GenerationManager  # noqa: PLC0415 - heavy, lazy

    return GenerationManager()


def _clear_quietly(conversation_id: str, turn_id: str) -> None:
    """Clear the (dead) turn; a failure is logged (the turn's liveness check clears it later)."""
    try:
        turns.clear(conversation_id, turn_id)
    except Exception as exc:  # noqa: BLE001 - logged by type name; a dead turn is cleared on the next claim or stop
        logger.warning(f"Assistant turn not cleared: turn={turn_id} {type(exc).__name__}")


def _end_quietly(conversation_id: str, turn_id: str) -> None:
    """End this process's turn (``turns.end``); a failed clear is logged and leaves the turn ``ended`` here."""
    try:
        turns.end(conversation_id, turn_id)
    except Exception as exc:  # noqa: BLE001 - logged by type name; the owner clears it later
        logger.warning(f"Assistant turn not cleared: turn={turn_id} {type(exc).__name__}")


class _StreamHandle:
    """A stream that registered no generator (A2A, hedged), registered with ``GenerationManager`` under its turn id in
    its stead, so a stop (``turn_owner``'s settle) or the fencing abort ends it as it ends a generator. ``close`` (once;
    from the event loop or a worker thread) cancels the task that reads the stream body (a task of its own, never the
    one serving the response, whose lines then end normally) and ends the turn at once, without waiting for it."""

    def __init__(self, request_uuid: str, conversation_id: str, loop: asyncio.AbstractEventLoop) -> None:
        self.request_uuid = request_uuid
        self.conversation_id = conversation_id
        self._loop = loop
        self._lock = threading.Lock()
        self._closed = False
        self.reader: asyncio.Task[Any] | None = None  # the task that reads the stream, set at its first iteration

    def is_closed(self) -> bool:
        return self._closed

    def take(self) -> bool:
        """Close the handle; whether it was open (its end is then the caller's to run)."""
        with self._lock:
            was_open, self._closed = not self._closed, True
        return was_open

    def close(self, reason: Any = None) -> None:  # noqa: ARG002 - the generator interface  # NOSONAR - signature fixed by the generator interface (keyword caller)
        if not self.take():
            return
        try:
            self._loop.call_soon_threadsafe(self._end)
        except RuntimeError:  # the loop is closed (shutdown): its reader is gone, the owner clears the turn
            logger.warning(f"Assistant stream not ended: turn={self.request_uuid} loop closed")

    def _end(self) -> None:
        if self.reader is not None and not self.reader.done():
            self.reader.cancel()
        run_in_thread_pool(_end_quietly, self.conversation_id, self.request_uuid)


def _end_unregistered(conversation_id: str, turn_id: str, handle: _StreamHandle) -> None:
    """The end of a stream that registered no generator (A2A, hedged): no generation end comes, so unregister its
    handle and end the turn, unless the handle's ``close`` ended it already."""
    _generations().unregister(conversation_id, handle)
    if handle.take():
        _end_quietly(conversation_id, turn_id)


def _end_unread(conversation_id: str, turn_id: str) -> None:
    """Lines closed before their first read: nothing iterates the generation, so its end never comes. Abort it (never
    started) and clear the turn."""
    generations = _generations()
    generations.drop_on_end(turn_id)
    generations.abort(conversation_id, request_id=turn_id)
    _end_quietly(conversation_id, turn_id)


def _end_abandoned_claim(conversation_id: str, turn_id: str, claiming: asyncio.Future[None]) -> None:
    """The claim of a cancelled sender finished: a claim that committed is ended (off the event loop); one that took
    nothing left no turn."""
    if claiming.cancelled() or claiming.exception() is not None:
        return
    run_in_thread_pool(_end_quietly, conversation_id, turn_id)


def _abort_if_stopped(conversation_id: str, turn_id: str) -> None:
    """Once the generator registered: abort it when its turn was fenced (a listener connection loss, no read), flagged
    or taken over while it started (the owner left the held turn alone)."""
    owned = turns.owned(turn_id)
    if owned is not None and owned.fenced:
        _generations().abort(conversation_id, request_id=turn_id)
        logger.info(f"Turn fenced while it started: conversation={conversation_id} turn={turn_id}")
        return
    try:
        row = turns.read(conversation_id)
        if row.turn_id != turn_id or row.stop_requested:
            _generations().abort(conversation_id, request_id=turn_id)
            logger.info(f"Turn stopped while it started: conversation={conversation_id} turn={turn_id}")
    except Exception as exc:  # noqa: BLE001 - logged by type name; a later stop wake aborts it
        logger.warning(f"Assistant turn stop re-check failed: turn={turn_id} {type(exc).__name__}")


async def _claim(conversation_id: str, turn_id: str) -> None:
    """Claim the conversation's turn for ``turn_id``, ``hold`` (the owner leaves it alone until its generator
    registered), off the event loop. ``TurnRunning`` while a live turn runs; ``LookupError`` for no conversation."""
    # held from before the UPDATE: the owner leaves the turn alone until its generator registered
    claiming = asyncio.ensure_future(
        asyncio.to_thread(partial(turns.claim, conversation_id, turn_id, ASSISTANT_SOURCE, _owner(), hold=True))
    )
    try:
        await asyncio.shield(claiming)
    except asyncio.CancelledError:
        # The claim's thread runs on and may commit after the caller went: end that turn then, never leave it held.
        claiming.add_done_callback(partial(_end_abandoned_claim, conversation_id, turn_id))
        raise


async def _start_claimed(
    conversation_id: str, turn_id: str, start: StartGeneration, adopt: Callable[[], bool] | None = None
) -> Any:
    """Start the generation of the claimed turn ``turn_id``; its response. The one home of the claim's release: the
    turn ends with the generation (``on_end``, registered before the start) when a generator registered for a
    stream; otherwise it ends here, also when the start raises (raised), when the answer has no stream, and for a
    stream with no generator unless ``adopt`` took it over (the sender's stream handle). A turn kept is released
    from ``hold`` and re-checked for a stop that landed while it started."""
    generations = _generations()
    generations.on_end(turn_id, partial(_end_quietly, conversation_id, turn_id))
    registered: list[Any] = []  # the generation registered during the start, even if a stop has dropped it since
    generations.on_register(turn_id, registered.append)
    kept = False
    try:
        response = await start()
        kept = getattr(response, "body_iterator", None) is not None and (
            bool(registered) or generations.has_request(conversation_id, turn_id) or (adopt is not None and adopt())
        )
    finally:
        if not kept:
            # No generation end comes for this turn (none registered, or it is not streamed): it ends here.
            generations.drop_on_end(turn_id)
            await asyncio.to_thread(_end_quietly, conversation_id, turn_id)
    if kept:
        turns.release(turn_id)
        await asyncio.to_thread(_abort_if_stopped, conversation_id, turn_id)
    return response


def _turn_running() -> ExtendedHTTPException:
    """The busy answer of a turn start (``/send`` and the legacy routes): 409, ``details.reason`` ``turn_running``."""
    return ExtendedHTTPException(code=409, message=TURN_RUNNING_MSG, details={"reason": TURN_RUNNING_REASON})


async def admit(conversation_id: str, turn_id: str, start: StartGeneration, background: Any = None) -> Any:
    """Run a legacy route's turn (``POST /assistants/{id}/model`` and its tool-call resume) in the caller's own
    conversation as a claimed turn under its request uuid ``turn_id``; the response of ``start``. 409 ``turn_running``
    while a live turn runs there; with no such conversation (``LookupError``) it runs unclaimed. The claim is released
    by ``_start_claimed``; a stream with no generator (A2A, hedged) is fenced through its start only. A streamed
    response closed before its first read (the client went) ends the turn as ``/send``'s lines do (``_end_unread``),
    in its background, which then runs the route's own ``background`` tasks (FastAPI attaches them only to a response
    with no background)."""
    try:
        await _claim(conversation_id, turn_id)
    except LookupError:
        return await start()
    except TurnRunning as exc:
        raise _turn_running() from exc
    response = await _start_claimed(conversation_id, turn_id, start)
    body = getattr(response, "body_iterator", None)
    if body is not None:
        claimed = _ClaimedBody(body, partial(_end_unread, conversation_id, turn_id))
        response.body_iterator = claimed
        response.background = partial(_close_then, claimed, getattr(response, "background", None) or background)
    return response


class _ClaimedBody:
    """A legacy route's claimed stream body. Closed before its first read, it ends the turn (``unread``): nothing
    iterates the generation then, so its own end never comes."""

    def __init__(self, body: AsyncIterator[Any], unread: Callable[[], None]) -> None:
        self._body = body
        self._unread: Callable[[], None] | None = unread

    def __aiter__(self) -> _ClaimedBody:
        return self

    async def __anext__(self) -> Any:
        self._unread = None
        return await self._body.__anext__()

    async def aclose(self) -> None:
        unread, self._unread = self._unread, None
        if unread is not None:
            await _close_unread(self._body, unread)


async def _close_then(body: _ClaimedBody, after: Callable[[], Awaitable[None]] | None) -> None:
    """A claimed legacy response's background: close its body (``_ClaimedBody.aclose``), then run ``after``."""
    try:
        await body.aclose()
    finally:
        if after is not None:
            await after()


async def _close_unread(body: Any, unread: Callable[[], None]) -> None:
    """Close a stream body never read and end its turn (``unread``, off the event loop)."""
    try:
        if body is not None and hasattr(body, "aclose"):
            await body.aclose()
    finally:
        await asyncio.to_thread(unread)


async def _start_turn(
    conversation_id: str, request: Request, start: Callable[[Request, Any], StartGeneration]
) -> _TurnLines:
    """Claim the conversation's turn under a fresh request id and start the generation on a detached request whose
    id it is; the generation's lines. ``TurnRunning`` while a live turn runs; a start that raises clears the turn and
    is raised."""
    from fastapi import BackgroundTasks  # noqa: PLC0415

    request_id = str(uuid4())
    detached = detached_request(request)
    detached.state.uuid = request_id  # the generator's request_uuid: the turn id an abort by request id matches
    background = BackgroundTasks()
    await _claim(conversation_id, request_id)
    # dropped with the end callback (``drop_on_end``): a start with no generator leaves no hook behind
    _generations().on_register(request_id, partial(_on_turn_registered, conversation_id, request_id))
    handles: list[_StreamHandle] = []
    adopt = partial(_adopt_stream, conversation_id, request_id, handles)
    response = await _start_claimed(conversation_id, request_id, start(detached, background), adopt)
    if getattr(response, "body_iterator", None) is None:
        return _TurnLines(response, background, conversation_id=conversation_id, request_id=request_id)
    if handles:
        unread = partial(_end_unregistered, conversation_id, request_id, handles[0])
        return _TurnLines(response, background, unread, unread, handles[0], conversation_id, request_id)
    unread = partial(_end_unread, conversation_id, request_id)
    return _TurnLines(response, background, unread=unread, conversation_id=conversation_id, request_id=request_id)


def _adopt_stream(conversation_id: str, request_id: str, handles: list[_StreamHandle]) -> bool:
    """A stream that registered no generator (A2A, hedged): a stream handle stands in for it, so a stop ends it; the
    turn ends with the stream (``_end_unregistered``), not with a generation end."""
    generations = _generations()
    generations.drop_on_end(request_id)
    handle = _StreamHandle(request_id, conversation_id, asyncio.get_running_loop())
    generations.register(conversation_id, handle)  # type: ignore[arg-type] - duck-typed like a generator
    handles.append(handle)
    return True


def _on_turn_registered(conversation_id: str, turn_id: str, gen: ThreadedGenerator) -> None:
    """The turn's generator registered: stamp its chunks and wake the local ``/events`` waiters of the conversation
    (no NOTIFY), which serve its live text from now on."""
    gen.stamper = frame_stamper(turn_id)
    wake_local_threadsafe(conversation_key(conversation_id))


class _TurnLines:
    """The generation's NDJSON lines (``_lines``). Closed before their first read, they end the turn too (``unread``):
    nothing iterates the generation then, so its own end never comes."""

    def __init__(  # noqa: PLR0913 - explicit collaborators and keyword options, no natural parameter object
        self,
        response: Any,
        background: Any,
        end: Callable[[], None] | None = None,
        unread: Callable[[], None] | None = None,
        handle: _StreamHandle | None = None,
        conversation_id: str = "",
        request_id: str = "",
    ) -> None:
        self._response = response
        self._background = background
        self._lines = _lines(response, background, end, handle, conversation_id, request_id)
        self._unread = unread

    def __aiter__(self) -> _TurnLines:
        return self

    async def __anext__(self) -> str:
        self._unread = None
        return await self._lines.__anext__()

    async def aclose(self) -> None:
        unread, self._unread = self._unread, None
        await self._lines.aclose()
        if unread is None:
            return
        try:
            await _close_unread(getattr(self._response, "body_iterator", None), unread)
        finally:
            _run_after(self._background)


async def _lines(  # noqa: PLR0913 - explicit collaborators and keyword options, no natural parameter object
    response: Any,
    background: Any,
    end: Callable[[], None] | None = None,
    handle: _StreamHandle | None = None,
    conversation_id: str = "",
    request_id: str = "",
) -> AsyncIterator[str]:
    """The generation's NDJSON lines, one result a line, stamped (``LineStamper``); ``end`` and its background tasks
    run once the stream ended (also when the reader went: the generation runs on). With a stream ``handle`` the body
    is read in a task of its own, the handle's reader (its ``close`` cancels it and these lines end); one closed
    before the first read streams nothing."""
    body = getattr(response, "body_iterator", None)
    pump: asyncio.Task[None] | None = None
    gen = _generations().by_request(conversation_id, request_id) if conversation_id else None
    stamp = LineStamper(request_id, getattr(gen, "history_key", None))  # a stream handle has no history key
    try:
        if body is None:
            adapter_line = _adapter_line(response)
            if adapter_line is not None:
                yield stamp(adapter_line)
                return
            plain = getattr(response, "body", None)
            if plain:
                yield stamp(_ndjson(plain))
            return
        if handle is None:
            async for chunk in body:
                yield stamp(_ndjson(chunk))
            return
        chunks: asyncio.Queue[Any] = asyncio.Queue(maxsize=1)
        pump = asyncio.ensure_future(_pump(body, chunks))
        handle.reader = pump
        if handle.is_closed():
            return
        async for chunk in _pumped(pump, chunks):
            yield stamp(_ndjson(chunk))
    finally:
        try:
            await _close_reader(pump, body)
        finally:
            if end is not None:
                await asyncio.to_thread(end)
            _run_after(background)


async def _close_reader(pump: asyncio.Task[None] | None, body: Any) -> None:
    """Stop the reader task of a stream handle and close the body once the lines ended."""
    if pump is not None and not pump.done():
        pump.cancel()
        await asyncio.wait({pump})
    if body is not None and hasattr(body, "aclose"):
        await body.aclose()


async def _pump(body: Any, chunks: asyncio.Queue[Any]) -> None:
    """Read ``body`` into ``chunks``, one chunk at a time: the reader task of a stream handle."""
    async for chunk in body:
        await chunks.put(chunk)


async def _pumped(pump: asyncio.Task[None], chunks: asyncio.Queue[Any]) -> AsyncIterator[Any]:
    """The chunks ``pump`` reads, until it ends: cancelled (the handle's ``close``) ends them quietly, a failure of
    the body is raised as it was."""
    while True:
        get = asyncio.ensure_future(chunks.get())
        try:
            await asyncio.wait({get, pump}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            get.cancel()
        if get.done() and not get.cancelled():
            yield get.result()
        elif chunks.empty():
            break
    if not pump.cancelled():
        pump.result()


def _adapter_line(response: Any) -> str | None:
    """The one terminal line of a non-streaming A2A reply (a ``BaseModelResponse``), else ``None``: a failed reply
    (not ``success``, or an ``agent_error``) is a ``failed_frame`` whose message is the agent error's, else the
    generated text, else the first tool error's, and whose code is the agent error's, else the first
    tool error's, else ``agent_internal_error``; ``error_details`` carries the agent error and the tool errors."""
    if not isinstance(response, BaseModelResponse):
        return None
    if response.success and response.agent_error is None:
        done = frames.final_frame(_generated_text(response.generated), response.time_elapsed or 0.0)
        return _ndjson(done.model_dump_json())
    tool_errors = response.tool_errors or []
    first = response.agent_error or (tool_errors[0] if tool_errors else None)
    details = {
        "agent_error": response.agent_error.model_dump(mode="json") if response.agent_error else None,
        "tool_errors": [error.model_dump(mode="json") for error in tool_errors],
    }
    generated = _generated_text(response.generated)
    if response.agent_error:
        message = response.agent_error.message
    else:
        message = generated or (first.message if first else _FAILED_MESSAGE)
    failed = frames.failed_frame(
        message,
        (first.error_code if first else ErrorCode.AGENT_INTERNAL_ERROR).value,
        details,
    )
    return _ndjson(failed.model_dump_json())


def _generated_text(generated: Any) -> str:
    if generated is None:
        return ""
    if isinstance(generated, str):
        return generated
    return generated.model_dump_json() if isinstance(generated, BaseModel) else json.dumps(generated, default=str)


def _ndjson(chunk: Any) -> str:
    text = chunk.decode("utf-8") if isinstance(chunk, bytes | bytearray) else str(chunk)
    return text if text.endswith("\n") else f"{text}\n"


def _run_after(background: Any) -> None:
    async def after() -> None:
        try:
            await background()
        except Exception as exc:  # noqa: BLE001 - background work after a turn is logged only
            logger.warning(f"Assistant turn background tasks failed: {type(exc).__name__}")

    task = asyncio.get_running_loop().create_task(after())
    _AFTER.add(task)
    task.add_done_callback(_AFTER.discard)


def _chat(message: TurnMessage) -> Callable[[Request, Any], StartGeneration]:
    return lambda detached, background: _chat_start(message, detached, background)


class AssistantTurnSender:
    """The default turn sender: the assistant chat, run in this process."""

    async def send(self, message: TurnMessage) -> AsyncIterator[str]:
        """Claim the turn, start the generation and stream its lines; 409 (``details.reason`` ``turn_running``)
        while a live turn runs in the conversation."""
        try:
            return await _start_turn(message.conversation_id, message.request, _chat(message))
        except TurnRunning as exc:
            raise _turn_running() from exc

    async def continue_after(self, outcome: DecideOutcome, context: DecisionContext) -> AsyncIterator[str]:
        """Claim the turn and resume the decision's assistant from the recorded decisions (streamed); its lines.
        ``TurnRunning`` while a live turn runs; a refusal of the resume start clears the turn and is raised (AC18)."""
        return await _start_turn(
            context.conversation_id,
            context.request,
            lambda detached, background_: _resume_start(outcome, context, detached, background_),
        )

    async def stop(self, conversation_id: str, user: User, request: Request) -> None:  # noqa: ARG002  # NOSONAR - signature fixed by the TurnSender Protocol
        """Flag the conversation's running assistant turn to stop (its owner aborts it); an assistant turn no live
        process runs is cleared instead (AC4). Another source's turn is neither flagged nor cleared."""
        row = await asyncio.to_thread(turns.request_stop, conversation_id, ASSISTANT_SOURCE)
        if row.turn_id is not None and row.source == ASSISTANT_SOURCE and not await asyncio.to_thread(turns.alive, row):
            await asyncio.to_thread(_clear_quietly, conversation_id, row.turn_id)


def turn_alive(row: TurnRow) -> bool:
    """Whether the assistant turn on ``row`` still runs. This process's own key: exactly while the turn is in the
    registry for this conversation and not ``ended`` (no query). Any other owner: ``process_lock.owner_alive``."""
    if row.owner is not None and row.owner == process_lock.PROCESS_KEY:
        turn = turns.owned(row.turn_id) if row.turn_id is not None else None
        return turn is not None and turn.conversation_id == row.conversation_id and turn.state is not TurnState.ENDED
    return process_lock.owner_alive(row)


class WorkflowChatClear:
    """Clear participant of a workflow chat: its executions go in the clear's transaction."""

    def clear_in(self, db: Any, conversation: Any) -> None:
        from codemie.core.workflow_models.workflow_execution import WorkflowExecution  # noqa: PLC0415 — deferred to break circular import

        WorkflowExecution.delete_by_conversation_ids(db, [conversation.id])


def register() -> None:
    """Register the ``assistant`` live source, the default turn sender, the liveness check of assistant turns
    (``turn_alive``) and the clear participant of workflow chats; calling it again replaces them."""
    clear_participants.register(
        "workflow", lambda conversation: bool(conversation.is_workflow_conversation), WorkflowChatClear()
    )
    feed_sources.register(ASSISTANT_SOURCE, AssistantFeedSource())
    turn_senders.set_default(AssistantTurnSender())
    turns.register_liveness(ASSISTANT_SOURCE, turn_alive)
