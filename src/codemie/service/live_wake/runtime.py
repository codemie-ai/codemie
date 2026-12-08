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

"""Start and stop of the process's feed wake: the hub the commit hook wakes and, on PostgreSQL, the LISTEN/NOTIFY relay.

``rest_api/main.py`` starts it at startup whatever the CodeMinions flag says (the conversation feed is always on).
``shutdown()`` is set at stop so every waiting feed call returns at once. Neither ``start`` nor ``stop`` waits on the
database; a listener that cannot connect leaves the feed not live: streams end with a resync and new ones get 503.

``on_reconnect``/``off_reconnect`` keep the callbacks the listener runs after each of its connects, and
``on_down``/``off_down`` those it runs once when a connected listener loses its connection (never on ``stop``); both
are async callables with no arguments (see ``listener``) and may be registered before or after ``start``.
``down_since`` is ``None`` when no listener runs (none expected, or not started) and otherwise the listener's own
``down_since``: a ``time.monotonic`` time, since the listener's creation at startup until it first connects.
"""

from __future__ import annotations

import asyncio

from codemie.clients.postgres import PostgresClient
from codemie.service.live_wake.hub import WakeHub, install, uninstall
from codemie.service.live_wake.listener import DownCallback, ReconnectCallback, WakeListener

_hub: WakeHub | None = None
_listener: WakeListener | None = None
_shutdown = asyncio.Event()
_reconnect_callbacks: list[ReconnectCallback] = []
_down_callbacks: list[DownCallback] = []


def listens_on_postgres() -> bool:
    """Whether the application database is PostgreSQL, the only database with LISTEN/NOTIFY."""
    return PostgresClient.get_engine().dialect.name == "postgresql"


async def start(listen: bool) -> WakeHub:
    """Install a hub on the running loop; with ``listen`` also start the cross-process listener. Idempotent."""
    global _hub, _listener, _shutdown  # noqa: PLW0603 - process-wide singleton set at startup and shutdown
    if _hub is None:
        _shutdown = asyncio.Event()
        _hub = WakeHub()
        install(_hub, asyncio.get_running_loop())
    if listen and _listener is None:
        _hub.expects_listener = True
        listener = WakeListener(_hub, on_reconnect=_reconnect_callbacks, on_down=_down_callbacks)
        await listener.start()
        _listener = listener
    return _hub


async def stop() -> None:
    """End the waiting polls, stop the listener and uninstall the hub. Safe to call again."""
    global _hub, _listener
    hub, _hub = _hub, None
    listener, _listener = _listener, None
    _shutdown.set()
    try:
        if listener is not None:
            await listener.stop()
    finally:
        if hub is not None:
            hub.wake_all()
            uninstall(hub)


def shutdown() -> asyncio.Event:
    """The event set when the feed wake stops; waiting polls end on it."""
    return _shutdown


def on_reconnect(callback: ReconnectCallback) -> None:
    """Run ``callback`` (async, no arguments) after each connect of the listener; registering twice is a no-op."""
    if callback not in _reconnect_callbacks:
        _reconnect_callbacks.append(callback)


def off_reconnect(callback: ReconnectCallback) -> None:
    """Stop running ``callback`` on reconnect; an unknown callback is ignored."""
    if callback in _reconnect_callbacks:
        _reconnect_callbacks.remove(callback)


def on_down(callback: DownCallback) -> None:
    """Run ``callback`` (async, no arguments) once each time the connected listener loses its connection, never on
    ``stop``; registering twice is a no-op."""
    if callback not in _down_callbacks:
        _down_callbacks.append(callback)


def off_down(callback: DownCallback) -> None:
    """Stop running ``callback`` on a connection loss; an unknown callback is ignored."""
    if callback in _down_callbacks:
        _down_callbacks.remove(callback)


def down_since() -> float | None:
    """Since when (``time.monotonic``) the expected listener has had no connection; ``None`` while it is connected
    or when no listener runs."""
    listener = _listener
    return None if listener is None else listener.down_since()


def ever_connected() -> bool:
    """Whether the listener has connected at least once; ``False`` when no listener runs, so a pod on PostgreSQL
    whose listener never started reads as never connected."""
    listener = _listener
    return listener is not None and listener.ever_connected()
