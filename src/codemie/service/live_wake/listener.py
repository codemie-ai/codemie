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

"""Relays the conversation live feed's wakes between processes over PostgreSQL LISTEN/NOTIFY.

``WakeListener`` keeps one asyncpg connection of its own in a background task: it ``LISTEN``s on ``CHANNEL`` and turns
every notification from another process into ``hub.wake``, and it sends the wake keys the hub queued after a commit in
one ``pg_notify`` statement. The payload is ``{"key": <opaque wake key>}`` only, never event content. Each
(re)connect ends with ``hub.wake_all``. After a failure the hub keeps queueing, so the reconnect sends what was
committed meanwhile, and a batch whose send failed is put back for it; ``stop`` clears the queue. Neither ``start``
nor ``stop`` waits on the database.

The same connection carries this process's liveness (``process_lock``). Right after connect it sets server-side TCP
keepalives (``_KEEPALIVE_SQL``: 10 s idle, 5 s interval, 3 probes, 25 s user timeout), so PostgreSQL itself ends a dead
pod's session and releases its lock; a failed SET is logged and the listener goes on. The client socket gets the same
keepalives, so a dead connection is found by the kernel: an idle listener sends no statement. After ``LISTEN`` it takes
the two-key lock ``(NAMESPACE, PROCESS_KEY)`` with ``pg_try_advisory_lock`` and, until it holds it, retakes it once
``LOCK_RETAKE_S`` has passed since the last take, in any round, busy or quiet; a refused or failed take never ends
``_serve``. Losing the connection loses the lock.

After every connect, the first included, each ``on_reconnect`` callback (an async callable with no arguments) runs in
a task of its own; one that raises is logged and never touches the connection. When a connected listener fails (never
on ``stop``), each ``on_down`` callback runs the same way, once per loss: the failed reconnects of the same outage run
none. ``down_since`` reports since when
(``clock`` time, ``time.monotonic`` by default) the listener has been without a connection: from its creation until
the first connect, from the first failure of an outage after that, and ``None`` while connected.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from codemie.clients.postgres_listener import KEEPALIVE, connect_listener, set_socket_keepalives
from codemie.configs.logger import logger
from codemie.service.feed_wake import CHANNEL, WAKE_ALL_KEY
from codemie.service.live_wake import process_lock
from codemie.service.live_wake.hub import WakeHub

LOCK_RETAKE_S = 10.0
"""Time after the last take at which a lock this process does not hold is taken again."""
STATEMENT_TIMEOUT_S = 5.0
CONNECT_TIMEOUT_S = 10.0
BACKOFF_MIN_S = 1.0
BACKOFF_MAX_S = 30.0
CLOSE_TIMEOUT_S = 2.0

_NOTIFY_SQL = "SELECT pg_notify($1, p) FROM unnest($2::text[]) AS p"
_LOCK_SQL = "SELECT pg_try_advisory_lock($1, $2)"
_KEEPALIVE_SQL = (
    f"SET tcp_keepalives_idle = {KEEPALIVE.idle_s}; SET tcp_keepalives_interval = {KEEPALIVE.interval_s}; "
    f"SET tcp_keepalives_count = {KEEPALIVE.count}; SET tcp_user_timeout = {KEEPALIVE.user_timeout_ms}"
)

ReconnectCallback = Callable[[], Awaitable[None]]
DownCallback = Callable[[], Awaitable[None]]


def _key_of(data: Any) -> str | None:
    """The wake key of a notification: ``{"key": K}``; any other payload has none."""
    if not isinstance(data, dict):
        return None
    key = data.get("key")
    if isinstance(key, str) and key:
        return key
    return None


class ListenerConnectionLost(Exception):
    """The listener's connection was closed under it."""


class WakeListener:
    def __init__(  # noqa: PLR0913 - explicit collaborators and keyword options, no natural parameter object
        self,
        hub: WakeHub,
        connect: Callable[..., Awaitable[Any]] = connect_listener,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        on_reconnect: list[ReconnectCallback] | None = None,
        on_down: list[DownCallback] | None = None,
    ) -> None:
        self._hub = hub
        self._connect = connect
        self._sleep = sleep
        self._clock = clock
        self._on_reconnect = on_reconnect if on_reconnect is not None else []  # read live: later additions count
        self._on_down = on_down if on_down is not None else []  # read live as well
        self._callback_tasks: set[asyncio.Task] = set()
        self._task: asyncio.Task | None = None
        self._conn: Any = None
        self._up = True  # so the first failure, even before any connect, is logged once
        self._down_since: float | None = clock()
        self._ever_connected = False
        self._backoff = BACKOFF_MIN_S

    def down_since(self) -> float | None:
        """Since when the listener has had no connection (``clock`` time); ``None`` while connected."""
        return self._down_since

    def ever_connected(self) -> bool:
        """Whether the listener has completed a connect since it was created."""
        return self._ever_connected

    async def start(self) -> None:
        """Start the background task and return at once; the connect happens inside the task."""
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="feed-wake-listener")

    async def stop(self) -> None:
        """Cancel the task and close the connection; never hangs, safe to call twice."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.wait({task}, timeout=CLOSE_TIMEOUT_S)
        for callback_task in list(self._callback_tasks):
            callback_task.cancel()
        self._hub.detach_sender(clear_queue=True)
        await self._close()

    async def _run(self) -> None:
        while True:
            try:
                await self._serve()
            except Exception as exc:
                self._went_down(exc)
            if self._down_since is None:  # it was connected: this failure starts an outage
                self._down_since = self._clock()
                self._run_callbacks(self._on_down, "on-down")
            self._hub.detach_sender(clear_queue=False)
            await self._close()
            delay = self._backoff
            self._backoff = min(self._backoff * 2, BACKOFF_MAX_S)
            await self._sleep(delay)

    async def _serve(self) -> None:
        conn, lost, last_take = await self._open()
        while True:
            # Held: wait with no timeout, an idle listener sends nothing. Not held: wake up when the retake is due.
            timeout = None if process_lock.holds_lock() else max(0.0, last_take + LOCK_RETAKE_S - self._clock())
            batch = asyncio.ensure_future(self._hub.next_batch())
            gone = asyncio.ensure_future(lost.wait())
            try:
                await asyncio.wait({batch, gone}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            finally:
                batch.cancel()
                gone.cancel()
            self._raise_if_lost(conn, lost, batch)
            if batch.done() and not batch.cancelled():
                await self._notify_batch(conn, *batch.result())
            if not process_lock.holds_lock() and self._clock() - last_take >= LOCK_RETAKE_S:
                last_take = self._clock()
                await self._take_lock(conn)

    async def _open(self) -> tuple[Any, asyncio.Event, float]:
        """Connect, listen, take the lock; returns the connection, its lost flag and the time of the first take."""
        conn = await self._connect(timeout=CONNECT_TIMEOUT_S)
        self._conn = conn
        lost = asyncio.Event()
        conn.add_termination_listener(lambda _conn: lost.set())
        await self._set_keepalives(conn)
        self._hub.attach_sender()  # before LISTEN, so a commit during setup still queues its NOTIFY
        await asyncio.wait_for(conn.add_listener(CHANNEL, self._on_notify), STATEMENT_TIMEOUT_S)
        self._up = True
        self._ever_connected = True
        self._down_since = None
        self._backoff = BACKOFF_MIN_S
        self._hub.wake_all()
        await self._take_lock(conn)
        last_take = self._clock()
        self._run_callbacks(self._on_reconnect, "on-reconnect")
        return conn, lost, last_take

    def _raise_if_lost(self, conn: Any, lost: asyncio.Event, batch: asyncio.Future) -> None:
        if lost.is_set() or conn.is_closed():
            if batch.done() and not batch.cancelled():
                self._hub.requeue(*batch.result())  # done in the round the close was seen
            raise ListenerConnectionLost

    async def _notify_batch(self, conn: Any, keys: Any, rescan: bool) -> None:
        """Send the batch; after an overflow one wake-all payload goes in its place, and this process wakes all too
        (its own echo is dropped)."""
        names = [WAKE_ALL_KEY] if rescan else sorted(keys)
        payloads = [json.dumps({"key": key}) for key in names]
        try:
            await conn.execute(_NOTIFY_SQL, CHANNEL, payloads, timeout=STATEMENT_TIMEOUT_S)
        except BaseException:
            self._hub.requeue(keys, rescan)  # taken from the queue already: the reconnect sends it
            raise
        if rescan:
            self._hub.wake_all()

    @staticmethod
    async def _set_keepalives(conn: Any) -> None:
        set_socket_keepalives(conn)
        try:
            await conn.execute(_KEEPALIVE_SQL, timeout=STATEMENT_TIMEOUT_S)
        except Exception as exc:
            logger.warning(f"Feed wake listener could not set the TCP keepalives: {type(exc).__name__}")

    @staticmethod
    async def _take_lock(conn: Any) -> None:
        """Try this process's lock once; a refusal or a failure leaves it for the next timed retry."""
        try:
            taken = await conn.fetchval(
                _LOCK_SQL, process_lock.NAMESPACE, process_lock.PROCESS_KEY, timeout=STATEMENT_TIMEOUT_S
            )
        except Exception as exc:
            logger.debug(f"Process lock take failed, retried after LOCK_RETAKE_S: {type(exc).__name__}")
            return
        process_lock.set_held(bool(taken))

    def _run_callbacks(self, callbacks: list[ReconnectCallback], kind: str) -> None:
        for callback in list(callbacks):
            task = asyncio.create_task(self._run_callback(callback, kind), name=f"feed-wake-{kind}")
            self._callback_tasks.add(task)
            task.add_done_callback(self._callback_tasks.discard)

    @staticmethod
    async def _run_callback(callback: ReconnectCallback, kind: str) -> None:
        try:
            await callback()
        except Exception as exc:
            logger.warning(f"Feed wake {kind} callback failed: {type(exc).__name__}")

    def _on_notify(self, conn: Any, pid: int, channel: str, payload: str) -> None:  # noqa: ARG002 - signature fixed by the protocol or callback
        try:
            if pid == conn.get_server_pid():
                return  # our own echo: the commit already woke this process's waiters
            data = json.loads(payload)
        except Exception as exc:
            logger.debug(f"Feed wake notification dropped: {type(exc).__name__}")
            return
        key = _key_of(data)
        if key == WAKE_ALL_KEY:
            self._hub.wake_all()
        elif key:
            self._hub.wake(key)

    def _went_down(self, exc: Exception) -> None:
        if self._up:
            self._up = False
            logger.warning(f"Feed wake listener is down: {type(exc).__name__}")

    async def _close(self) -> None:
        process_lock.set_held(False)  # the lock lives and dies with the connection
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            await asyncio.wait_for(conn.close(), CLOSE_TIMEOUT_S)
        except asyncio.CancelledError:
            self._terminate(conn)
            raise
        except Exception:
            self._terminate(conn)

    @staticmethod
    def _terminate(conn: Any) -> None:
        with contextlib.suppress(Exception):
            conn.terminate()
