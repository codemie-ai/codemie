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

"""The remote call of an A2A stream and what a stop does to it: cancel the HTTP request, tell the remote agent."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from codemie.configs import logger
from codemie.core.thread import ThreadedGenerator
from codemie.rest_api.a2a.client.remote_agent_connection import RemoteAgentConnections
from codemie.rest_api.a2a.types import Task

# Seconds a best-effort ``cancel_task`` to the remote agent may take; it never delays a stop.
_REMOTE_CANCEL_TIMEOUT_S = 5.0


def remote_task_id(update: Any) -> str | None:
    """The remote task an update belongs to (a task's ``id``, any other update's ``taskId``), if it names one."""
    task_id = getattr(update, "id", None) if isinstance(update, Task) else getattr(update, "taskId", None)
    return task_id if isinstance(task_id, str) and task_id else None


class RemoteStreamCall:
    """The remote call of one A2A stream, stoppable from any thread; the one end path of the stream's remote work.

    The call is an asyncio task on its own thread's loop (``attach``). ``stop`` (once; the generator's close hook)
    cancels that task, which drops the HTTP request, and sends one best-effort ``cancel_task`` on the same loop, with
    the id of the last frame seen, else the outgoing message's task id (none: nothing to cancel remotely). A stop
    that comes before the loop exists is kept: ``attach`` finds it and stops at once. A stop after the loop ended
    finds nothing to do.
    """

    def __init__(self, connection: RemoteAgentConnections, outgoing_task_id: str | None, agent_name: str) -> None:
        self._connection = connection
        self._outgoing_task_id = outgoing_task_id
        self._agent_name = agent_name
        self._lock = threading.Lock()
        self._stopped = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Future[Any] | None = None
        self._frame_task_id: str | None = None
        self._cancel: asyncio.Future[None] | None = None

    @property
    def stopped(self) -> bool:
        return self._stopped

    def saw_frame(self, update: Any) -> None:
        task_id = remote_task_id(update)
        if task_id:
            with self._lock:
                self._frame_task_id = task_id

    def attach(self, loop: asyncio.AbstractEventLoop, task: asyncio.Future[Any]) -> None:
        """On the loop thread, right after the call's task was created: a stop that came first applies now."""
        with self._lock:
            self._loop, self._task = loop, task
            stopped = self._stopped
        if stopped:
            self._stop_on_loop()

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            loop = self._loop if self._task is not None else None
        if loop is None:
            return  # not attached yet: attach applies it
        try:
            loop.call_soon_threadsafe(self._stop_on_loop)
        except RuntimeError:  # the loop ended: the call is over, nothing is left to stop
            logger.debug(f"Remote A2A call already ended. Agent: {self._agent_name}")

    def _stop_on_loop(self) -> None:
        with self._lock:
            task_id = self._frame_task_id or self._outgoing_task_id
        if task_id:
            self._cancel = asyncio.ensure_future(self._cancel_remote(task_id))
        if self._task is not None:
            self._task.cancel()

    async def _cancel_remote(self, task_id: str) -> None:
        try:
            await asyncio.wait_for(self._connection.cancel(task_id), _REMOTE_CANCEL_TIMEOUT_S)
        except Exception as e:  # best effort: the local call is dropped either way
            logger.warning(f"Remote A2A cancel failed. Agent: {self._agent_name}. Error: {type(e).__name__}")

    async def finish(self) -> None:
        """Wait for the cancel request a stop sent, so the loop does not end under it."""
        if self._cancel is not None:
            await self._cancel


def register_stoppable(
    generator_queue: ThreadedGenerator,
    conversation_id: str | None,
    remote: RemoteStreamCall,
    responded: threading.Event,
) -> Any:
    """Make the stream's generator the one object a stop reaches: its close hook ends the remote call and the wait for
    the first frame, and the turn owner may abort it while its turn is held. Registered with ``GenerationManager``,
    which is returned."""
    from codemie.service.generation_manager import GenerationManager

    def on_close(reason: str | None) -> None:
        if reason is not None:  # a close with a reason is a stop; a natural end has none
            remote.stop()
            responded.set()

    generator_queue.close_hook = on_close
    generator_queue.abort_when_held = True
    generations = GenerationManager()
    generations.register(conversation_id, generator_queue)
    return generations


async def run_remote_call(
    connection: RemoteAgentConnections, params: Any, task_callback: Any, remote: RemoteStreamCall
) -> None:
    """Run the remote call as a task the stream's stop can cancel; a cancel the stop caused ends it quietly."""
    call = asyncio.ensure_future(connection.send_task(params, task_callback))
    remote.attach(asyncio.get_running_loop(), call)
    try:
        await call
    except asyncio.CancelledError:
        if not remote.stopped:
            raise
    finally:
        await remote.finish()
