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

"""The owner's poll task: one asyncio task per owned session (spec "Poll loop", AC2, AC4, AC7).

One cycle: route the stored window and ack it → a due (or takeover) ``hello`` → deliver the pending rows and react
to the error that stopped delivery → ``events(after=stored_seq, wait)`` → ``ingest`` → route → ``ack`` and
``mark_acked``. The stored window is routed before the takeover ``hello`` because ``open_generation`` resets
``acked_seq``. The task polls only in ``starting``, ``work``, ``resuming``, and in ``suspending``/``stopping`` while
the marker is in step ``host``; it waits in step ``backend`` and ends (releasing the lease) in ``suspended``,
``stopped`` or ``failed``: a poll through the router would wake a suspended sandbox.

A ``409 stale_lease`` (from a ``hello`` or a send) goes to ``HelloRunner.on_stale_lease``, which reads the lease row:
either way the task ends (``stop()``) with no retry and no Host-moved procedure; a confirmed one leaves the pending
rows for the owner that holds the lease, an impossible one has failed the session with an alarm.

``wake()`` (the supervisor, when ``hello_due`` is set) cancels the current long poll and restarts the cycle, so
``hello``, ``open_generation`` and the polls keep one order per session (3a PN-3). ``stop()`` (a lost lease or
shutdown) is checked between the steps of a cycle, so nothing more is sent once it is set.

Ownership fence, first line: ``run()`` sets the session's send-path fence (``fence.fenced``, a view of the owner's lease
deadline) for its task. Once the deadline passes, ``ChannelClient`` sends nothing, the steps of a cycle raise
``OwnershipLapsed`` between them, and a router answer that arrives after the deadline is never acted on (no
``Fenced`` reaction, no Host-moved procedure, no ``mark_acked``): the cycle sets ``_stopped`` and the task ends,
leaving outbox rows ``pending``. Background steps spawned from the task inherit its fence through the task context.
Second line: the supervisor cancels the task when the deadline passes.

Write fence: ``run()`` also writes as the owner's ``OwnerToken`` (``writing_as_owner``), so every database commit of the
task, its worker threads and its background steps (events stored, outbox marks, ``mark_acked``, the session and binding
updates of ``hello``, the Host-moved procedure and the reactions, and what routing hooks write) checks the lease row's
owner and epoch in its own transaction. A refused commit raises ``LeaseLost`` and commits nothing; the cycle stops the
task like a lapsed fence (the supervisor also cancels it), and the release afterwards runs outside the token.

While the open binding is unclaimed (a replacement binding before its first ``hello``), the first call to the host is
that ``hello``: the stored window is routed and recorded acked, but the host ``ack`` waits until the ``hello`` has
claimed the binding, and no events are polled before it. Logs carry ids, kinds, states and
error type names only, never a token or a payload.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from codemie.configs.logger import logger
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository, StoreResult
from codemie.repository.codeminions_lease_repository import LeaseLost, OwnerToken, writing_as_owner
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import SessionState, SnapshotStep
from codemie.service.codeminions.channel import fence
from codemie.service.codeminions.channel.answers import contract_for, speaking_version
from codemie.service.codeminions.channel.client import ChannelClient
from codemie.service.codeminions.channel.errors import (
    ChannelError,
    ContractNotServed,
    Fenced,
    HostMoved,
    SeqAhead,
    SeqGap,
    StaleLease,
    StreamMismatch,
    log_reason,
)
from codemie.service.codeminions.channel.hello import HelloOutcome, HelloRunner
from codemie.service.codeminions.channel.host_channel import OutboxHostChannel
from codemie.service.codeminions.channel.identity import AddressOf, CallIdentity, VersionOf, call_identity
from codemie.service.codeminions.channel.ingest import ingest
from codemie.service.codeminions.channel.reactions import FencedAction, SuspendPort, react_to_fenced
from codemie.service.codeminions.channel.routing import EventRouter
from codemie.service.codeminions.sessions.states import STEP_KINDS_BY_STATE

_POLL_STATES = frozenset({SessionState.STARTING, SessionState.WORK, SessionState.RESUMING})
_EXIT_STATES = frozenset({SessionState.SUSPENDED, SessionState.STOPPED, SessionState.FAILED})
_MOVED = (HostMoved, StreamMismatch, SeqAhead, SeqGap)  # handled by the Host-moved procedure
_ANSWERED = frozenset({HelloOutcome.CLAIMED, HelloOutcome.OPENED})


class PollMode(StrEnum):
    POLL = "poll"
    WAIT = "wait"  # step backend, or a state that waits for its next guarded update
    EXIT = "exit"  # suspended, stopped, failed or gone: the task ends and releases the lease


def poll_mode(session: Any) -> PollMode:
    """Whether the owner may poll ``session`` now. Pure: reads only its argument (None: the session is gone).

    A revoked session exits first, whatever its state or host step: its host channel closes at the flag."""
    if session is None or getattr(session, "revoked", False) or session.state in _EXIT_STATES:
        return PollMode.EXIT
    step_kind = session.step_kind
    if step_kind is not None and session.snapshot_step != SnapshotStep.HOST:
        return PollMode.WAIT
    if session.state in _POLL_STATES or step_kind in STEP_KINDS_BY_STATE.get(session.state, ()):
        return PollMode.POLL
    return PollMode.WAIT


@dataclass(frozen=True)
class PollerDeps:
    """What every poll task of one owner shares; the supervisor builds it once."""

    client: ChannelClient
    address_of: AddressOf
    router: EventRouter
    hello: HelloRunner
    channel: OutboxHostChannel
    sessions: CodeMinionsSessionRepository
    events: CodeMinionsEventRepository
    port: SuspendPort | None = None  # for the re-suspend on 409 fenced in suspended
    # The contract version a binding speaks, read on every cycle (a poll task outlives a replace).
    version_of: VersionOf = speaking_version


@dataclass(frozen=True)
class _Channel:
    """Plain values of one read: where, as whom and at which version to call the host (``call``), and the stored
    position."""

    call: CallIdentity
    generation: int  # 0: no position yet (no hello answered)
    stored_seq: int
    claimed: bool  # the open binding's first hello was answered


class SessionPoller:
    """The poll task of one owned session. ``run()`` until the session leaves the poll states or ``stop()``."""

    def __init__(  # noqa: PLR0913  # the session, the shared deps, the release hook and the timing
        self,
        session_id: str,
        deps: PollerDeps,
        *,
        release: Callable[[str], Any],
        wait_s: int = 25,
        idle_s: float = 1.0,
        backoff_s: float = 1.0,
        backoff_max_s: float = 30.0,
        may_send: Callable[[], bool] | None = None,
        owner: OwnerToken | None = None,
    ) -> None:
        # release(session_id) drops this owner's lease (run in a worker thread); it never touches the session row.
        # may_send is the owner's send-path fence for this session (a view of its lease deadline); None: no fence.
        # owner is the write fence (owner id and a view of the lease epoch); None: commits are not fenced.
        self._sid = str(session_id)
        self._deps = deps
        self._release = release
        self._wait_s = wait_s
        self._idle_s = idle_s
        self._backoff_s = backoff_s
        self._backoff_max_s = backoff_max_s
        self._may_send = may_send
        self._owner = owner
        self._delay = backoff_s
        self._wake = asyncio.Event()
        self._stopped = False
        self._takeover = True
        self._owed_ack: tuple[int, int] | None = None  # (generation, seq) routed before the binding was claimed

    @property
    def session_id(self) -> str:
        return self._sid

    def wake(self) -> None:
        """Cancel the current long poll or pause and start a new cycle (a due ``hello`` runs first)."""
        self._wake.set()

    def stop(self) -> None:
        """End the task after the current step; the lease is released."""
        self._stopped = True
        self._wake.set()

    async def run(self) -> None:
        fenced = contextlib.nullcontext() if self._may_send is None else fence.fenced(self._may_send)
        as_owner = contextlib.nullcontext() if self._owner is None else writing_as_owner(self._owner)
        try:
            with fenced, as_owner:  # this task's context: background steps it spawns inherit both fences
                while not self._stopped:
                    mode = await self._mode()
                    if mode == PollMode.EXIT:
                        return
                    if mode == PollMode.WAIT:
                        await self._pause(self._idle_s)
                    elif not await self._guarded_cycle():
                        await self._pause(self._next_delay())
        finally:
            await self._release_lease()

    # --- cycle ------------------------------------------------------------------------------------------------------

    async def _guarded_cycle(self) -> bool:
        """One cycle; False when it stopped on an error (the caller backs off). Never lets an error end the task.

        A lapsed fence ends the task with no reaction: ``OwnershipLapsed`` from a step, ``LeaseLost`` from a refused
        commit, or a router answer (a ``ChannelError``) that arrived after the deadline.
        """
        try:
            await self._cycle()
        except (fence.OwnershipLapsed, LeaseLost):
            self.stop()  # sets _stopped and ends the back-off pause at once
            return False
        except ChannelError as error:
            if not fence.may_send():  # answered after the deadline: never classified, never reacted to
                self.stop()
                return False
            try:
                return await self._on_channel_error(error)
            except LeaseLost:  # the reaction's own commit was refused: the lease is gone
                self.stop()
                return False
        except Exception as error:
            logger.error(f"CodeMinions poll cycle failed: session={self._sid} error={type(error).__name__}")
            return False
        self._delay = self._backoff_s
        return True

    async def _cycle(self) -> None:
        self._wake.clear()
        await self._route_and_ack()
        if self._stopped:
            return
        fence.check()
        outcome = await self._deps.hello.run_hello(self._sid, takeover=self._takeover)
        self._takeover = False
        if outcome == HelloOutcome.LOST:  # stale_lease the lease row confirms: the task ends, nothing retried
            self.stop()
            return
        if outcome == HelloOutcome.FAILED or self._stopped:
            return
        fence.check()
        await self._pay_owed_ack()
        fence.check()
        await self._deliver()
        if self._stopped:
            return
        fence.check()
        await self._poll()

    async def _route_and_ack(self) -> None:
        """Route the stored rows in (``acked_seq``, ``stored_seq``] and ack what was routed (the host ``ack`` waits
        for the ``hello`` while the binding is unclaimed)."""
        channel = await asyncio.to_thread(self._channel)
        if channel is None or channel.generation == 0:
            return
        seq = await self._deps.router.route_window(self._sid)
        if seq is None or self._stopped:
            return
        fence.check()  # a hook may have run past the deadline: no mark_acked, no ack
        await asyncio.to_thread(self._deps.events.mark_acked, self._sid, channel.generation, seq)
        if not channel.claimed:
            self._owed_ack = (channel.generation, seq)
            return
        await self._ack(channel.call, seq)

    async def _pay_owed_ack(self) -> None:
        """Send the host ``ack`` held back while the binding was unclaimed, if its generation is still current."""
        owed, self._owed_ack = self._owed_ack, None
        if owed is None:
            return
        channel = await asyncio.to_thread(self._channel)
        if channel is None or not channel.claimed or channel.generation != owed[0]:
            return
        await self._ack(channel.call, owed[1])

    async def _ack(self, call: CallIdentity, seq: int) -> None:
        await self._deps.client.ack(
            call.address, call.token, call.wire_session_id, call.stream, seq, version=call.contract_version
        )

    async def _deliver(self) -> None:
        result = await self._deps.channel.deliver(self._sid)
        if result.error is None:
            return
        fence.check()  # an answer after the deadline: no reaction, the row stays pending
        if not isinstance(result.error, Fenced):
            await self._on_channel_error(result.error)
            return
        if await self._react_to_fenced() != FencedAction.HELLO:
            return
        if await self._deps.hello.run_hello(self._sid) in _ANSWERED:
            again = await self._deps.channel.deliver(self._sid)
            if again.error is not None:
                logger.info(f"CodeMinions delivery held: session={self._sid} error={type(again.error).__name__}")

    async def _poll(self) -> None:
        channel = await asyncio.to_thread(self._channel)
        if channel is None or channel.generation == 0 or not channel.claimed:  # no hello answered yet: nothing to poll
            await self._pause(self._idle_s)
            return
        contract = contract_for(channel.call.contract_version)  # this cycle's binding version, never a fixed one
        max_events = contract.limits["max_events"]
        answer = await self._long_poll(channel, max_events)
        if answer is None:  # woken or stopped
            return
        stored = await ingest(
            self._deps.events,
            self._sid,
            channel.generation,
            channel.stored_seq,
            answer,
            contract,
            max_events=max_events,
            bound_session_id=channel.call.wire_session_id,
        )
        if stored == StoreResult.STALE:
            logger.warning(f"CodeMinions events of a stale generation: session={self._sid} gen={channel.generation}")
            return
        fence.check()  # the stored events wait for the next owner; nothing is routed or acked
        await self._route_and_ack()

    async def _long_poll(self, channel: _Channel, max_events: int) -> dict[str, Any] | None:
        """``events`` raced against ``wake()``; None when woken first (the poll is cancelled)."""
        call = channel.call
        poll = asyncio.create_task(
            self._deps.client.events(
                call.address,
                call.token,
                call.wire_session_id,
                call.stream,
                channel.stored_seq,
                self._wait_s,
                max_events,
                version=call.contract_version,
            )
        )
        woken = asyncio.create_task(self._wake.wait())
        try:
            await asyncio.wait({poll, woken}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (poll, woken):
                if not task.done():
                    task.cancel()
            await asyncio.wait({poll, woken})
        if poll.cancelled():
            return None
        return poll.result()

    # --- reactions --------------------------------------------------------------------------------------------------

    async def _on_channel_error(self, error: ChannelError) -> bool:
        """React to an error of a send, a poll or an ack; True when the channel is usable again at once.

        A binding at a contract version this build does not serve ends the task with no back-off: a newer one (a
        replace by a newer build raced this claim) releases the lease for that build; a retired one goes to
        ``run_hello``, which classifies it and fails the session once.
        """
        if isinstance(error, ContractNotServed):
            await self._on_unserved(error)
            return False
        if isinstance(error, StaleLease):  # never retried, never Host moved: a lost lease or a failed session
            outcome = await self._deps.hello.on_stale_lease(self._sid, error)
            logger.info(f"CodeMinions stale lease: session={self._sid} outcome={outcome}")
            self.stop()
            return False
        if isinstance(error, _MOVED):
            outcome = await self._deps.hello.on_host_moved(self._sid, error)
            logger.info(f"CodeMinions host moved: session={self._sid} error={type(error).__name__} outcome={outcome}")
            if outcome in _ANSWERED:
                self._delay = self._backoff_s
                return True
            return False
        logger.warning(
            f"CodeMinions channel error, backing off: session={self._sid} error={type(error).__name__} "
            f"reason={log_reason(error)}"
        )
        return False

    async def _on_unserved(self, error: ContractNotServed) -> None:
        if error.newer:
            logger.warning(
                f"CodeMinions session at a newer contract version, lease released: session={self._sid} "
                f"version={error.version}"
            )
        else:
            outcome = await self._deps.hello.run_hello(self._sid, takeover=True)
            logger.info(
                f"CodeMinions session at a retired contract version: session={self._sid} version={error.version} "
                f"outcome={outcome}"
            )
        self.stop()  # the task ends and run() releases the lease; stop() also cuts the caller's back-off pause short

    async def _react_to_fenced(self) -> FencedAction:
        session = await asyncio.to_thread(self._deps.sessions.get, self._sid)
        binding = await asyncio.to_thread(self._deps.sessions.open_binding, self._sid)
        if session is None or binding is None:
            return FencedAction.KEEP_PENDING
        return await react_to_fenced(session, binding, self._deps.sessions, self._deps.port)

    # --- helpers ----------------------------------------------------------------------------------------------------

    async def _mode(self) -> PollMode:
        session = await asyncio.to_thread(self._deps.sessions.get, self._sid)
        mode = poll_mode(session)
        if mode == PollMode.EXIT:
            state = None if session is None else session.state
            logger.info(f"CodeMinions poll task ends: session={self._sid} state={state}")
        return mode

    async def _pause(self, seconds: float) -> None:
        """Sleep up to ``seconds``; ``wake()`` or ``stop()`` ends it early."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake.wait(), seconds)
        self._wake.clear()

    def _next_delay(self) -> float:
        delay = self._delay
        self._delay = min(delay * 2, self._backoff_max_s)
        return delay

    async def _release_lease(self) -> None:
        try:
            await asyncio.to_thread(self._release, self._sid)
        except Exception as error:  # the lease expires on its own
            logger.warning(f"CodeMinions lease release failed: session={self._sid} error={type(error).__name__}")

    def _channel(self) -> _Channel | None:
        binding = self._deps.sessions.open_binding(self._sid)
        if binding is None or binding.token_enc is None:
            return None
        position = self._deps.events.position(self._sid)
        return _Channel(
            call=call_identity(binding, position, self._deps.address_of, version_of=self._deps.version_of),
            generation=0 if position is None else position.generation,
            stored_seq=0 if position is None else position.stored_seq,
            claimed=binding.claimed_at is not None,
        )
