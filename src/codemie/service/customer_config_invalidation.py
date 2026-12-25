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

"""Generic cross-pod invalidation for customer configuration over PostgreSQL LISTEN/NOTIFY.

Maintains one raw asyncpg connection listening on ``CHANNEL``. When any pod updates or
resets any declared customer-config setting in ``customer_config_service``, it broadcasts
a ``pg_notify``; every other pod refreshes its ``OverrideCache`` immediately instead of
waiting for the 60 s cache TTL.

Degrades gracefully on non-PostgreSQL backends (e.g. SQLite in tests) or when the
listener connection is temporarily down: ``customer_config_service.ensure_fresh_overrides_async``
and ``ensure_fresh_overrides_sync`` provide single-flight coalesced fallback reads.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any

from codemie.clients.postgres import PostgresClient
from codemie.clients.postgres_listener import KEEPALIVE, connect_listener, set_socket_keepalives
from codemie.configs.logger import logger

CHANNEL = "codemie_customer_config_changed"

STATEMENT_TIMEOUT_S = 5.0
CONNECT_TIMEOUT_S = 10.0
BACKOFF_MIN_S = 1.0
BACKOFF_MAX_S = 30.0
RETRY_BACKOFF_MIN_S = 1.0
RETRY_BACKOFF_MAX_S = 30.0
CLOSE_TIMEOUT_S = 2.0

_NOTIFY_SQL = "SELECT pg_notify($1, $2)"
_KEEPALIVE_SQL = (
    f"SET tcp_keepalives_idle = {KEEPALIVE.idle_s}; SET tcp_keepalives_interval = {KEEPALIVE.interval_s}; "
    f"SET tcp_keepalives_count = {KEEPALIVE.count}; SET tcp_user_timeout = {KEEPALIVE.user_timeout_ms}"
)

InvalidateCallback = Callable[[], Awaitable[None]]

_listener: CustomerConfigInvalidationListener | None = None


def listens_on_postgres() -> bool:
    """Whether the application database is PostgreSQL, the only database with LISTEN/NOTIFY."""
    try:
        return PostgresClient.get_engine().dialect.name == "postgresql"
    except Exception:
        return False


class CustomerConfigInvalidationListener:
    """Background PostgreSQL LISTEN/NOTIFY relay for all customer-config overrides."""

    def __init__(
        self,
        on_invalidate: InvalidateCallback,
        connect: Callable[..., Awaitable[Any]] = connect_listener,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._on_invalidate = on_invalidate
        self._connect = connect
        self._sleep = sleep
        self._task: asyncio.Task[None] | None = None
        self._refresh_tasks: set[asyncio.Task[None]] = set()
        self._refresh_task: asyncio.Task[None] | None = None
        self._refresh_gen = 0
        self._conn: Any = None
        self._connected = False
        self._dirty = False
        self._up = True
        self._backoff = BACKOFF_MIN_S

    def is_connected(self) -> bool:
        return self._connected and self._conn is not None and not self._conn.is_closed()

    def is_dirty(self) -> bool:
        return self._dirty

    def start(self) -> None:
        """Start the background listener task without blocking startup."""
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="customer-config-invalidation-listener")

    async def stop(self) -> None:
        """Cancel the listener task and close the connection; safe to call twice."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.wait({task}, timeout=CLOSE_TIMEOUT_S)
        refresh_tasks = list(self._refresh_tasks)
        for refresh_task in refresh_tasks:
            refresh_task.cancel()
        if refresh_tasks:
            await asyncio.wait(set(refresh_tasks), timeout=CLOSE_TIMEOUT_S)
        self._refresh_task = None
        self._connected = False
        await self._close()

    async def notify(self, component_id: str) -> bool:
        """Send a NOTIFY on this listener's connection if currently connected."""
        conn = self._conn
        if not self.is_connected() or conn is None:
            return False
        await conn.execute(_NOTIFY_SQL, CHANNEL, component_id, timeout=STATEMENT_TIMEOUT_S)
        return True

    async def _run(self) -> None:
        while True:
            try:
                await self._serve()
            except Exception as exc:
                self._went_down(exc)
            self._connected = False
            await self._close()
            delay = self._backoff
            self._backoff = min(self._backoff * 2, BACKOFF_MAX_S)
            await self._sleep(delay)

    async def _serve(self) -> None:
        conn = await self._connect(timeout=CONNECT_TIMEOUT_S)
        self._conn = conn
        lost = asyncio.Event()
        conn.add_termination_listener(lambda _conn: lost.set())
        await self._set_keepalives(conn)
        await asyncio.wait_for(conn.add_listener(CHANNEL, self._on_notify), STATEMENT_TIMEOUT_S)
        # Mark dirty before exposing connected=True so fallback reads refresh until initial reload succeeds.
        self._dirty = True
        self._refresh_gen += 1
        self._connected = True
        self._up = True
        self._backoff = BACKOFF_MIN_S
        # Refresh on every (re)connect so changes missed during an outage take effect immediately.
        self._schedule_refresh()
        await lost.wait()

    @staticmethod
    async def _set_keepalives(conn: Any) -> None:
        set_socket_keepalives(conn)
        try:
            await conn.execute(_KEEPALIVE_SQL, timeout=STATEMENT_TIMEOUT_S)
        except Exception as exc:
            logger.warning(f"Customer config invalidation listener could not set TCP keepalives: {type(exc).__name__}")

    def _on_notify(self, conn: Any, pid: int, channel: str, payload: str) -> None:  # noqa: ARG002 - asyncpg callback signature
        try:
            if pid == conn.get_server_pid() or not payload:
                return
        except Exception as exc:
            logger.debug(f"Customer config notification dropped: {type(exc).__name__}")
            return
        self._dirty = True
        self._refresh_gen += 1
        self._schedule_refresh()

    def _schedule_refresh(self) -> None:
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        task = asyncio.create_task(self._run_refresh(), name="customer-config-invalidation-refresh")
        self._refresh_task = task
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)

    async def _run_refresh(self) -> None:
        retry_delay = RETRY_BACKOFF_MIN_S
        while True:
            gen = self._refresh_gen
            try:
                await self._on_invalidate()
            except Exception as exc:
                logger.warning(f"Customer config invalidation refresh failed: {type(exc).__name__}")
                await self._sleep(retry_delay)
                retry_delay = min(retry_delay * 2, RETRY_BACKOFF_MAX_S)
                continue
            retry_delay = RETRY_BACKOFF_MIN_S
            if self._refresh_gen == gen:
                self._dirty = False
                return

    def _went_down(self, exc: Exception) -> None:
        if self._up:
            self._up = False
            logger.warning(f"Customer config invalidation listener is down: {type(exc).__name__}")

    async def _close(self) -> None:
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


def is_invalidation_healthy() -> bool:
    """Whether the cross-pod LISTEN/NOTIFY listener is connected and caught up."""
    listener = _listener
    return listener is not None and listener.is_connected() and not listener.is_dirty()


async def notify_customer_config_changed(
    component_id: str,
    *,
    connect: Callable[..., Awaitable[Any]] = connect_listener,
) -> bool:
    """Broadcast a cross-pod invalidation for ``component_id`` over PostgreSQL NOTIFY.

    Degrades gracefully (logs and returns ``False``) when not running on PostgreSQL or if
    the notification cannot be delivered.
    """
    listener = _listener
    if listener is not None and listener.is_connected():
        try:
            if await listener.notify(component_id):
                return True
        except Exception as exc:
            logger.warning(f"Customer config notify via listener failed: {type(exc).__name__}")

    if not listens_on_postgres():
        return False

    conn = None
    try:
        conn = await connect(timeout=CONNECT_TIMEOUT_S)
        await conn.execute(_NOTIFY_SQL, CHANNEL, component_id, timeout=STATEMENT_TIMEOUT_S)
        return True
    except Exception as exc:
        logger.warning(f"Customer config notify failed: {type(exc).__name__}")
        return False
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(conn.close(), CLOSE_TIMEOUT_S)


def start_customer_config_invalidation_listener(
    *,
    listen: bool | None = None,
    on_invalidate: InvalidateCallback | None = None,
) -> CustomerConfigInvalidationListener | None:
    """Start the PostgreSQL LISTEN/NOTIFY invalidation listener when running on PostgreSQL."""
    global _listener  # noqa: PLW0603 - process-wide singleton managed by app lifespan
    should_listen = listens_on_postgres() if listen is None else listen
    if should_listen and _listener is None:
        if on_invalidate is None:
            from codemie.service.customer_config_service import refresh_overrides

            async def _refresh_strict() -> None:
                await refresh_overrides(raise_on_error=True)

            on_invalidate = _refresh_strict
        listener = CustomerConfigInvalidationListener(on_invalidate=on_invalidate)
        listener.start()
        _listener = listener
    return _listener


async def stop_customer_config_invalidation_listener() -> None:
    """Stop the listener. Safe to call multiple times."""
    global _listener  # noqa: PLW0603 - process-wide singleton managed by app lifespan
    listener, _listener = _listener, None
    if listener is not None:
        await listener.stop()
