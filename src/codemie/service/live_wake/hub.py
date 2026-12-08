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

"""Per-key waiter registry and send queue for the conversation live feed's cross-pod wake.

``WakeHub`` is one process's meeting point between commits and the long polls: a poll ``arm``s a waiter for an opaque
wake key (``feed_wake``: ``session:<id>``, ``conversation:<id>``) before it scans, so a wake that lands between the scan
and the ``wait`` is not lost. A commit (``committed``) wakes this process's waiters at once and, while a
``WakeListener`` is attached, queues the keys for sending over PostgreSQL ``NOTIFY``; a notification from another
process arrives through ``wake``. A wake for a key nobody waits on allocates nothing. There is no periodic
re-scan: while the listener is down the feed stops serving (``feed_live``) and clients resync.

The post-commit hook takes the keys marked on the committed session and hands them to the installed hub on its loop.
Other commit work keyed on the same marks (the CodeMinions history pairs) registers through ``observe`` and receives
the taken keys, so the marks are taken exactly once.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass

from sqlalchemy import event as sa_event
from sqlalchemy.orm import Session

from codemie.configs.logger import logger
from codemie.service.feed_wake import take

# Most keys held for sending between two ``next_batch`` calls. Past it the queue is dropped as a whole and a rescan is
# owed: the listener sends one wake-all in place of the lost keys.
MAX_QUEUED = 1000


@dataclass(frozen=True)
class Armed:
    """A registered waiter: the key it waits on and the event a wake sets."""

    key: str
    event: asyncio.Event


class WakeHub:
    def __init__(self) -> None:
        self._waiters: dict[str, set[asyncio.Event]] = {}
        self._sending = False
        # Set by ``attach_sender``, cleared only by a stopping detach: a failure detach keeps queueing commits.
        self._queueing = False
        self._queued: set[str] = set()
        self._queue_event = asyncio.Event()
        self._overflowing = False
        self._rescan = False
        # Whether a cross-process listener is expected (PostgreSQL): its wakes are reliable only while it is up.
        self.expects_listener = False
        # Feed-only signal, set while a detached listener is down; sets no waiter, so ``watch`` never sees it.
        self.down = asyncio.Event()

    @property
    def reliable(self) -> bool:
        """Whether every commit that matters reaches this process's waiters: always without a listener (one process),
        else only while the listener is up. While False, open feeds end and new ones are refused."""
        return not self.expects_listener or self._sending

    def arm(self, key: str) -> Armed:
        event = asyncio.Event()
        self._waiters.setdefault(key, set()).add(event)
        return Armed(key, event)

    async def wait(self, armed: Armed, timeout: float, shutdown: asyncio.Event) -> bool:
        """True when woken, False on timeout or shutdown. The waiter is always removed from the registry."""
        return await self.wait_any((armed,), timeout, shutdown)

    async def wait_any(
        self, armed: Sequence[Armed], timeout: float, shutdown: asyncio.Event, extra: asyncio.Event | None = None
    ) -> bool:
        """True when any of ``armed`` is woken, False on timeout, shutdown or ``extra`` (no waiter fired). Every waiter
        is always removed."""
        woken = [asyncio.ensure_future(one.event.wait()) for one in armed]
        stopped = asyncio.ensure_future(shutdown.wait())
        extras = [asyncio.ensure_future(extra.wait())] if extra is not None else []
        try:
            await asyncio.wait({*woken, stopped, *extras}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            return any(one.event.is_set() for one in armed)
        finally:
            for task in (*woken, stopped, *extras):
                task.cancel()
            for one in armed:
                self._discard(one)

    def disarm(self, armed: Armed) -> None:
        """Release a waiter that is not going to be waited on (``wait`` releases its own); safe to repeat."""
        self._discard(armed)

    def committed(self, keys: Collection[str]) -> None:
        """Runs on the loop thread after a commit: wake local waiters, queue the keys for sending."""
        for key in keys:
            self.wake(key)
        if self._queueing and keys:
            self._enqueue(keys)

    def wake(self, key: str) -> None:
        for event in self._waiters.get(key, ()):
            event.set()

    def wake_all(self) -> None:
        for events in self._waiters.values():
            for event in events:
                event.set()

    def attach_sender(self) -> None:
        self._sending = True
        self._queueing = True
        self.down.clear()

    def detach_sender(self, clear_queue: bool) -> None:
        """Mark the sender gone and ``down``. A stop (``clear_queue=True``) drops the queue and stops queueing; a
        failure keeps both so the reconnect sends what was committed meanwhile."""
        self._sending = False
        self.down.set()
        if clear_queue:
            self._queueing = False
            self._queued.clear()
            self._queue_event.clear()
            self._overflowing = False
            self._rescan = False

    def requeue(self, keys: Collection[str], rescan: bool = False) -> None:
        """Put back a batch ``next_batch`` returned whose send failed, so the reconnect sends it; dropped once a stop
        ended the queueing. ``rescan`` restores the flag the batch carried."""
        if not self._queueing:
            return
        if rescan:
            self._rescan = True
            self._queue_event.set()
        if keys:
            self._enqueue(keys)

    async def next_batch(self) -> tuple[set[str], bool]:
        """Wait for queued keys or an owed rescan, then return and clear them: ``(keys, rescan)``. ``rescan`` means the
        queue overflowed and its keys are lost; the caller sends a wake-all instead."""
        while not self._queued and not self._rescan:
            self._queue_event.clear()
            await self._queue_event.wait()
        batch, self._queued = self._queued, set()
        rescan, self._rescan = self._rescan, False
        self._queue_event.clear()
        return batch, rescan

    def _discard(self, armed: Armed) -> None:
        events = self._waiters.get(armed.key)
        if events is None:
            return
        events.discard(armed.event)
        if not events:
            del self._waiters[armed.key]

    def _enqueue(self, keys: Collection[str]) -> None:
        self._queued.update(keys)
        if len(self._queued) > MAX_QUEUED:
            self._queued.clear()
            self._rescan = True
            if not self._overflowing:
                self._overflowing = True
                logger.warning("Feed wake queue overflowed; dropping queued wakes (a wake-all makes them up)")
            self._queue_event.set()
            return
        self._overflowing = False
        self._queue_event.set()


_hub: WakeHub | None = None
_loop: asyncio.AbstractEventLoop | None = None
# Commit work keyed on the same marks: ``(on_commit(session, keys), on_rollback(session))`` in registration order.
_observers: list[tuple[Callable[[Session, set[str]], None], Callable[[Session], None]]] = []


def install(hub: WakeHub, loop: asyncio.AbstractEventLoop) -> None:
    """Make ``hub`` (running on ``loop``) the process's current hub for the commit hook."""
    global _hub, _loop
    _hub, _loop = hub, loop


def uninstall(hub: WakeHub | None = None) -> None:
    """Clear the installed hub; with ``hub`` only when it is the installed one (a later install stays)."""
    global _hub, _loop
    if hub is not None and _hub is not hub:
        return
    _hub, _loop = None, None


def current() -> WakeHub | None:
    """The installed hub, or None."""
    return _hub


def feed_live(hub: WakeHub | None) -> bool:
    """Whether the live feed may serve: False when there is no hub or its wakes are not reliable."""
    return hub is not None and hub.reliable


def wake_local_threadsafe(key: str) -> None:
    """Wake local waiters of ``key`` from any thread (no NOTIFY); a missing or closed loop is logged by type name."""
    hub, loop = _hub, _loop
    if hub is None or loop is None:
        return
    try:
        loop.call_soon_threadsafe(hub.wake, key)
    except RuntimeError as exc:  # the loop is closed: nothing left to wake
        logger.warning(f"Local feed wake skipped: {type(exc).__name__}")


def observe(on_commit: Callable[[Session, set[str]], None], on_rollback: Callable[[Session], None]) -> None:
    """Register commit work: ``on_commit`` gets each committed session and the keys taken from it (maybe empty),
    ``on_rollback`` each rolled back session. Both run inside the commit and must not raise; registered once."""
    if all(registered != on_commit for registered, _ in _observers):
        _observers.append((on_commit, on_rollback))


def _after_commit(session: Session) -> None:
    """Hand the wake keys marked on ``session`` to the current hub on its loop, then to the observers; no database
    work here, and never raises into a commit."""
    try:
        keys = take(session)
    except Exception as exc:
        logger.warning(f"Feed wake hook failed: {type(exc).__name__}")
        keys = set()
    if keys:
        try:
            hub, loop = _hub, _loop
            if hub is not None and loop is not None:
                loop.call_soon_threadsafe(hub.committed, keys)
        except Exception as exc:  # a failed wake only costs latency until the next wake or reconnect
            logger.warning(f"Feed wake hook failed: {type(exc).__name__}")
    for on_commit, _ in _observers:
        try:
            on_commit(session, keys)
        except Exception as exc:
            logger.warning(f"Feed wake commit observer failed: {type(exc).__name__}")


def _after_rollback(session: Session) -> None:
    try:
        take(session)
    except Exception as exc:
        logger.warning(f"Feed wake hook failed: {type(exc).__name__}")
    for _, on_rollback in _observers:
        try:
            on_rollback(session)
        except Exception as exc:
            logger.warning(f"Feed wake rollback observer failed: {type(exc).__name__}")


def _register_listeners() -> None:
    """Register the hook on the ``Session`` class once; never removed (``uninstall`` only clears the hub)."""
    if not sa_event.contains(Session, "after_commit", _after_commit):
        sa_event.listen(Session, "after_commit", _after_commit)
    if not sa_event.contains(Session, "after_rollback", _after_rollback):
        sa_event.listen(Session, "after_rollback", _after_rollback)


_register_listeners()
