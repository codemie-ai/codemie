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

"""CodeMinions continuity snapshots and the host hooks (spec "Hooks", "Snapshots", failure table; C122).

Every snapshot follows one path. A guarded update starts it (``begin_snapshot``: ``taking`` row, marker ``host``) and
writes, in the same transaction, the snapshot's own outbox row (``session.checkpoint``); the caller then asks the host
channel to deliver, best effort (a failed delivery leaves the row ``pending``, never undoes the update).
``setup_done``'s update also writes the binding's one ``session.agent`` row, which has no snapshot and waits for the
phase-switch marker to clear. The host's reply (``checkpoint_done`` or ``session_stopped``) is accepted by a guarded
update that moves the marker to ``backend``; only then does the backend step run: durable suspend -> tag -> by reason
(``phase_switch``: resume; ``suspend``: stay suspended). ``end_snapshot`` then records
the row and clears the marker, and only after that clearing update is ``hello`` requested. Older-row deletes and the
re-read of ``pending`` rows run after the clearing update, outside the backend step.

A stop from ``work`` has two steps, two rows, the session ``stopping`` throughout. The pre-stop snapshot (reason
``stop``) is answered by ``checkpoint_done``; its backend step suspends, tags and resumes, then one guarded write
(``begin_stop_step``) ends it and begins the ``session.stop`` step (no marker, no row; its own control message),
setting ``hello_due`` so ``session.stop`` waits for the post-resume ``hello``. ``session_stopped`` answers that step by
its message id and records its position on the ``stop`` row; the stop step's backend step skips suspend and tag and
deletes.
A ``stop`` or ``suspend`` checkpoint the host refuses ``busy`` and that is not retried (a pause is never retried; a
stop is retried, each retry after its own ``session.interrupt``, until less than the host's quiesce wait is left
before the pre-stop deadline) is forced (``force_snapshot``, 4g D3): one guarded write on state, marker, phase
``host`` and the refused attempt id moves it to ``backend`` and the same backend step runs, with no position. A
forced snapshot is crash-consistent; on a provider with memory suspend it keeps the process memory, a hung agent
included, and restoring it never gives a fresh host. A late ``checkpoint.done`` for the forced attempt finds no
``host`` step and is refused.
A stop never ends ``failed`` with the sandbox kept: a failed pre-stop snapshot (checkpoint deadline, suspend or tag)
still goes on to the ``session.stop`` step and ends ``stopped`` without ``continue_until``; a refused resume, a lost
actor or an expired ``session.stop`` step (e.g. a failed post-resume ``hello``) deletes and ends ``stopped``, with
``continue_until`` when the stop row holds a tag.

A hook takes the session from the channel binding (by actor name), never from the message, and returns once its step
is recorded (spec "Hooks": a hook is never awaited on the lease-renew path). Everything after that, the backend step
of an accepted reply and then the settling of an expired step of the session (``settle.Settler``, which reuses
``finish_snapshot`` and ``fail_snapshot`` from here; a live marker makes it a no-op), runs in a background task the
engine tracks (``drain`` awaits them). Every port call runs after the guarded update that records its step. A reply
outside step ``host``, or outside its state (``session_stopped`` outside ``stopping`` or for the pre-stop snapshot,
``checkpoint_done`` for the ``session.stop`` step, ``setup_done`` outside ``starting``), is logged and makes no port
call. A lost race (``setup_done`` against a stop during setup) is logged and refused, never retried.

An actor that reads ``NotFound`` or crashed at any of these steps, or that a resume finds gone, goes to ``actor_lost``
(spec "Restore at detection", ``lost.ActorLoss``): replace from the newest ready row, ``failed`` without one; a suspend
ends ``suspended``, a stop ``stopped``.

Known gaps, recorded for later slices:

- ``hello`` after the clearing update is requested through the host channel; a failed request is only logged.
- Until 2b's reconciliation loop exists, only an admin action or a later hook (through ``settle``) settles a marker
  stuck in ``backend`` by a cancelled run.
- A background step lost with its process (a restart) leaves the marker in ``backend``; the step deadline settles it.

Tag names are minted with the slice-1 ``new_name()`` (``cm-<uuid4>``) and recorded on the ``taking`` row before the
tag call (C108). Logs carry ids, states and error types only.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import UUID

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import FILES_RELEASED, RowEnd, SnapshotStart
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    SnapshotStep,
    utcnow,
)
from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON, FailureReason
from codemie.service.codeminions.sessions.wake_policy import allow_wake_or_replace, is_cleanup_only
from codemie.service.codeminions.channel.outbox import (
    AGENT_KIND,
    CHECKPOINT_KIND,
    STOP_KIND,
    ControlMessage,
    is_checkpoint_step_message,
)
from codemie.service.codeminions.sessions.lost import BUSY_RETRY_REASONS, FORCE_REASONS, ActorLoss
from codemie.service.codeminions.sessions.replace import Replacer, ReplaceOutcome, ReplaceRequest
from codemie.service.codeminions.sessions.setup_result import bounded_setup_result
from codemie.service.codeminions.sessions.settle import (
    ActorUnsettled,
    LostContext,
    ResumeOutcome,
    Settler,
    log_actor_left,
    settle_transition_and_end,
)
from codemie.service.codeminions.sessions.states import STEP_TRAITS
from codemie.service.codeminions.sandbox.errors import InvalidState, NotFound, OutcomeUnknown, SandboxError
from codemie.service.codeminions.sandbox.naming import new_name
from codemie.service.codeminions.sandbox.values import Readiness, SandboxState

if TYPE_CHECKING:
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.service.codeminions.runtime import CodeMinionsRuntime
    from codemie.service.codeminions.sessions.host_channel import HostChannel
    from codemie.service.codeminions.sandbox.port import SandboxPort

KIND_CHECKPOINT = CHECKPOINT_KIND
KIND_STOP = STOP_KIND
KIND_AGENT = AGENT_KIND

# The host waits up to this long for its agent to quiesce before it answers a checkpoint (the runtime's
# QUIESCE_TIMEOUT, 60 s). No busy retry is written with less than this left before the pre-stop deadline (AR3-5);
# such a refusal is forced instead (``force_snapshot``).
HOST_QUIESCE_WAIT_S = 60
# How long a files-first session's first task waits for the chat to put the files in the sandbox.
FILES_FIRST_WAIT_S = 45.0
_FILES_POLL_S = 0.25

# A stop's actor delete whose outcome is unknown (or that the provider refuses in a transitional state, e.g. while an
# unknown resume is still landing) is retried after a re-read: ``NotFound`` on the re-read counts as deleted. The
# attempts are bounded here; past the stop deadline (``CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S`` from entering
# ``stopping``) an unconfirmed delete ends the session ``stopped`` anyway, the binding left open naming the live actor
# for the reconciler's stopped step (stand fix 1).
STOP_DELETE_ATTEMPTS = 3
STOP_DELETE_BACKOFF_S = 2.0

# A resume whose outcome is unknown (a provider restore past its call deadline, e.g. under load) is re-read and
# retried, up to this many resumes with a growing backoff (stand fix 5). Still unknown, a phase switch is left to the
# step deadline (settle) and only fails past it; a stop goes on to the delete.
RESUME_ATTEMPTS = 3
RESUME_BACKOFF_S = 2.0

# Strong references to running hook steps, so a step outlives the engine (and request) that started it.
_BACKGROUND: set[asyncio.Task[Any]] = set()

# Runs a session's recorded stop intent once no step is live (``CodeMinionsSessionService.honour_stop_intent``).
HonourStop = Callable[[str], Awaitable[None]]


class _AwaitedReply(NamedTuple):
    """The host reply a hook accepts: the hook name (for logs), the session states it may arrive in, the kind of the
    step it answers and, for a step that owns a snapshot, the snapshot reasons of its row."""

    hook: str
    states: tuple[SessionState, ...]
    kind: str
    reasons: tuple[SnapshotReason, ...] = ()


@dataclass(frozen=True)
class Step:
    """The session's live lifecycle step: its kind, its control message id, its phase and its snapshot row (None for a
    step that has no marker). Built from the session by ``SnapshotEngine.step_of``; the end paths dispatch on
    ``kind`` before they read the row's reason."""

    kind: str
    message_id: str
    phase: SnapshotStep
    row: CodeMinionsSessionSnapshot | None


def _snapshot_past_deadline(step: Step | None) -> bool:
    """True when ``step``'s snapshot began longer than the step deadline ago (no row: True)."""
    if step is None or step.row is None or step.row.taken_at is None:
        return True
    cutoff = utcnow() - timedelta(seconds=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S)
    return _naive_utc(step.row.taken_at) < cutoff


def _naive_utc(stamp: datetime) -> datetime:
    """The tables store naive UTC (``utcnow``); an aware time is converted to that form before comparing."""
    return stamp if stamp.tzinfo is None else stamp.astimezone(UTC).replace(tzinfo=None)


_READINESS_ROW_STATE = {
    Readiness.READY: SnapshotRowState.READY,
    Readiness.FAILED: SnapshotRowState.FAILED,
}


async def reread_pending(
    repository: CodeMinionsSessionRepository,
    port: SandboxPort,
    session_id: str,
    exclude_id: str | None = None,
) -> None:
    """Re-read every ``pending`` row's tag (except ``exclude_id``) and record its state by readiness.

    READY -> ``ready``, FAILED or ``NotFound`` -> ``failed``; PENDING or a read error leaves the row unchanged.
    """
    for row in await asyncio.to_thread(repository.pending_rows, session_id):
        if row.id == exclude_id:
            continue
        try:
            snapshot = await port.get_snapshot(row.tag_name)
        except NotFound:
            await asyncio.to_thread(repository.set_row_state, row.id, SnapshotRowState.FAILED)
            continue
        except SandboxError as exc:
            logger.warning(f"CodeMinions session {session_id} re-read of {row.tag_name} failed: {type(exc).__name__}")
            continue
        row_state = _READINESS_ROW_STATE.get(snapshot.readiness)
        if row_state is not None:
            await asyncio.to_thread(repository.set_row_state, row.id, row_state, uid=snapshot.uid)


async def reread_uncertain(repository: CodeMinionsSessionRepository, port: SandboxPort, session_id: str) -> None:
    """Re-read every ``uncertain`` row's tag and record its state by readiness: READY -> ``ready``, PENDING ->
    ``pending``, FAILED or ``NotFound`` -> ``failed``; a read error leaves the row ``uncertain``."""
    rows = await asyncio.to_thread(repository.list_snapshots, session_id, SnapshotRowState.UNCERTAIN)
    for row in rows:
        try:
            snapshot = await port.get_snapshot(row.tag_name)
        except NotFound:
            await asyncio.to_thread(repository.set_row_state, row.id, SnapshotRowState.FAILED)
            continue
        except SandboxError as exc:
            logger.warning(f"CodeMinions session {session_id} re-read of {row.tag_name} failed: {type(exc).__name__}")
            continue
        row_state = _READINESS_ROW_STATE.get(snapshot.readiness, SnapshotRowState.PENDING)
        await asyncio.to_thread(repository.set_row_state, row.id, row_state, uid=snapshot.uid)


async def deliver_best_effort(host: HostChannel, session_id: str) -> None:
    """Ask the host channel to deliver the session's outbox after a guarded write committed a row. A failure is logged
    (type name only) and leaves the row ``pending`` for a later delivery; the committed state stands."""
    try:
        await host.deliver(UUID(session_id))
    except Exception as exc:
        logger.warning(f"CodeMinions session {session_id} outbox delivery failed: {type(exc).__name__}")


class SnapshotEngine:
    """Snapshot hooks and the backend step, over the guarded repository, the gated port and the host channel."""

    def __init__(
        self,
        repository: CodeMinionsSessionRepository,
        runtime: CodeMinionsRuntime,
        host: HostChannel,
        approvals: CodeMinionsApprovalRepository | None = None,
        events: CodeMinionsEventRepository | None = None,
    ) -> None:
        self._repo = repository
        self._runtime = runtime
        self._host = host
        # None means the application engine (``CodeMinionsApprovalRepository`` default); tests pass their own.
        self._approvals = approvals or CodeMinionsApprovalRepository()
        # The stored events the busy redrive reads live in the sessions' database.
        self._events = events or CodeMinionsEventRepository(engine=repository.engine)
        self._settler = Settler(repository, runtime, self)
        self._replacer = Replacer(repository, runtime, self)
        self._loss = ActorLoss(repository, self)
        self._tasks: set[asyncio.Task[Any]] = set()
        self._honour_stop: HonourStop | None = None

    def honour_stops_with(self, honour: HonourStop) -> None:
        """Set what runs a session's recorded stop intent (EPMCDME-17754 F3) after each settle. The session service
        sets it (the stop dispatch lives there); without it settle honours no intent."""
        self._honour_stop = honour

    async def settle(self, session_id: str) -> bool:
        """Settle the session's expired step, if any (``settle.Settler``), then honour its stop intent: a session with
        a recorded ``stop_requested_reason`` and no live step is stopped with that reason (``honour_stops_with``).
        Every touch runs it (admission, the hook background step, the reconcile pass), so the intent does not depend
        on which step ended. True only for the taking-over caller."""
        settled = await self._settler.settle(session_id)
        if self._honour_stop is not None:
            await self._honour_stop(session_id)
        return settled

    async def replace(self, session_id: str, request: ReplaceRequest) -> ReplaceOutcome:
        """Replace a ``resuming`` session's actor from ``request.source`` (``replace.Replacer``)."""
        return await self._replacer.replace(session_id, request)

    async def finish_in_flight(self, session: CodeMinionsSession, binding: CodeMinionsBinding) -> ReplaceOutcome:
        """Finish a replace interrupted after create.

        ``binding`` is its open binding with no uid (``replace.Replacer``).
        """
        return await self._replacer.finish_in_flight(session, binding)

    async def reread(self, session_id: str, exclude_id: str | None = None) -> None:
        """Re-read the session's ``pending`` rows (``reread_pending``) through this engine's port."""
        await reread_pending(self._repo, self._port, session_id, exclude_id=exclude_id)

    async def drain(self, wait_s: float | None = None) -> int:
        """Wait for the background steps this engine started and return how many are still pending.

        ``None`` waits for all of them. A ``wait_s`` is one overall bound: when it passes, nothing is cancelled
        and the still-pending count is returned (``cancel_pending`` ends those). Steps spawned while draining
        are waited for too, within the same bound."""
        loop = asyncio.get_running_loop()
        deadline = None if wait_s is None else loop.time() + wait_s
        while self._tasks:
            remaining = None if deadline is None else max(0.0, deadline - loop.time())
            await asyncio.wait(list(self._tasks), timeout=remaining)
            if deadline is not None and loop.time() >= deadline:
                break
        return len(self._tasks)

    async def cancel_pending(self) -> None:
        """Cancel the background steps still running and await them. A cancelled step writes nothing: its snapshot
        row and session marker stay as they were, and the step deadline hands them to the reconciler."""
        while self._tasks:
            tasks = list(self._tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @property
    def _port(self) -> SandboxPort:
        return self._runtime.port

    # --- hooks ------------------------------------------------------------------------------------------------------

    async def setup_done(self, actor_name: str, ok: bool = True, result: str | None = None) -> None:
        """``starting(setup)`` -> ``work(work)`` with a ``phase_switch`` snapshot begun in the same guarded update.

        A setup that is not ``ok`` (4h AC11) logs ``result`` (userinfo removed, cut to 200 characters), deletes the
        sandbox and ends the session ``failed`` and its binding, as the start deadline does; a failed delete leaves it
        ``starting`` for that deadline. It never begins a phase switch."""

        async def body(session: CodeMinionsSession) -> None:
            if ok:
                await self._setup_done(session)
            else:
                await self._setup_failed(session, result)

        await self._hook(actor_name, "setup_done", body)

    async def checkpoint_done(self, actor_name: str, position: tuple[int, int] | None = None) -> None:
        """The host's reply to ``session.checkpoint``: accept it (``host`` -> ``backend``), recording the reply's
        (generation, seq) ``position`` on the row when given; the step runs after."""

        async def reply(session: CodeMinionsSession) -> Step | None:
            return await asyncio.to_thread(
                self._on_reply,
                session,
                _AwaitedReply(
                    "checkpoint_done",
                    states=(SessionState.WORK, SessionState.SUSPENDING, SessionState.STOPPING),
                    kind=KIND_CHECKPOINT,
                    reasons=(
                        SnapshotReason.PHASE_SWITCH,
                        SnapshotReason.SUSPEND,
                        SnapshotReason.STOP,
                    ),
                ),
                position=position,
            )

        await self._hook(actor_name, "checkpoint_done", reply)

    async def session_stopped(self, actor_name: str, position: tuple[int, int] | None = None) -> None:
        """The host's reply to ``session.stop`` (the live ``session.stop`` step, by its message id): accept it
        (``host`` -> ``backend``), recording the reply's (generation, seq) ``position`` as the stop position of the
        newest ``stop`` row, the one holding the tag, when given; the step (the delete) runs after."""

        async def reply(session: CodeMinionsSession) -> Step | None:
            return await asyncio.to_thread(
                self._on_reply,
                session,
                _AwaitedReply("session_stopped", states=(SessionState.STOPPING,), kind=KIND_STOP),
                stop_position=position,
            )

        await self._hook(actor_name, "session_stopped", reply)

    async def checkpoint_busy(self, actor_name: str, message_id: str) -> None:
        """The host refused a ``session.checkpoint`` attempt with ``busy`` (the agent did not quiesce in time). Only a
        refusal of the live checkpoint step's message in phase ``host`` counts (``is_checkpoint_step_message``). A
        checkpoint whose reason is in ``BUSY_RETRY_REASONS`` (the pre-stop ``stop``) gets a retry with a new id while
        more than the host's quiesce wait is left before its deadline; otherwise, and at once for a ``suspend``
        checkpoint (``FORCE_REASONS``), the refused attempt is forced (``force_snapshot``): the snapshot is taken
        without the host's answer and with no position. Any other reason (the phase switch) is only logged (its step
        deadline settles it)."""

        async def body(session: CodeMinionsSession) -> None:
            await self._checkpoint_busy(session, message_id)

        await self._hook(actor_name, "checkpoint_busy", body)

    async def redrive_busy(self, session_id: str) -> None:
        """Retry or force a checkpoint whose live step message has a stored ``busy`` refusal but no retry (the refusal
        was routed, then the process restarted before the retry row or the forced move was written). Driven from
        stored state only: the session's step and the stored events. Run by the reconciliation pass."""
        session = await asyncio.to_thread(self._repo.get, session_id)
        if session is None or not is_checkpoint_step_message(session, session.step_message_id):
            return
        if not await asyncio.to_thread(self._events.busy_refusal_for, session_id, session.step_message_id):
            return
        await self._checkpoint_busy(session, session.step_message_id)

    async def _checkpoint_busy(self, session: CodeMinionsSession, message_id: str) -> None:
        if not is_checkpoint_step_message(session, message_id) or session.snapshot_in_progress is None:
            logger.info(f"CodeMinions session {session.id} ignored a busy refusal: not its checkpoint step's message")
            return
        step = await asyncio.to_thread(self.step_of, session)
        if step is None or step.row is None:
            logger.info(f"CodeMinions session {session.id} ignored a busy refusal: no snapshot row")
            return
        row = step.row
        if row.reason == SnapshotReason.SUSPEND and session.state == SessionState.SUSPENDING:
            await self._abort_busy_suspend(session.id, step)
            return
        if row.reason not in FORCE_REASONS or session.state not in (SessionState.STOPPING, SessionState.SUSPENDING):
            # The phase switch is neither retried nor forced, so its step deadline settles it.
            logger.info(f"CodeMinions session {session.id} {row.reason} snapshot {row.id} refused busy; left as is")
            return
        await self._handle_busy_forceable(session, step, message_id)

    async def _handle_busy_forceable(self, session: CodeMinionsSession, step: Step, message_id: str) -> None:
        if session.revoked:
            if session.state == SessionState.STOPPING:
                await self.finish_stop_row(session.id, step, SnapshotRowState.FAILED, None)
            else:
                to_state = SessionState.SUSPENDED if session.state == SessionState.SUSPENDING else session.state
                await asyncio.to_thread(self.end_step, session.id, step, SnapshotRowState.FAILED, None, to_state)
            return
        row = step.row
        since = None
        limit_stop = row.reason == SnapshotReason.STOP and session.stop_reason == LIMIT_REASON
        # A limit stop begun inside the grace has no interrupt row: it retries without one, and is never forced.
        interrupt = await asyncio.to_thread(self._repo.has_interrupt, session.id, message_id) if limit_stop else True
        if row.reason in BUSY_RETRY_REASONS:
            since = utcnow() - timedelta(seconds=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S - HOST_QUIESCE_WAIT_S)
            retry_id = await asyncio.to_thread(
                self._repo.retry_checkpoint,
                session.id,
                row.id,
                message_id,
                since,
                interrupt=interrupt,
                stop_background=row.reason == SnapshotReason.STOP,
            )
            if retry_id is not None:
                logger.info(f"CodeMinions session {session.id} stop snapshot {row.id} refused busy; retried")
                await self.deliver(session.id)
                return
        if limit_stop and not interrupt:
            await self._abort_busy_limit_stop(session.id, step)  # begun inside the grace: never forced
            return
        # No retry (a pause, or no retry fits before the pre-stop deadline): take the snapshot anyway.
        await self.force_snapshot(session.id, step, message_id, since)

    async def _abort_busy_suspend(self, session_id: str, step: Step) -> None:
        """A sleep the host refused ``busy`` (a turn is live or an input is queued) is given up: the sandbox was never
        paused, so the guarded write ends the step ``suspending -> work`` with the row failed and no ``hello``. The
        idle step tries again once the session is quiet again."""
        if await asyncio.to_thread(self.end_step, session_id, step, SnapshotRowState.FAILED, None, SessionState.WORK):
            logger.info(f"CodeMinions session {session_id} suspend refused busy; back to work")
            await self.after_clear(session_id, step.row, SnapshotRowState.FAILED, resumed=True)

    async def _abort_busy_limit_stop(self, session_id: str, step: Step) -> None:
        """A ``limit`` stop whose checkpoint the host refused ``busy`` (the agent has a turn live) is given up: the
        sandbox was never paused, so the guarded write ends the step ``stopping -> work`` with the row failed (and
        ``stop_reason`` cleared), and the limit intent is recorded again. The stop starts anew once the session is
        quiet; a stop begun inside the grace is never forced."""
        before = await asyncio.to_thread(self._repo.get, session_id)
        requested_at = before.stop_requested_at if before is not None else None
        limit_scope = before.limit_scope if before is not None else None
        if await asyncio.to_thread(self.end_step, session_id, step, SnapshotRowState.FAILED, None, SessionState.WORK):
            await asyncio.to_thread(
                self._repo.request_stop, session_id, LIMIT_REASON, requested_at, limit_scope=limit_scope
            )
            logger.info(f"CodeMinions session {session_id} limit stop refused busy; back to work, intent kept")
            await self.after_clear(session_id, step.row, SnapshotRowState.FAILED, resumed=True)

    async def force_snapshot(
        self,
        session_id: str,
        step: Step,
        attempt_id: str,
        since: datetime | None,
    ) -> bool:
        """The forced move (4g D3): take the snapshot of ``step`` (a ``stop`` or ``suspend`` checkpoint, reason in
        ``FORCE_REASONS``) without the host's answer to ``attempt_id``. One guarded write (``force_backend``: state,
        marker, phase ``host``, ``step_message_id == attempt_id`` and, with ``since``, ``step_since < since``) moves
        the step to ``backend``; only its winner spawns ``run_backend_step``, with no position: durable suspend ->
        tag -> the reason's continuation (``_finish_pre_stop`` / ``_finish_suspend``). True for the winner.

        Callers: the busy hook and the redrive (through ``_checkpoint_busy``) pass the refused attempt, with the retry
        guard's ``since`` for a stop (a stale or retried refusal loses) and None for a pause. Settle passes the expired
        attempt with the step deadline's cutoff as ``since`` (the step must still be expired) and calls this instead of
        ``take_over``, which would leave phase ``host`` first. A forced snapshot is crash-consistent; on a provider
        that keeps process memory, restoring it restores that memory (a hung agent included), never a fresh host."""
        row = step.row
        if row is None or row.reason not in FORCE_REASONS:
            logger.info(f"CodeMinions session {session_id} {step.kind} step is not forceable; nothing forced")
            return False
        session = await asyncio.to_thread(self._repo.get, session_id)
        if session is not None and session.revoked:
            logger.info(f"CodeMinions session {session_id} is revoked; skipping forced snapshot {row.id}")
            return False
        if (
            row.reason == SnapshotReason.STOP
            and session is not None
            and session.stop_reason == LIMIT_REASON
            and not await asyncio.to_thread(self._repo.has_interrupt, session_id, attempt_id)
        ):
            await self._abort_busy_limit_stop(session_id, step)  # never interrupted (inside the grace): not forced
            return False
        won = await asyncio.to_thread(self._repo.force_backend, session_id, row.id, attempt_id, since)
        if not won:
            logger.info(f"CodeMinions session {session_id} {row.reason} snapshot {row.id} not forced: step moved on")
            return False
        logger.info(f"CodeMinions session {session_id} {row.reason} snapshot {row.id} forced without a host answer")
        forced = Step(step.kind, step.message_id, SnapshotStep.BACKEND, row)
        self._spawn(self._run_forced(session_id, forced))
        return True

    async def _run_forced(self, session_id: str, step: Step) -> None:
        try:
            await self.run_backend_step(session_id, step)
        except Exception as exc:
            # A background step has no caller to raise to; the step deadline settles what it left.
            logger.error(f"CodeMinions session {session_id} forced backend step failed: {type(exc).__name__}")

    async def _hook(
        self,
        actor_name: str,
        hook: str,
        body: Callable[[CodeMinionsSession], Awaitable[Step | None]],
    ) -> None:
        """Record the hook's own step and return. An accepted reply's backend step, then the settling of the
        session's expired step (a no-op while it is live), run in a tracked background task."""
        session = await asyncio.to_thread(self._session_for, actor_name, hook)
        if session is None:
            return
        accepted = await body(session)
        self._spawn(self._after_hook(session.id, hook, accepted))

    async def _after_hook(self, session_id: str, hook: str, accepted: Step | None) -> None:
        from codemie.service.codeminions import feature

        await feature.codeminions_enabled_fresh_async()
        try:
            if accepted is not None:
                await self.run_backend_step(session_id, accepted)
            await self.settle(session_id)
        except Exception as exc:
            # A background step has no caller to raise to; the step deadline settles what it left.
            logger.error(f"CodeMinions session {session_id} {hook} background step failed: {type(exc).__name__}")

    def track(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Run ``coro`` as a background step this engine tracks (``drain``, ``cancel_pending``) and return its task:
        the chat Stop past its deadline finishes here, outside the request. The caller reads the task's outcome."""
        return self._spawn(coro)

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        for tracked in (self._tasks, _BACKGROUND):
            tracked.add(task)
            task.add_done_callback(tracked.discard)
        return task

    async def _setup_done(self, session: CodeMinionsSession) -> None:
        if session.state != SessionState.STARTING or session.snapshot_in_progress is not None:
            logger.info(f"CodeMinions session {session.id} ignored setup_done in {session.state}")
            return
        if await asyncio.to_thread(self._files_refused, session):
            await self._end_failed(session, FailureReason.FILES_UNSUPPORTED)
            return
        session = await self._after_files(session)
        snapshot_id = await asyncio.to_thread(self._begin_phase_switch, session)
        if snapshot_id is None:
            logger.info(f"CodeMinions session {session.id} lost the race to record setup_done")
            return
        await self.deliver(session.id)

    async def _after_files(self, session: CodeMinionsSession) -> CodeMinionsSession:
        """A files-first session (``files_first``) holds its first task until the chat has put the files in the sandbox
        (``release_first_task``), at most ``FILES_FIRST_WAIT_S``; the session is read again, as the release may have
        changed its task. Any other session goes on at once."""
        if (session.configuration or {}).get("files_first") is not True:
            return session
        deadline = time.monotonic() + FILES_FIRST_WAIT_S
        current = session
        while not (current.configuration or {}).get(FILES_RELEASED) and time.monotonic() < deadline:
            await asyncio.sleep(_FILES_POLL_S)
            read = await asyncio.to_thread(self._repo.get, session.id)
            if read is None or read.state != SessionState.STARTING:
                return current
            current = read
        if not (current.configuration or {}).get(FILES_RELEASED):
            logger.warning(f"CodeMinions session {session.id} sent its first task without waiting longer for files")
        return current

    def _files_refused(self, session: CodeMinionsSession) -> bool:
        """A session started to take files first (``files_first``, sent as ``hold``) whose host said hello without the
        ``file`` part is failed before its first task is sent (EPMCDME-18557, AC18). A host that has not said hello yet
        is unknown, not refused: the task goes as it did before (the files then stay pending and are noted)."""
        if (session.configuration or {}).get("files_first") is not True:
            return False
        binding = self._repo.open_binding(session.id)
        return binding is not None and binding.contract_version is not None and not binding.supports_files

    async def _setup_failed(self, session: CodeMinionsSession, result: str | None) -> None:
        # Outside ``starting`` or with a snapshot in progress a failed setup is ignored, as an ok one is there.
        if session.state != SessionState.STARTING or session.snapshot_in_progress is not None:
            logger.info(f"CodeMinions session {session.id} ignored failed setup_done in {session.state}")
            return
        logger.warning(f"CodeMinions session {session.id} setup failed: {bounded_setup_result(result)}")
        await self._end_failed(session, FailureReason.SETUP_FAILED)

    async def _end_failed(self, session: CodeMinionsSession, reason: FailureReason) -> None:
        """Delete the starting session's actor and settle it ``failed`` with ``reason``."""
        binding = await asyncio.to_thread(self._repo.open_binding, session.id)
        if binding is not None and not await self.delete_actor(session.id, binding.actor_name):
            return  # the start deadline settles it
        await asyncio.to_thread(
            settle_transition_and_end,
            self._repo,
            session.id,
            SessionState.STARTING,
            SessionState.FAILED,
            binding,
            reason,
        )

    def _begin_phase_switch(self, session: CodeMinionsSession) -> str | None:
        """The ``setup_done`` guarded update (blocking: runs off the loop); None when the session left ``starting``."""
        binding = self._repo.open_binding(session.id)
        try:
            return self._repo.begin_snapshot(
                session.id,
                session.version,
                SnapshotReason.PHASE_SWITCH,
                new_name(),
                SnapshotStart(to_state=SessionState.WORK, phase=SessionPhase.WORK, template_name=session.template),
                message=ControlMessage(KIND_CHECKPOINT, {"reason": SnapshotReason.PHASE_SWITCH.value}),
                agent_binding_id=binding.id if binding is not None else None,
                agent_task=session.task,
            )
        except ValueError:
            # The session left ``starting`` (e.g. a stop during setup) between the read and the update.
            return None

    # --- backend step (also used by Task 7 admin actions and Task 8 settle) -----------------------------------------

    def _snapshot_preempted(self, session_id: str, row_id: str) -> bool:
        """True when revocation or another caller preempted ``row_id`` before/during snapshot creation."""
        current = self._repo.get(session_id)
        if current is None:
            return True
        return current.revoked or current.revoked_at is not None or current.snapshot_in_progress != row_id

    async def _cleanup_preempted_snapshot(
        self, session_id: str, row: CodeMinionsSessionSnapshot, uid: str | None
    ) -> None:
        """Delete a provider snapshot tag created while revocation preempted the checkpoint."""
        try:
            await self._port.delete_snapshot(row.tag_name, uid=uid)
        except NotFound:
            pass
        except SandboxError as exc:
            logger.warning(
                f"CodeMinions session {session_id} preempted snapshot tag {row.tag_name} delete failed: "
                f"{type(exc).__name__}"
            )
            return
        await asyncio.to_thread(self._repo.set_row_state, row.id, SnapshotRowState.DELETED)

    async def run_backend_step(self, session_id: str, step: Step) -> None:
        """Durable suspend -> tag -> continuation by reason. Call only once the step is in phase ``backend``.

        First the row records its binding's contract version: ``setup_done`` can begin a snapshot before the first
        ``hello`` stored it, and by this step the host has answered. The ``session.stop`` step takes no suspend and no
        tag: it goes straight to the delete (``finish_stop``), dispatched on its kind before any row is read."""
        if step.kind == KIND_STOP:
            await self.finish_stop(session_id, step)
            return
        row = step.row
        if row is None:
            logger.info(f"CodeMinions session {session_id} {step.kind} step has no snapshot row; no backend step")
            return
        if await asyncio.to_thread(self._snapshot_preempted, session_id, row.id):
            logger.info(f"CodeMinions session {session_id} snapshot {row.id} preempted before suspend; aborting")
            return
        actor_name = await asyncio.to_thread(self._backend_step_start, session_id, row)
        try:
            actor = await self._port.suspend(actor_name, durable=True)
        except SandboxError as exc:
            logger.warning(f"CodeMinions session {session_id} durable suspend failed: {type(exc).__name__}")
            await self._after_failed_suspend(session_id, step, actor_name)
            return

        if await asyncio.to_thread(self._snapshot_preempted, session_id, row.id):
            logger.info(f"CodeMinions session {session_id} snapshot {row.id} preempted before tag; aborting")
            return

        try:
            snapshot = await self._port.snapshot(row.tag_name, actor)
        except OutcomeUnknown:
            logger.warning(f"CodeMinions session {session_id} tag {row.tag_name} outcome unknown")
            await self.fail_snapshot(session_id, step, SnapshotRowState.UNCERTAIN, suspended=True)
            return
        except SandboxError as exc:
            logger.warning(f"CodeMinions session {session_id} tag {row.tag_name} failed: {type(exc).__name__}")
            await self.fail_snapshot(session_id, step, SnapshotRowState.FAILED, suspended=True)
            return

        if await asyncio.to_thread(self._snapshot_preempted, session_id, row.id):
            logger.info(f"CodeMinions session {session_id} snapshot {row.id} preempted in flight; deleting tag")
            await self._cleanup_preempted_snapshot(session_id, row, snapshot.uid)
            return

        if snapshot.readiness == Readiness.FAILED:
            logger.warning(f"CodeMinions session {session_id} tag {row.tag_name} reads FAILED")
            await self.fail_snapshot(session_id, step, SnapshotRowState.FAILED, uid=snapshot.uid, suspended=True)
            return
        row_state = SnapshotRowState.READY if snapshot.readiness == Readiness.READY else SnapshotRowState.PENDING
        await self.finish_snapshot(session_id, step, row_state, snapshot.uid, suspended=True)

    async def _after_failed_suspend(self, session_id: str, step: Step, actor_name: str) -> None:
        """The durable suspend failed: a lost actor goes to ``actor_lost``; otherwise the failure table."""
        suspended = await self.reads_suspended(session_id, actor_name)
        if suspended is None:
            if not allow_wake_or_replace():
                if step.row is not None and step.row.reason == SnapshotReason.STOP:
                    await self.finish_stop_row(session_id, step, SnapshotRowState.FAILED, None)
                else:
                    await asyncio.to_thread(
                        self.end_step,
                        session_id,
                        step,
                        SnapshotRowState.FAILED,
                        None,
                        SessionState.FAILED,
                        FailureReason.SANDBOX_FAILED,
                    )
                return
            await self.actor_lost(session_id, LostContext(step))
            return
        await self.fail_snapshot(session_id, step, SnapshotRowState.FAILED, suspended=suspended)

    async def finish_snapshot(
        self,
        session_id: str,
        step: Step,
        row_state: str,
        uid: str | None,
        suspended: bool,
    ) -> None:
        """End the taken snapshot of ``step`` (a step with a row) by the row's reason. ``suspended`` says whether the
        actor reads suspended now. A completed suspend writes ``row_state`` ready or pending."""
        reason = step.row.reason
        if reason == SnapshotReason.STOP:
            await self._finish_pre_stop(session_id, step, row_state, uid, suspended)
        elif reason == SnapshotReason.SUSPEND:
            await self._finish_suspend(session_id, step, row_state, uid, suspended)
        else:
            if reason != SnapshotReason.PHASE_SWITCH:
                logger.info(f"CodeMinions session {session_id} snapshot reason {reason} is not phase_switch; resumed")
            await self._finish_resuming(session_id, step, row_state, uid, suspended)

    @staticmethod
    def _has_pending_stop_or_revoke(session: CodeMinionsSession) -> bool:
        """True when the session is stopping, revoked, or has an explicit non-quota stop intent."""
        if session.state == SessionState.STOPPING.value or session.revoked or session.revoked_at is not None:
            return True
        if session.stop_requested_reason == LIMIT_REASON:
            return False
        return session.stop_requested_reason is not None or session.stop_requested_at is not None

    def _checkpoint_resume_action(self, session_id: str, step: Step) -> tuple[bool, bool]:
        """Return ``(route_to_pre_stop, allow_in_flight_checkpoint)`` for ``_finish_resuming``.

        When a ``phase_switch`` checkpoint finishes while CodeMinions is disabled and a Stop or revocation is already
        pending, route through ``_finish_pre_stop`` so the completed checkpoint is preserved and shutdown finishes
        without waking the actor or writing ``FAILED / SANDBOX_FAILED``.
        """
        current = self._repo.get(session_id)
        if current is None or step.row is None or step.row.reason != SnapshotReason.PHASE_SWITCH:
            return False, False
        pending_stop = self._has_pending_stop_or_revoke(current)
        if pending_stop and not allow_wake_or_replace():
            return True, False
        return False, not pending_stop

    async def _finish_resuming(
        self,
        session_id: str,
        step: Step,
        row_state: str,
        uid: str | None,
        suspended: bool,
    ) -> None:
        """``phase_switch``: resume if suspended, back to ``work``, hello; or finish a queued Stop without wake."""
        route_to_pre_stop, allow_in_flight = await asyncio.to_thread(self._checkpoint_resume_action, session_id, step)
        if route_to_pre_stop:
            await self._finish_pre_stop(session_id, step, row_state, uid, suspended)
            return
        if suspended and not await self._resumed(
            session_id, LostContext(step, row_state, uid), allow_in_flight_checkpoint=allow_in_flight
        ):
            return
        if await asyncio.to_thread(self.end_step, session_id, step, row_state, uid, SessionState.WORK):
            await self.hello(session_id)
            await self.after_clear(session_id, step.row, row_state, resumed=True)

    async def _finish_suspend(
        self,
        session_id: str,
        step: Step,
        row_state: str,
        uid: str | None,
        suspended: bool,
    ) -> None:
        """``suspend``: durable suspend if still running, park when the provider has no memory suspend
        (``park_if_snapshotted``), then stay ``suspended``."""
        actor_name = await asyncio.to_thread(self._actor_name, session_id)
        if not suspended:
            try:
                await self._port.suspend(actor_name, durable=True)
            except SandboxError as exc:
                # The sandbox keeps running: the suspend failed (failure table), back to ``work`` with hello.
                logger.warning(f"CodeMinions session {session_id} suspend failed: {type(exc).__name__}")
                await self.fail_snapshot(session_id, step, row_state, uid, suspended=False)
                return
        parked = await self.park_if_snapshotted(session_id, actor_name, row_state)
        if await asyncio.to_thread(self.end_step, session_id, step, row_state, uid, SessionState.SUSPENDED):
            await self.after_clear(session_id, step.row, row_state, resumed=False)
        elif parked:
            # Another caller (settle, a stop, an admin action) ended the pause's step first. The ready suspend tag
            # stays, so the next step finds the actor gone and ``actor_lost`` restores from it.
            logger.warning(f"CodeMinions session {session_id} parked, but another caller ended the pause first")

    async def park_if_snapshotted(self, session_id: str, actor_name: str, row_state: str) -> bool:
        """Park a paused sandbox (AC11): only when the provider is known to lack memory suspend (``capabilities`` not
        None) and the suspend tag reads ``ready``, delete the actor by uid (``NotFound`` counts as deleted) and keep
        the binding; the next resume finds it gone and restores from the newest ready row. A failed delete keeps the
        sandbox. Runs only here, before the pause's step ends: a kept paused sandbox is never deleted later. True when
        the sandbox was deleted."""
        caps = self._runtime.capabilities
        if caps is None or caps.suspend_with_memory or row_state != SnapshotRowState.READY:
            return False
        if await self.delete_actor(session_id, actor_name):
            logger.info(f"CodeMinions session {session_id} parked: sandbox deleted after a ready suspend tag")
            return True
        logger.warning(f"CodeMinions session {session_id} park delete failed; the sandbox is kept")
        return False

    async def _finish_pre_stop(
        self,
        session_id: str,
        step: Step,
        row_state: str,
        uid: str | None,
        suspended: bool,
    ) -> None:
        """``stop`` (the pre-stop snapshot, taken or failed): resume if suspended, then end it and begin the
        ``session.stop`` step in one guarded write (``begin_stop_step``: no marker, its ``session.stop`` row,
        ``hello_due``). When wake/replace is disabled (disabled cleanup), skips ``resume_actor`` and
        ``session.stop`` and deletes directly via ``finish_stop_row``. The session stays ``stopping``; ``session.stop``
        is held until the post-resume ``hello`` lifts the checkpoint fence, then delivered. A refused resume sends no
        ``session.stop``: the stop row ends ``row_state`` with the delete (``finish_stop``); a resume that finds the
        actor gone goes to ``actor_lost``. Either way the session ends ``stopped``, never ``failed`` with the sandbox
        kept; ``continue_until`` comes from the continue source chosen at that write (``_stamp_stop``: the stop row
        when ``ready``/``pending``, else the newest ``ready``/``pending`` row), and there is none without such a row."""
        row = step.row
        if not allow_wake_or_replace():
            await self.finish_stop_row(session_id, step, row_state, uid)
            return
        if suspended:
            outcome = await self.resume_actor(session_id, await asyncio.to_thread(self._actor_name, session_id))
            if outcome == ResumeOutcome.GONE:
                await self.actor_lost(session_id, LostContext(step, row_state, uid))
                return
            if outcome in (ResumeOutcome.REFUSED, ResumeOutcome.UNKNOWN):
                await self.finish_stop_row(session_id, step, row_state, uid)
                return
        stop_message_id = await asyncio.to_thread(
            self._repo.begin_stop_step, session_id, row.id, row_state, uid, ControlMessage(KIND_STOP)
        )
        if stop_message_id is None:
            logger.info(f"CodeMinions session {session_id} stop snapshot {row.id} was ended by another caller")
            return
        logger.info(f"CodeMinions session {session_id} stop snapshot {row.id} {row_state}; stop step {stop_message_id}")
        await self.hello(session_id)
        await self.deliver(session_id)

    async def finish_stop(
        self,
        session_id: str,
        step: Step,
        row_state: str = SnapshotRowState.DELETED,
        uid: str | None = None,
    ) -> None:
        """End ``step`` with the stop: delete the sandbox; NotFound counts as deleted. Only the stopped binding is
        ended: the session reads ``stopped`` once the end (``end_step``) commits, so a continue may already have
        opened the next binding. The ``session.stop`` step holds no tag: a row it has ends ``deleted`` whatever state
        its caller read, and a step without a row ends on its message id alone. The ``uncertain`` and ``pending`` rows
        are re-read before the ``-> stopped`` write, which chooses the continue source (AC7).

        The delete is confirmed (``delete_for_stop``: an unknown outcome is re-read and retried). One still
        unconfirmed leaves ``stopping`` without a step within the stop deadline; past it the session ends ``stopped``
        all the same and the binding stays open, naming the live actor, for the reconciler's stopped step."""
        if step.kind == KIND_STOP:
            row_state, uid = SnapshotRowState.DELETED, None
        binding = await asyncio.to_thread(self._binding, session_id)
        deleted = await self.delete_for_stop(session_id, binding)
        if not deleted and not await asyncio.to_thread(self._past_stop_deadline, session_id):
            # Left in ``stopping`` without a step; settle deletes it past the deadline.
            if await asyncio.to_thread(self.end_step, session_id, step, row_state, uid, SessionState.STOPPING):
                await self.after_clear(session_id, step.row, row_state, resumed=False)
            return
        await self.reread_before_stopped(session_id)
        if await asyncio.to_thread(self._end_step_stopped, session_id, step, row_state, uid):
            if deleted:
                await asyncio.to_thread(self._repo.end_binding_by_id, binding.id)
            else:
                log_actor_left(session_id, binding)
            await self.after_clear(session_id, step.row, row_state, resumed=False)

    def _end_step_stopped(self, session_id: str, step: Step, row_state: str, uid: str | None) -> bool:
        """End ``step`` into ``stopped`` (blocking), stepping through ``stopping`` from ``starting``/``work``
        (e.g. a queued Stop finishing an in-flight ``phase_switch`` checkpoint without waking the actor)."""
        current = self._repo.get(session_id)
        if current is None:
            return False
        if current.state == SessionState.STOPPING:
            return self.end_step(session_id, step, row_state, uid, SessionState.STOPPED)
        stop_reason = self._pending_stop_reason(current)
        if not self.end_step(session_id, step, row_state, uid, SessionState.STOPPING):
            return False
        stopping = self._repo.get(session_id)
        if stopping is None:
            return False
        fields = {"stop_reason": stop_reason} if stop_reason is not None else {}
        return self._repo.transition(
            session_id, stopping.version, [SessionState.STOPPING], SessionState.STOPPED, **fields
        )

    @staticmethod
    def _pending_stop_reason(session: CodeMinionsSession) -> str | None:
        if session.stop_reason is not None:
            return session.stop_reason
        if session.revoked or session.revoked_at is not None:
            return "revoked"
        return session.stop_requested_reason

    async def reread_before_stopped(self, session_id: str) -> None:
        """Re-read the ``uncertain`` and ``pending`` rows, so the ``-> stopped`` write chooses the continue source
        (``_stamp_stop``) from fresh states. Every ``-> stopped`` write runs it first: ``finish_stop``, settle's
        ``Settler._settle_stopping`` and the service's ``_delete_and_stop``. A failed re-read is logged and leaves the
        rows as they are."""
        try:
            await reread_uncertain(self._repo, self._port, session_id)
            await reread_pending(self._repo, self._port, session_id)
        except Exception as exc:
            logger.warning(f"CodeMinions session {session_id} re-read before stopped failed: {type(exc).__name__}")

    async def finish_stop_row(self, session_id: str, step: Step, row_state: str, uid: str | None) -> None:
        """``finish_stop`` for ``step`` with its snapshot row (a pre-stop snapshot ending without the ``session.stop``
        step). Nothing is done when the session's step no longer holds that row: another caller ended it, and the
        sandbox is not deleted under it. A step without a row goes straight to ``finish_stop``."""
        if step.row is None:
            await self.finish_stop(session_id, step, row_state, uid)
            return
        current = await asyncio.to_thread(self._row_step, session_id, step.row)
        if current is None:
            logger.info(f"CodeMinions session {session_id} snapshot {step.row.id} was ended by another caller")
            return
        await self.finish_stop(session_id, current, row_state, uid)

    async def fail_snapshot(
        self,
        session_id: str,
        step: Step,
        row_state: str,
        uid: str | None = None,
        suspended: bool | None = None,
    ) -> None:
        """Failure table for ``step`` (a step with a row): the row is ``row_state`` (``failed``/``uncertain``) and the
        step ends.

        ``suspended`` is whether the actor reads suspended (None: read it now). A failed pre-stop snapshot (``stop``)
        goes on to the stop step (``_finish_pre_stop``): the stop row ends failed, so the session ends ``stopped`` with
        ``continue_until`` only from an older ``ready``/``pending`` row (AC7). The ``session.stop`` step never reaches
        here: its callers dispatch it on its kind to ``finish_stop`` first.
        """
        actor_name = await asyncio.to_thread(self._actor_name, session_id)
        if suspended is None:
            suspended = await self.reads_suspended(session_id, actor_name)
            if suspended is None:
                await self._fail_missing_actor(session_id, step, row_state, uid)
                return

        if step.row.reason == SnapshotReason.STOP:
            await self._finish_pre_stop(session_id, step, row_state, uid, suspended)
            return

        await self._fail_non_stop_snapshot(session_id, step, row_state, uid, suspended)

    async def _fail_missing_actor(
        self,
        session_id: str,
        step: Step,
        row_state: str,
        uid: str | None,
    ) -> None:
        if allow_wake_or_replace():
            await self.actor_lost(session_id, LostContext(step, row_state, uid))
            return
        if step.row is not None and step.row.reason == SnapshotReason.STOP:
            await self.finish_stop_row(session_id, step, row_state, uid)
            return
        await asyncio.to_thread(
            self.end_step,
            session_id,
            step,
            row_state,
            uid,
            SessionState.FAILED,
            FailureReason.SANDBOX_FAILED,
        )

    async def _fail_non_stop_snapshot(
        self,
        session_id: str,
        step: Step,
        row_state: str,
        uid: str | None,
        suspended: bool,
    ) -> None:
        # Any other reason ends as a phase switch: resume if suspended, hello, back to (or stay in) work.
        if step.row.reason != SnapshotReason.PHASE_SWITCH:
            logger.info(f"CodeMinions session {session_id} snapshot reason {step.row.reason} is not phase_switch")
        if suspended and not allow_wake_or_replace():
            await asyncio.to_thread(
                self.end_step, session_id, step, row_state, uid, SessionState.FAILED, FailureReason.SANDBOX_FAILED
            )
            return
        if suspended and not await self._resumed(session_id, LostContext(step, row_state, uid)):
            return
        if await asyncio.to_thread(self.end_step, session_id, step, row_state, uid, SessionState.WORK):
            await self.hello(session_id)
            await self.after_clear(session_id, step.row, row_state, resumed=True)

    async def _resumed(
        self, session_id: str, context: LostContext, *, allow_in_flight_checkpoint: bool = False
    ) -> bool:
        """Resume the actor before the context's step ends in ``work``. A refused resume ends the step with the session
        ``failed``; an actor the resume finds gone goes to ``actor_lost``. A resume still unknown after its retries
        leaves the step (phase ``backend``) for settle within the step deadline, counted from the snapshot's
        ``taken_at`` (settle's take-over re-stamps ``step_since``), and fails it past that. True only when it
        resumed."""
        outcome = await self.resume_actor(
            session_id,
            await asyncio.to_thread(self._actor_name, session_id),
            allow_in_flight_checkpoint=allow_in_flight_checkpoint,
        )
        if outcome == ResumeOutcome.UNKNOWN and not _snapshot_past_deadline(context.step):
            logger.warning(f"CodeMinions session {session_id} resume still unknown; left for settle at the deadline")
            return False
        if outcome == ResumeOutcome.GONE:
            await self.actor_lost(session_id, context)
        elif outcome in (ResumeOutcome.REFUSED, ResumeOutcome.UNKNOWN):
            await asyncio.to_thread(
                self.end_step,
                session_id,
                context.step,
                context.row_state,
                context.uid,
                SessionState.FAILED,
                FailureReason.SANDBOX_FAILED,
            )
        return outcome == ResumeOutcome.RESUMED

    # --- actor lost (lost.ActorLoss) ------------------------------------------------------------------------------

    async def actor_lost(self, session_id: str, context: LostContext) -> None:
        """The one lost-actor path (the bound actor reads ``NotFound`` or crashed): the step's kind, then its row's
        reason (``lost.ActorLoss``)."""
        await self._loss.actor_lost(session_id, context)

    # --- after the clearing update ----------------------------------------------------------------------------------

    async def after_clear(
        self, session_id: str, row: CodeMinionsSessionSnapshot | None, row_state: str, resumed: bool
    ) -> None:
        """Re-read older ``pending`` rows; once this row is ``ready`` and the sandbox resumed, delete older tags. A
        step without a row only re-reads."""
        await reread_pending(self._repo, self._port, session_id, exclude_id=row.id if row is not None else None)
        if row is not None and row_state == SnapshotRowState.READY and resumed:
            await self.delete_older(session_id, row)

    async def delete_older(self, session_id: str, row: CodeMinionsSessionSnapshot) -> None:
        """Delete the tags of rows older than ``row`` that may hold one; ``NotFound`` counts as deleted."""
        older = await asyncio.to_thread(
            self._repo.rows_holding_tag, session_id, older_than=row.taken_at, exclude_id=row.id
        )
        for old in older:
            await self.delete_tag(session_id, old)

    async def delete_tag(self, session_id: str, row: CodeMinionsSessionSnapshot) -> str:
        """Delete one row's tag (by uid, by name when it has none) and record the row state: ``deleted`` on success
        or ``NotFound``, ``delete_failed`` on any other error. Returns that state."""
        try:
            await self._port.delete_snapshot(row.tag_name, uid=row.uid)
        except NotFound:
            pass
        except SandboxError as exc:
            logger.warning(
                f"CodeMinions session {session_id} delete of tag {row.tag_name} failed: {type(exc).__name__}"
            )
            await asyncio.to_thread(self._repo.set_row_state, row.id, SnapshotRowState.DELETE_FAILED)
            return SnapshotRowState.DELETE_FAILED
        await asyncio.to_thread(self._repo.set_row_state, row.id, SnapshotRowState.DELETED)
        return SnapshotRowState.DELETED

    # --- helpers ----------------------------------------------------------------------------------------------------

    def _on_reply(
        self,
        session: CodeMinionsSession,
        awaited: _AwaitedReply,
        position: tuple[int, int] | None = None,
        stop_position: tuple[int, int] | None = None,
    ) -> Step | None:
        """Accept the reply to the live step of the awaited kind in phase ``host`` (``host`` -> ``backend``); the
        accepted step, or None when nothing awaits it. A step that owns a snapshot needs its row, of an awaited
        reason; a step without a row (the ``session.stop`` step) is accepted on its message id alone
        (``accept_stop_reply``), recording ``stop_position`` on the newest ``stop`` row."""
        hook, states, kind, reasons = awaited
        step = self.step_of(session)
        if step is None or step.kind != kind or step.phase != SnapshotStep.HOST or session.state not in states:
            logger.info(
                f"CodeMinions session {session.id} ignored {hook}: state {session.state}, "
                f"step {session.step_kind} {session.snapshot_step}"
            )
            return None
        row = step.row
        traits = STEP_TRAITS.get(kind)
        if traits is not None and traits.owns_snapshot and (row is None or row.reason not in reasons):
            logger.info(f"CodeMinions session {session.id} ignored {hook}: no awaiting snapshot of its kind")
            return None
        stop_row = self._repo.newest_stop_row(session.id) if stop_position is not None else None
        stop_row_id = stop_row.id if stop_row is not None else None
        if row is None:
            accepted = self._repo.accept_stop_reply(session.id, step.message_id, stop_position, stop_row_id)
        else:
            accepted = self._repo.accept_reply(session.id, row.id, position, stop_position, stop_row_id)
        if not accepted:
            logger.info(f"CodeMinions session {session.id} ignored {hook}: reply already accepted")
            return None
        return step

    def step_of(self, session: CodeMinionsSession) -> Step | None:
        """The session's live step (blocking when it has a marker: its row is read), or None without one. The row is
        None when the step has no marker or the marker points at no row of the session."""
        if session.step_kind is None or session.step_message_id is None or session.snapshot_step is None:
            return None
        row = None
        if session.snapshot_in_progress is not None:
            row = self._repo.get_snapshot(session.snapshot_in_progress)
            if row is not None and row.session_id != session.id:
                row = None
        return Step(session.step_kind, session.step_message_id, SnapshotStep(session.snapshot_step), row)

    def current_step(self, session_id: str) -> Step | None:
        """``step_of`` the session as read now (blocking); None for a missing session."""
        session = self._repo.get(session_id)
        return self.step_of(session) if session is not None else None

    def _row_step(self, session_id: str, row: CodeMinionsSessionSnapshot) -> Step | None:
        """The live step whose marker is ``row`` (blocking), or None when the session's step no longer holds it."""
        session = self._repo.get(session_id)
        if session is None or session.snapshot_in_progress != row.id:
            return None
        step = self.step_of(session)
        return Step(step.kind, step.message_id, step.phase, row) if step is not None else None

    def _session_for(self, actor_name: str, hook: str) -> CodeMinionsSession | None:
        binding = self._repo.binding_by_actor(actor_name)
        session = self._repo.get(binding.session_id) if binding is not None else None
        if session is None:
            logger.info(f"CodeMinions {hook} for an unbound actor ignored")
        return session

    def _backend_step_start(self, session_id: str, row: CodeMinionsSessionSnapshot) -> str:
        """Record the binding's contract version on the row, then the actor name (blocking: runs off the loop)."""
        self._repo.record_snapshot_version(session_id, row.id)
        return self._actor_name(session_id)

    def _actor_name(self, session_id: str) -> str:
        return self._binding(session_id).actor_name

    def _binding(self, session_id: str) -> CodeMinionsBinding:
        binding = self._repo.binding(session_id)
        if binding is None:
            raise ValueError(f"CodeMinions session {session_id} has no binding")
        return binding

    def end_step(  # noqa: PLR0913  # collaborators injected explicitly
        self,
        session_id: str,
        step: Step,
        row_state: str,
        uid: str | None,
        to_state: str,
        failure_reason: FailureReason | None = None,
    ) -> bool:
        """End ``step`` (blocking): through ``end_snapshot`` when it has a row, else the repository ``end_step`` on its
        message id."""
        if step.row is not None:
            return self.end_snapshot(session_id, step.row, row_state, uid, to_state, failure_reason)
        won = self._repo.end_step(session_id, step.message_id, to_state, None, failure_reason)
        if won:
            logger.info(f"CodeMinions session {session_id} {step.kind} step ended -> {to_state}")
        else:
            logger.info(f"CodeMinions session {session_id} {step.kind} step was ended by another caller")
        return won

    def end_snapshot(  # noqa: PLR0913  # collaborators injected explicitly
        self,
        session_id: str,
        row: CodeMinionsSessionSnapshot,
        row_state: str,
        uid: str | None,
        to_state: str,
        failure_reason: FailureReason | None = None,
    ) -> bool:
        session = self._repo.get(session_id)
        won = (
            session is not None
            and session.snapshot_in_progress == row.id
            and session.step_message_id is not None
            and self._repo.end_step(
                session_id, session.step_message_id, to_state, RowEnd(row.id, row_state, uid), failure_reason
            )
        )
        if won:
            logger.info(f"CodeMinions session {session_id} snapshot {row.id} ({row.reason}) {row_state} -> {to_state}")
        else:
            logger.info(f"CodeMinions session {session_id} snapshot {row.id} was ended by another caller")
        return won

    async def resume_actor(
        self, session_id: str, actor_name: str, *, allow_in_flight_checkpoint: bool = False
    ) -> ResumeOutcome:
        """Resume the actor. ``NotFound`` is ``GONE``; ``InvalidState`` is ``RESUMED`` only when the actor then reads
        running, ``GONE`` when it reads crashed or missing; ``OutcomeUnknown`` is re-read (running: ``RESUMED``;
        missing or crashed: ``GONE``) and otherwise retried, up to ``RESUME_ATTEMPTS`` resumes, then ``UNKNOWN``; any
        other failure is ``REFUSED``."""
        suppressed = is_cleanup_only() if allow_in_flight_checkpoint else not allow_wake_or_replace()
        if suppressed:
            logger.info(f"CodeMinions session {session_id} resume suppressed while wake/replace is disabled")
            return ResumeOutcome.REFUSED
        for attempt in range(1, RESUME_ATTEMPTS + 1):
            try:
                await self._port.resume(actor_name)
                return ResumeOutcome.RESUMED
            except NotFound:
                logger.warning(f"CodeMinions session {session_id} resume found no actor")
                return ResumeOutcome.GONE
            except InvalidState:
                return await self._after_refused_resume(session_id, actor_name)
            except OutcomeUnknown:
                logger.warning(
                    f"CodeMinions session {session_id} resume attempt {attempt}/{RESUME_ATTEMPTS}: OutcomeUnknown"
                )
            except SandboxError as exc:
                logger.warning(f"CodeMinions session {session_id} resume failed: {type(exc).__name__}")
                return ResumeOutcome.REFUSED
            read = await self._read_after_unknown_resume(session_id, actor_name)
            if read is not None:
                return read
            if attempt < RESUME_ATTEMPTS:
                await asyncio.sleep(RESUME_BACKOFF_S * attempt)
        return ResumeOutcome.UNKNOWN

    async def _read_after_unknown_resume(self, session_id: str, actor_name: str) -> ResumeOutcome | None:
        """``RESUMED`` when the actor reads running, ``GONE`` when missing or crashed, None (retry) otherwise."""
        try:
            actor = await self._port.get(actor_name)
        except NotFound:
            return ResumeOutcome.GONE
        except SandboxError as exc:
            logger.warning(f"CodeMinions session {session_id} actor read after resume failed: {type(exc).__name__}")
            return None
        if actor.state is SandboxState.RUNNING:
            return ResumeOutcome.RESUMED
        if actor.state is SandboxState.CRASHED:
            return ResumeOutcome.GONE
        logger.info(f"CodeMinions session {session_id} actor reads {actor.provider_state} after an unknown resume")
        return None

    async def _after_refused_resume(self, session_id: str, actor_name: str) -> ResumeOutcome:
        try:
            actor = await self._port.get(actor_name)
        except NotFound:
            return ResumeOutcome.GONE
        except SandboxError as exc:
            logger.warning(f"CodeMinions session {session_id} actor read after resume failed: {type(exc).__name__}")
            return ResumeOutcome.REFUSED
        if actor.state is SandboxState.RUNNING:
            return ResumeOutcome.RESUMED
        logger.warning(f"CodeMinions session {session_id} resume refused in {actor.provider_state}")
        return ResumeOutcome.GONE if actor.state is SandboxState.CRASHED else ResumeOutcome.REFUSED

    async def reads_suspended(self, session_id: str, actor_name: str) -> bool | None:
        """True when the actor reads suspended, False when running, None when it is gone or crashed. An unreadable
        actor is assumed suspended (a resume then tells). Any other state raises ``ActorUnsettled``."""
        try:
            actor = await self._port.get(actor_name)
        except NotFound:
            return None
        except SandboxError as exc:
            logger.warning(f"CodeMinions session {session_id} actor read failed: {type(exc).__name__}")
            return True
        if actor.state is SandboxState.SUSPENDED:
            return True
        if actor.state is SandboxState.RUNNING:
            return False
        if actor.state is SandboxState.CRASHED:
            return None
        raise ActorUnsettled(actor.provider_state)

    async def reads_gone(self, session_id: str, actor_name: str) -> bool:
        """True when the actor reads ``NotFound`` or crashed; a transitional state (``ActorUnsettled``) reads False."""
        try:
            return await self.reads_suspended(session_id, actor_name) is None
        except ActorUnsettled:
            return False

    async def delete_actor(self, session_id: str, actor_name: str) -> bool:
        binding = await asyncio.to_thread(self._repo.binding, session_id)
        try:
            await self._port.delete(actor_name, uid=binding.actor_uid if binding else None)
        except NotFound:
            return True
        except SandboxError as exc:
            logger.warning(f"CodeMinions session {session_id} delete of {actor_name} failed: {type(exc).__name__}")
            return False
        return True

    async def delete_for_stop(self, session_id: str, binding: CodeMinionsBinding) -> bool:
        """Delete a stopping session's actor (by the binding's uid) and confirm it: True once it is gone.

        ``NotFound`` counts as deleted. An ``OutcomeUnknown`` (the delete may have landed) or an ``InvalidState`` (the
        actor is mid-transition, e.g. an unknown resume still landing) is followed by a re-read: ``NotFound`` there
        counts as deleted, anything else is retried, up to ``STOP_DELETE_ATTEMPTS`` deletes. Any other error is not
        retried. False leaves the decision to the caller: within the stop deadline the session stays ``stopping``
        for settle; past it, it ends ``stopped`` with the binding open for the reconciler."""
        actor_name = binding.actor_name
        for attempt in range(1, STOP_DELETE_ATTEMPTS + 1):
            try:
                await self._port.delete(actor_name, uid=binding.actor_uid)
                return True
            except NotFound:
                return True
            except (OutcomeUnknown, InvalidState) as exc:
                logger.warning(
                    f"CodeMinions session {session_id} delete of {actor_name} attempt {attempt}/"
                    f"{STOP_DELETE_ATTEMPTS}: {type(exc).__name__}"
                )
            except SandboxError as exc:
                logger.warning(f"CodeMinions session {session_id} delete of {actor_name} failed: {type(exc).__name__}")
                return False
            if await self._reads_absent(session_id, actor_name):
                return True
            if attempt < STOP_DELETE_ATTEMPTS:
                await asyncio.sleep(STOP_DELETE_BACKOFF_S * attempt)
        return False

    async def _reads_absent(self, session_id: str, actor_name: str) -> bool:
        """True only when the actor reads ``NotFound``; an unreadable or present actor is not absent."""
        try:
            actor = await self._port.get(actor_name)
        except NotFound:
            return True
        except SandboxError as exc:
            logger.warning(f"CodeMinions session {session_id} actor read after delete failed: {type(exc).__name__}")
            return False
        logger.info(f"CodeMinions session {session_id} actor {actor_name} still reads {actor.provider_state}")
        return False

    def _past_stop_deadline(self, session_id: str) -> bool:
        """True when the session has been ``stopping`` for longer than the step deadline (blocking)."""
        session = self._repo.get(session_id)
        if session is None or session.state_since is None:
            return False
        cutoff = utcnow() - timedelta(seconds=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S)
        return _naive_utc(session.state_since) < cutoff

    async def deliver(self, session_id: str) -> None:
        """Deliver the session's outbox after a guarded write committed a row, best effort (``deliver_best_effort``)."""
        await deliver_best_effort(self._host, session_id)

    async def hello(self, session_id: str) -> None:
        """Request ``hello`` after the clearing update (the owner sends it); a failed request is only logged.

        ``session.agent`` is an outbox row written by the guarded update that ends a phase switch, never sent here.
        """
        try:
            await self._host.hello(UUID(session_id))
        except Exception as exc:
            logger.warning(f"CodeMinions session {session_id} hello failed: {type(exc).__name__}")
