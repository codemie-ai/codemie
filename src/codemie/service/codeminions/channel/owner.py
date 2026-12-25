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

"""The owner supervisor: which sessions this process polls (spec "Owner and lease", AC3, AC4, RUN-7).

One supervisor per process, started by the lifespan. Its owner id is the host name plus a random value drawn at
``start()``, so a restarted container or a second worker never inherits a predecessor's leases.

- **Supervisor pass** (every ``period_s``): reap finished poll tasks, restart one only while its lease is still held
  and its deadline has not passed, claim free or expired leases up to the capacity, start one ``SessionPoller`` per
  newly held session, and wake the poll task of every session whose binding has ``hello_due`` set (so a ``hello``
  requested on any pod is sent by the owner within one period). When the pass ends at capacity, it counts the
  pollable sessions nobody holds and logs a warning (RUN-7).
- **Renew loop** (its own task, every ``renew_s``): one ``renew`` of the sessions with a live poll task, through a
  dedicated engine whose pool never waits longer than the renew period, run on the owner's own one-thread executor
  (created by ``start()``, shut down without waiting by ``stop()``), so a renew never queues behind the calls other
  code offloads to the default executor, and a blocked renew thread never delays ``stop()``. The release stays on the
  default executor (best effort: an unreleased lease expires). The renew path runs no hook and never touches the
  session row. A session the renew does not return is dropped (its poller stopped).
- **Self-fence**: each session holds a ``LeaseGrant`` (``codemie.core.lease``) from its last successful renew (or
  claim): the database's expiry minus its clock (the TTL), shortened by the renew period, carried from the time the
  renew was sent on this process's monotonic clock. Its ``deadline`` is that send time plus TTL minus the renew period.
  The first line is the send-path fence: each poll task gets a predicate over ``_grants`` (true while the grant has
  time left, false once it ran out or the entry is gone), so after the deadline no router call leaves the task and no
  late answer is acted on. The second line is cancellation: a session whose deadline passes (or whose lease another
  owner took) has its poll task cancelled, whatever the renew outcome and wherever the task is in its cycle, so a
  stalled database never leaves two pods talking to one session. Only shutdown lets a poll task finish its current
  step.
- **Write fence**: every lease carries a fencing ``epoch`` (``_epochs``, from claim, renew and held; it only grows).
  Each poll task writes as ``OwnerToken(session, owner, epoch view)``, so every commit it makes checks the lease row's
  owner and epoch in the same transaction. A refused commit (``LeaseLost``) at the current epoch is a lost lease: the
  grant is dropped and the poll task cancelled. Sends to the host carry that epoch too (``lease_epoch`` on every
  ``hello`` and message, contract 257a937): the host fences on it and refuses a lower one than it has accepted with
  ``409 stale_lease``, so a pod that lost the lease is refused by the host as well as by its own fences. The epoch of
  a session never decreases (``codeminions_lease_repository``, epoch rule).

Logs carry the owner id, session ids, counts and error type names only.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import secrets
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import Engine

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from codemie.configs.logger import logger
from codemie.core.lease import LeaseGrant
from codemie.core.thread_context import ContextExecutor
from codemie.repository.codeminions_lease_repository import CodeMinionsLeaseRepository, OwnerLease, OwnerToken
from codemie.service.codeminions import feature
from codemie.service.codeminions.channel.client import ChannelTiming
from codemie.service.codeminions.channel.poller import PollerDeps, SessionPoller

# Router connections kept free of long polls: sends, acks, hellos and health checks of every session share the
# router client's pool with the polls (one connection per owned session at most), so the poll capacity is capped at
# the pool size minus this headroom (200 - 50 = 150 against a measured 40 concurrent polls).
ROUTER_POOL_HEADROOM = 50


@dataclass(frozen=True)
class OwnerParams:
    """The lease timing and the capacity of one owner."""

    ttl_s: float
    renew_s: float
    period_s: float
    max_sessions: int
    router_pool_size: int

    @classmethod
    def from_config(cls, timing: ChannelTiming) -> OwnerParams:
        """The lease timing from config; the pool size from the channel transport's ``timing``."""
        return cls(
            ttl_s=config.CODEMINIONS_OWNER_TTL_S,
            renew_s=config.CODEMINIONS_OWNER_RENEW_S,
            period_s=config.CODEMINIONS_OWNER_SUPERVISOR_PERIOD_S,
            max_sessions=config.CODEMINIONS_OWNER_MAX_SESSIONS,
            router_pool_size=timing.pool_size,
        )

    @property
    def fence_s(self) -> float:
        """How long after a successful renew is sent this process may keep polling: TTL minus the renew period."""
        return self.ttl_s - self.renew_s


def capacity(max_sessions: int, router_pool_size: int) -> int:
    """``max_sessions`` clamped to the router pool size minus ``ROUTER_POOL_HEADROOM`` (at least 1), with a warning."""
    ceiling = max(router_pool_size - ROUTER_POOL_HEADROOM, 1)
    if max_sessions > ceiling:
        logger.warning(
            f"CodeMinions owner capacity clamped: max_sessions={max_sessions} router_pool_size={router_pool_size} "
            f"headroom={ROUTER_POOL_HEADROOM} used={ceiling}"
        )
        return ceiling
    return max(max_sessions, 0)


def renew_engine(renew_s: float) -> Engine:
    """The renew loop's own one-connection engine; a checkout never waits longer than the renew period."""
    return PostgresClient.create_dedicated_engine(pool_size=1, pool_timeout=renew_s)


@dataclass
class _PollTask:
    poller: SessionPoller
    task: asyncio.Task


def _grant(lease: OwnerLease, sent: float, margin_s: float) -> LeaseGrant:
    """The self-fence of one lease the database granted: its expiry less ``margin_s``, from the request's send time."""
    return LeaseGrant(until=lease.until - timedelta(seconds=margin_s), db_now=lease.db_now, received_at=sent)


@dataclass
class _Renewal:
    sent: float
    session_ids: list[str]
    future: asyncio.Future


class OwnerSupervisor:
    """Claims, renews and polls the sessions of one owner. ``start()`` in the lifespan, ``stop()`` at shutdown."""

    def __init__(  # noqa: PLR0913  # the shared deps, the two lease repositories, the timing and the test seams
        self,
        deps: PollerDeps,
        *,
        lease_repo: CodeMinionsLeaseRepository,
        renew_lease_repo: CodeMinionsLeaseRepository,
        params: OwnerParams | None = None,
        poller_options: dict[str, Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        host_name: str | None = None,
    ) -> None:
        self._deps = deps
        self._leases = lease_repo
        self._renew_leases = renew_lease_repo
        self._params = params or OwnerParams.from_config(deps.client.timing)
        self._poller_options = dict(poller_options or {})
        self._clock = clock
        self._sleep = sleep
        self._host_name = host_name or socket.gethostname()
        self._owner_id: str | None = None
        self._limit = 0
        self._loops: list[asyncio.Task] = []
        self._tasks: dict[str, _PollTask] = {}
        self._stopping: set[asyncio.Task] = set()
        self._grants: dict[str, LeaseGrant] = {}
        self._epochs: dict[str, int] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._renewal: _Renewal | None = None
        self._renew_executor: ContextExecutor | None = None

    @property
    def host_name(self) -> str:
        return self._host_name

    @property
    def owner_id(self) -> str | None:
        """None before ``start()``; a fresh value on every start."""
        return self._owner_id

    def polling(self) -> set[str]:
        """Ids of the sessions with a live poll task on this process."""
        return {sid for sid, entry in self._tasks.items() if not entry.task.done()}

    # must run on the event loop: calls get_running_loop / create_task
    async def start(self) -> None:  # NOSONAR(S7503)
        if self._loops:
            return
        self._owner_id = f"{self._host_name}-{secrets.token_hex(6)}"
        self._loop = asyncio.get_running_loop()
        self._limit = capacity(self._params.max_sessions, self._params.router_pool_size)
        # A new executor per start: a shut-down executor refuses new work.
        self._renew_executor = ContextExecutor(max_workers=1, thread_name_prefix="codeminions-renew", keep_time=False)
        self._loops = [
            asyncio.create_task(self._supervise(), name="codeminions-owner-supervisor"),
            asyncio.create_task(self._renew_loop(), name="codeminions-owner-renew"),
        ]
        logger.info(f"CodeMinions owner started: owner={self._owner_id} capacity={self._limit}")

    async def stop(self) -> None:
        """Stop the loops and every poll task, then release this owner's leases (best effort)."""
        for loop in self._loops:
            loop.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)
        self._loops = []
        if self._renewal is not None:
            self._renewal.future.cancel()  # an in-flight renew thread finishes on its own; nobody waits for it
        if self._renew_executor is not None:
            self._renew_executor.shutdown(wait=False, cancel_futures=True)
            self._renew_executor = None
        session_ids = list(self._tasks)
        for session_id in session_ids:
            self._stop_poller(session_id, cancel=False)
        if self._stopping:
            _, pending = await asyncio.wait(set(self._stopping), timeout=self._params.renew_s)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        self._grants.clear()
        self._epochs.clear()
        self._renewal = None
        await self._release(session_ids)
        logger.info(f"CodeMinions owner stopped: owner={self._owner_id} sessions={len(session_ids)}")

    # --- supervisor pass --------------------------------------------------------------------------------------------

    async def _supervise(self) -> None:
        while True:
            try:
                await self._pass()
            except Exception as error:
                logger.warning(f"CodeMinions owner pass failed: owner={self._owner_id} error={type(error).__name__}")
            await self._sleep(self._params.period_s)

    async def _pass(self) -> None:
        self._reap()
        await self._restart_held()
        room = self._limit - len(self._tasks)
        won = await self._claim(room) if room > 0 else []
        if len(won) >= room:  # at capacity: sessions may be left without an owner
            await self._warn_unowned()
        await self._wake_hello_due()

    def _reap(self) -> None:
        done = [session_id for session_id, entry in self._tasks.items() if entry.task.done()]
        for session_id in done:
            entry = self._tasks.pop(session_id)
            if not entry.task.cancelled() and entry.task.exception() is not None:
                error = type(entry.task.exception()).__name__
                logger.warning(f"CodeMinions poll task failed: session={session_id} error={error}")

    async def _restart_held(self) -> None:
        """Restart a finished poll task only while this owner still holds its lease and its deadline is ahead."""
        held = await asyncio.to_thread(self._leases.held, self._owner_id)
        for lease in held:
            self._note_epoch(lease)
            grant = self._grants.get(lease.session_id)
            if lease.session_id not in self._tasks and grant is not None and not grant.expired(self._clock):
                self._start_poller(lease.session_id)

    async def _claim(self, room: int) -> list[OwnerLease]:
        sent = self._clock()
        cleanup_only = not await feature.codeminions_enabled_fresh_async()

        def claim() -> list[OwnerLease]:
            # A session whose current binding a newer build wrote (above this build's current()) is not claimed.
            # current() reads the contract index file, so it runs in the worker thread too.
            if cleanup_only:
                return self._leases.claim(
                    self._owner_id,
                    room,
                    self._params.ttl_s,
                    current=contract_module.current(),
                    cleanup_only=True,
                )
            return self._leases.claim(
                self._owner_id,
                room,
                self._params.ttl_s,
                current=contract_module.current(),
            )

        won = await asyncio.to_thread(claim)
        for lease in won:
            self._grants[lease.session_id] = _grant(lease, sent, self._params.renew_s)
            self._note_epoch(lease)
            if lease.session_id not in self._tasks:
                self._start_poller(lease.session_id)
        if won:
            sessions = [lease.session_id for lease in won]
            logger.info(f"CodeMinions owner claimed: owner={self._owner_id} sessions={sessions}")
        return won

    def _note_epoch(self, lease: OwnerLease) -> None:
        """Keep the newest epoch the database returned: a renew answered after this owner's own re-claim carries the
        older one."""
        self._epochs[lease.session_id] = max(self._epochs.get(lease.session_id, 0), lease.epoch)

    async def _warn_unowned(self) -> None:
        cleanup_only = not await feature.codeminions_enabled_fresh_async()
        if cleanup_only:
            remaining = await asyncio.to_thread(
                lambda: self._leases.free_count(current=contract_module.current(), cleanup_only=True)
            )
        else:
            remaining = await asyncio.to_thread(lambda: self._leases.free_count(current=contract_module.current()))
        if remaining:
            held = len(self._tasks)
            logger.warning(
                f"CodeMinions pollable sessions without an owner: unowned={remaining} held={held} "
                f"capacity={self._limit} owner={self._owner_id}",
                extra={
                    "alert": "codeminions_owner_capacity",
                    "unowned": remaining,
                    "held": held,
                    "capacity": self._limit,
                    "owner": self._owner_id,
                },
            )

    async def _wake_hello_due(self) -> None:
        if not self._tasks:
            return
        bindings = await asyncio.to_thread(self._deps.sessions.open_bindings)
        for binding in bindings:
            entry = self._tasks.get(binding.session_id)
            if binding.hello_due and entry is not None:
                entry.poller.wake()

    # --- renew loop -------------------------------------------------------------------------------------------------

    async def _renew_loop(self) -> None:
        while True:
            try:
                await self._renew_once()
            except Exception as error:
                logger.warning(f"CodeMinions lease renew failed: owner={self._owner_id} error={type(error).__name__}")
            self._fence_expired()
            await self._sleep(self._renew_delay())

    async def _renew_once(self) -> None:
        """Send one renew (or keep waiting for the one in flight) until the earliest deadline of what it covers."""
        if self._renewal is None:
            session_ids = sorted(self.polling())
            if not session_ids:
                return
            sent = self._clock()
            future = asyncio.get_running_loop().run_in_executor(
                self._renew_executor,
                self._renew_leases.renew,
                self._owner_id,
                session_ids,
                self._params.ttl_s,
            )
            self._renewal = _Renewal(sent, session_ids, future)
        renewal = self._renewal
        done, _ = await asyncio.wait({renewal.future}, timeout=self._time_left(renewal.session_ids))
        if not done:
            logger.warning(f"CodeMinions lease renew stalled: owner={self._owner_id}")
            return
        self._renewal = None
        self._apply_renewal(renewal, {lease.session_id: lease for lease in renewal.future.result()})

    def _apply_renewal(self, renewal: _Renewal, renewed: dict[str, OwnerLease]) -> None:
        deadline = renewal.sent + self._params.fence_s
        for session_id in renewal.session_ids:
            current = self._grants.get(session_id)
            lease = renewed.get(session_id)
            if lease is not None:
                self._note_epoch(lease)
                grant = _grant(lease, renewal.sent, self._params.renew_s)
                if current is None or grant.deadline > current.deadline:
                    self._grants[session_id] = grant
            elif current is None or current.deadline <= deadline:
                # not re-claimed after this renew was sent: the lease is gone
                self._drop(session_id)
                if self._stop_poller(session_id):
                    logger.info(f"CodeMinions lease lost: owner={self._owner_id} session={session_id}")

    def _fence_expired(self) -> None:
        """Stop polling every session whose deadline has passed, whatever the renew outcome."""
        expired = [session_id for session_id, grant in self._grants.items() if grant.expired(self._clock)]
        fenced = 0
        for session_id in expired:
            self._drop(session_id)
            fenced += self._stop_poller(session_id)
        if fenced:
            logger.warning(f"CodeMinions owner self-fenced: owner={self._owner_id} sessions={fenced}")

    def _time_left(self, session_ids: list[str]) -> float:
        left = [self._grants[sid].remaining(self._clock) for sid in session_ids if sid in self._grants]
        return max(min(left), 0.0) if left else 0.0

    def _renew_delay(self) -> float:
        """The renew period, shortened so a deadline falling inside it is checked on time."""
        upcoming = [grant.remaining(self._clock) for sid, grant in self._grants.items() if sid in self._tasks]
        return max(min([self._params.renew_s, *upcoming]), 0.0)

    def _drop(self, session_id: str) -> None:
        """Forget the session's lease: its send-path fence closes and its writes carry no epoch."""
        self._grants.pop(session_id, None)
        self._epochs.pop(session_id, None)

    # --- poll tasks -------------------------------------------------------------------------------------------------

    def _start_poller(self, session_id: str) -> None:
        release = functools.partial(self._leases.release, self._owner_id)
        poller = SessionPoller(
            session_id,
            self._deps,
            release=release,
            may_send=self._fence_of(session_id),
            owner=self._token_of(session_id),
            **self._poller_options,
        )
        task = asyncio.create_task(poller.run(), name=f"codeminions-poll-{session_id}")
        self._tasks[session_id] = _PollTask(poller, task)

    def _fence_of(self, session_id: str) -> Callable[[], bool]:
        """The send-path fence of ``session_id``: a view of its deadline (never a copy), true while this owner's clock
        is before it, false once it passed (as ``_fence_expired`` sees it) or the entry is gone."""

        def may_send() -> bool:
            grant = self._grants.get(session_id)
            return grant is not None and not grant.expired(self._clock)

        return may_send

    def _token_of(self, session_id: str) -> OwnerToken:
        """The write fence of ``session_id``: its epoch is a view of ``_epochs`` (a re-claim moves it, a dropped lease
        empties it); a refused commit reports back to the loop from whatever thread it ran on."""
        loop = self._loop

        def on_lost(epoch: int | None) -> None:
            if loop is not None and not loop.is_closed():
                with contextlib.suppress(RuntimeError):  # the loop closed in between
                    loop.call_soon_threadsafe(self._write_refused, session_id, epoch)

        return OwnerToken(session_id, self._owner_id, epoch=lambda: self._epochs.get(session_id), on_lost=on_lost)

    def _write_refused(self, session_id: str, epoch: int | None) -> None:
        """A commit as owner at ``epoch`` was refused: another owner (or this one, re-claimed) holds the lease now. Only
        a refusal at the current epoch means the lease is lost; one at an older epoch raced this owner's re-claim."""
        if epoch is not None and self._epochs.get(session_id) != epoch:
            return
        self._drop(session_id)
        if self._stop_poller(session_id):
            logger.warning(f"CodeMinions lease lost on write: owner={self._owner_id} session={session_id}")

    def _stop_poller(self, session_id: str, *, cancel: bool = True) -> bool:
        """End the poll task (it releases its lease); False when none was running.

        ``cancel`` (the fence or a lost lease) cancels the task at once, so no ``hello`` or send leaves the process
        after the deadline; without it (shutdown) the task ends after its current step.
        """
        entry = self._tasks.pop(session_id, None)
        if entry is None or entry.task.done():
            return False
        entry.poller.stop()
        if cancel:
            entry.task.cancel()
        self._stopping.add(entry.task)
        entry.task.add_done_callback(self._stopping.discard)
        return True

    async def _release(self, session_ids: list[str]) -> None:
        """Drop this owner's leases on ``session_ids``; a stalled database leaves them to expire."""
        if not session_ids:
            return

        def release_all() -> None:
            for session_id in session_ids:
                with contextlib.suppress(Exception):
                    self._leases.release(self._owner_id, session_id)

        try:
            await asyncio.wait_for(asyncio.to_thread(release_all), self._params.renew_s)
        except TimeoutError:
            logger.warning(f"CodeMinions lease release timed out: owner={self._owner_id} sessions={len(session_ids)}")
