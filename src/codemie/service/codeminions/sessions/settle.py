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

"""Settle an expired step of a CodeMinions session (spec "Step deadline", failure table; AC12, AC15).

One settle function, reused by the hooks, the admin transitions and later by 2b's loop. The session is read. An
expired checkpoint step in phase ``host`` whose reason is in ``FORCE_REASONS`` (the pre-stop ``stop`` or the
``suspend`` checkpoint) is forced, not taken over (4g D3): ``SnapshotEngine.force_snapshot``, the one engine entry the
busy hook and the redrive use too, on the expired attempt (``step_message_id``) with ``step_since`` older than the
step deadline. Its one guarded write (state, marker, phase ``host``, attempt) moves the step to ``backend`` and
re-stamps ``step_since`` as a take-over would; only its winner runs the backend step, in the background, and a loser
returns at once. Every other expired step goes through a guarded ``take_over`` on the version read: it wins only on
a live step whose ``step_since``, or a ``resuming``/``stopping`` session without a step whose ``state_since``, is
older than the step deadline, or on a ``starting`` session without a marker whose ``state_since`` is older than the
start deadline (``CODEMINIONS_START_DEADLINE_S``). Only the winner makes port calls, and it settles the step it read;
a loser returns at once.

Takeover re-stamps ``step_since`` (or ``state_since``), so a second caller sees a live marker: an admin transition
then answers 409 and a hook does nothing. It also moves a ``host`` marker to ``backend``, so a late host reply is
refused and starts no backend step beside the settling one. An admin transition awaits settling inline; a hook runs it
in its background step. A forced step is still live (phase ``backend``) when settle returns, so an admin transition
on it answers 409 like on any live step.

- The ``session.stop`` step of a work stop, in either phase, dispatched on its kind before any row is read (it may
  have no marker): delete (``NotFound`` counting as deleted) -> ``stopped`` with the step ended through
  ``SnapshotEngine.finish_stop``, never ``failed``; it holds no tag to read.
- Step ``host`` of a ``stop`` or ``suspend`` checkpoint (forced, above): durable suspend -> tag -> the reason's
  continuation, with no checkpoint position, as for a busy refusal: a stop goes on to the ``session.stop`` step and
  ends ``stopped`` with ``continue_until`` from the stop tag; a pause ends ``suspended``. The forced snapshot is
  crash-consistent; on a provider that keeps process memory it restores that memory (a hung agent included), never a
  fresh host. A durable suspend that finds the actor gone goes to ``actor_lost``.
- Step ``host`` of any other reason (the phase switch): the snapshot fails per the failure table
  (``SnapshotEngine.fail_snapshot``, the actor read first; a lost actor goes to ``actor_lost``).
- Step ``backend``: the recorded tag is read (``NotFound`` -> ``failed``, any other error -> ``uncertain``, found ->
  ``pending``/``ready``/``failed`` by readiness), then the actor. A ``failed`` or ``uncertain`` row ends per the
  failure table (``SnapshotEngine.fail_snapshot``: ``stop`` resumes, sends ``session.stop`` and ends ``stopped``
  without ``continue_until``; the other reasons resume, ``hello``, ``work``). Otherwise the snapshot ends by its
  reason through ``SnapshotEngine.finish_snapshot`` with the actor read (``phase_switch``: resume only
  if suspended, ``hello``, ``work``; ``suspend``: stays suspended, ``suspended``, no ``hello``; ``stop``: resume,
  then the ``session.stop`` step). An actor that reads ``NotFound`` (or crashed) goes to ``SnapshotEngine.actor_lost``
  whatever the tag read: replace from the newest ready row (``failed`` without one), a suspend ends ``suspended``, a
  stop ends ``stopped``.
- An actor in a transitional state (``ActorUnsettled``) decides nothing: the step is left as taken over, for the next
  caller past the deadline.
- ``resuming`` without a marker whose newest open binding has no uid: a replace in flight, finished by
  ``SnapshotEngine.finish_in_flight`` (running -> uid recorded, ``work`` with ``stop_reason`` cleared, ``hello``;
  ``NotFound``/crashed -> ``failed``; anything else left for a later settle).
- ``resuming`` without a marker otherwise: actor running -> ``work`` + ``hello``; suspended -> resume again
  (refused resume -> ``failed``); ``NotFound``, crashed or a resume that finds it gone -> ``actor_lost``
  (replace on the current ``resuming`` version, ``failed`` without a ready row).
- ``stopping`` without a marker: delete (``NotFound`` counts as deleted; an unknown outcome re-read and retried) ->
  ``stopped``; a delete that stays unconfirmed still ends ``stopped`` and leaves the binding open, naming the live
  actor, for the reconciler's stopped step.
- ``starting`` past the start deadline: delete the bound actor by uid, by name without one (``NotFound`` counts as
  deleted) -> ``failed`` with the binding ended; a failed delete stays ``starting`` for the next caller. A
  ``starting`` session is never replaced.

After this settle, ``SnapshotEngine.settle`` runs a recorded stop intent (``stop_requested_reason``, EPMCDME-17754 F3)
of a session with no live step, with the stored reason, through the session service's stop dispatch; a ``stopping``
session left by a stop past the chat Stop's deadline is ended here (``_settle_stopping``) like any other.

Logs carry ids, states and error types only.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.repository.codeminions_session_repository import Cutoffs
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsSession,
    SessionPhase,
    SessionState,
    SnapshotRowState,
    SnapshotStep,
    utcnow,
)
from codemie.service.codeminions.sessions.user_kinds import FailureReason
from codemie.service.codeminions.sessions.wake_policy import allow_wake_or_replace
from codemie.service.codeminions.channel.outbox import STOP_KIND
from codemie.service.codeminions.sandbox.errors import NotFound, SandboxError
from codemie.service.codeminions.sandbox.values import Readiness

if TYPE_CHECKING:
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.service.codeminions.runtime import CodeMinionsRuntime
    from codemie.service.codeminions.sessions.snapshots import SnapshotEngine, Step
    from codemie.service.codeminions.sandbox.port import SandboxPort

# Row states that end a snapshot per the failure table rather than by its reason.
_FAILED_ROW_STATES = (SnapshotRowState.FAILED, SnapshotRowState.UNCERTAIN)

_READINESS_ROW_STATE = {
    Readiness.READY: SnapshotRowState.READY,
    Readiness.PENDING: SnapshotRowState.PENDING,
    Readiness.FAILED: SnapshotRowState.FAILED,
}


def settle_transition(
    repo: CodeMinionsSessionRepository,
    session_id: str,
    src: SessionState,
    dst: SessionState,
    failure_reason: FailureReason | None = None,
) -> bool:
    """The guarded settle transition ``src`` -> ``dst`` on the session's current version (blocking); a move into
    ``failed`` carries its ``failure_reason`` in the same write."""
    current = repo.get(session_id)
    if current is None:
        return False
    fields = {"failure_reason": failure_reason} if failure_reason is not None else {}
    won = repo.transition(current.id, current.version, [src], dst, **fields)
    if won:
        logger.info(f"CodeMinions session {session_id} settled {src} -> {dst}")
    return won


def settle_transition_and_end(  # noqa: PLR0913  # collaborators injected explicitly
    repo: CodeMinionsSessionRepository,
    session_id: str,
    src: SessionState,
    dst: SessionState,
    binding: CodeMinionsBinding | None,
    failure_reason: FailureReason | None = None,
) -> None:
    """The guarded settle transition; the winner also ends ``binding``, the one whose actor was deleted. Only that
    binding: ``dst`` (``stopped`` or a failed continue's ``failed``) is continuable the moment the transition commits,
    so a continue may already have opened the next binding. Shared by ``Settler`` and the engine's failed-setup path
    (blocking: run it off the loop)."""
    if settle_transition(repo, session_id, src, dst, failure_reason) and binding is not None:
        repo.end_binding_by_id(binding.id)


def log_actor_left(session_id: str, binding: CodeMinionsBinding) -> None:
    """The stop ended ``stopped`` without a confirmed delete: the open binding still names the live actor, and the
    reconciler's stopped step (``Reconciler._stopped``) deletes it and ends the binding."""
    logger.warning(
        f"CodeMinions session {session_id} stopped past its deadline without a confirmed delete of "
        f"{binding.actor_name}; binding {binding.id} left open for the reconciler"
    )


class ResumeOutcome(StrEnum):
    """Result of resuming an actor: resumed, refused (still there), gone (missing or crashed), or unknown (every
    bounded attempt answered ``OutcomeUnknown`` and the actor still reads neither running nor gone)."""

    RESUMED = "resumed"
    REFUSED = "refused"
    GONE = "gone"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class LostContext:
    """What ``SnapshotEngine.actor_lost`` ends: the live ``Step`` as its caller holds it (None: the caller holds no
    step; ``actor_lost`` then reads the session's step only to dispatch a ``session.stop`` step) with the state and uid
    to record on its row, and whether ``session.agent`` may follow ``hello`` after a replace. The marker row is
    ``step.row``; there is no second row handle.

    ``binding_id`` is set only by a caller that confirmed the loss on that binding earlier (the reconciler): the
    continue path then re-reads the session right before its guarded move and returns unless that binding is still
    the open one and the session is still ``work`` with no marker. Callers that pass no ``binding_id`` (the 2b-1
    hook, settle and admin paths) get no such check."""

    step: Step | None = None
    row_state: str = SnapshotRowState.FAILED
    uid: str | None = None
    agent_allowed: bool = True
    binding_id: str | None = None


class ActorUnsettled(Exception):
    """The actor is in a transitional or unknown state (resuming, suspending, deleting, reverting, unspecified).

    Its state cannot decide a continuation yet: the step is left for a later settle."""


class Settler:
    """Settles an expired step; built by ``SnapshotEngine`` with itself as ``engine``."""

    def __init__(
        self,
        repository: CodeMinionsSessionRepository,
        runtime: CodeMinionsRuntime,
        engine: SnapshotEngine,
    ) -> None:
        self._repo = repository
        self._runtime = runtime
        self._engine = engine

    @property
    def _port(self) -> SandboxPort:
        return self._runtime.port

    async def settle(self, session_id: str) -> bool:
        """Force an expired ``stop``/``suspend`` checkpoint in phase ``host``, or take over any other expired step
        and settle it. A revoked ``resuming`` session with no step is given up at once, with no deadline
        (``_give_up_resuming``). True only for the caller whose guarded write won (the forced backend step then runs
        in the background); True for the revoked give-up whatever its write did."""
        now = utcnow()
        cutoffs = Cutoffs(
            step=now - timedelta(seconds=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S),
            start=now - timedelta(seconds=config.CODEMINIONS_START_DEADLINE_S),
            resume_giveup=now - timedelta(seconds=config.CODEMINIONS_RESUME_DEADLINE_S),
        )
        session = await asyncio.to_thread(self._repo.get, session_id)
        if session is None:
            return False
        if session.revoked and session.state == SessionState.RESUMING and session.step_kind is None:
            binding = await asyncio.to_thread(self._repo.open_binding, session_id)
            await self._give_up_resuming(session, binding)
            return True
        forced = await asyncio.to_thread(self._forceable_step, session)
        if forced is not None:
            # 4g D3: the expired stop or pause checkpoint is forced, not failed; a lost guard is a no-op.
            return await self._engine.force_snapshot(
                session_id,
                forced,
                forced.message_id,
                since=cutoffs.step,
            )
        if session.state == SessionState.WORK and session.step_kind is None:
            # No take_over: a work session has no step to take over, and its candidate write would re-stamp the row.
            return await self._settle_without_hello(session, cutoffs.start)
        if not await asyncio.to_thread(self._repo.take_over, session_id, cutoffs, session.version):
            return False
        logger.info(
            f"CodeMinions session {session_id} took over an expired step: state {session.state}, "
            f"step {session.snapshot_step}"
        )
        try:
            await self._settle_taken(session, cutoffs)
        except ActorUnsettled as exc:
            logger.info(f"CodeMinions session {session_id} actor reads {exc}; left for a later settle")
        return True

    def _forceable_step(self, session: CodeMinionsSession) -> Step | None:
        """The session's checkpoint step in phase ``host`` whose row's reason is in ``FORCE_REASONS`` (the pre-stop
        ``stop`` or the ``suspend`` checkpoint), else None. Revoked sessions never force snapshots: they are taken
        over and ended directly. Such a step is forced past its deadline, never taken over: ``force_backend`` requires
        phase ``host``, which ``take_over`` would already have left."""
        if session.revoked:
            return None
        if session.snapshot_step != SnapshotStep.HOST or session.snapshot_in_progress is None:
            return None
        if session.step_kind == STOP_KIND or session.state not in (SessionState.STOPPING, SessionState.SUSPENDING):
            return None
        from codemie.service.codeminions.sessions.lost import FORCE_REASONS  # lost -> replace -> settle: import late

        step = self._engine.step_of(session)
        if step is None or step.row is None or step.row.reason not in FORCE_REASONS:
            return None
        return step

    async def _settle_taken(self, session: CodeMinionsSession, cutoffs: Cutoffs) -> None:
        step = await asyncio.to_thread(self._engine.step_of, session)
        if session.snapshot_in_progress is not None and (step is None or step.row is None):
            logger.warning(f"CodeMinions session {session.id} marker points at no row of the session; not settled")
            return
        if step is not None and step.kind == STOP_KIND:
            # The session.stop step, in either phase, by its kind: no tag to read; it deletes and ends stopped.
            await self._engine.finish_stop(session.id, step)
            return
        if step is not None and step.row is not None:
            await self._settle_marker(session, step)
            return
        if session.state == SessionState.RESUMING:
            await self._settle_resuming(session, cutoffs.resume_giveup)
            return
        unmarked = {
            SessionState.STOPPING: self._settle_stopping,
            SessionState.STARTING: self._settle_starting,
        }.get(SessionState(session.state))
        if unmarked is not None:
            await unmarked(session)

    # --- marker -----------------------------------------------------------------------------------------------------

    async def _settle_marker(self, session: CodeMinionsSession, step: Step) -> None:
        if session.revoked:
            await self._settle_revoked_marker(session, step)
            return
        row = step.row
        if session.snapshot_step == SnapshotStep.HOST:
            await self._engine.fail_snapshot(
                session.id,
                step,
                SnapshotRowState.FAILED,
                suspended=None,
            )
            return

        row_state, uid = await self._read_tag(session.id, row.tag_name)
        actor_name = await asyncio.to_thread(self._actor_name, session.id)
        suspended = await self._engine.reads_suspended(session.id, actor_name) if actor_name else None
        if suspended is None:
            # The actor is gone (NotFound or crashed): the one lost-actor path decides by the marker's reason.
            await self._engine.actor_lost(session.id, LostContext(step, row_state, uid))
            return
        if row_state in _FAILED_ROW_STATES:
            # Failure table (AR-2) over the reason's own end: a failed pre-stop snapshot ends without a window.
            await self._engine.fail_snapshot(
                session.id,
                step,
                row_state,
                uid,
                suspended=suspended,
            )
            return
        await self._engine.finish_snapshot(
            session.id,
            step,
            row_state,
            uid,
            suspended=bool(suspended),
        )

    async def _settle_revoked_marker(self, session: CodeMinionsSession, step: Step) -> None:
        """A revoked session's expired marker is never forced, resumed or snapshotted: clear the marker, delete the
        actor and end ``stopped``."""
        from codemie.service.codeminions.sessions.states import allowed

        if session.state == SessionState.STOPPING:
            await self._engine.finish_stop_row(session.id, step, SnapshotRowState.FAILED, None)
            return
        to_state = SessionState.SUSPENDED if session.state == SessionState.SUSPENDING else session.state
        await asyncio.to_thread(self._engine.end_step, session.id, step, SnapshotRowState.FAILED, None, to_state)
        current = await asyncio.to_thread(self._repo.get, session.id)
        if current is None or current.state in (SessionState.STOPPED, SessionState.FAILED):
            return
        if current.state != SessionState.STOPPING:
            if not allowed(SessionState(current.state), SessionState.STOPPING):
                return
            if not await asyncio.to_thread(
                self._repo.transition,
                current.id,
                current.version,
                [SessionState(current.state)],
                SessionState.STOPPING,
                stop_reason="revoked",
            ):
                return
        await self._settle_stopping(current)

    async def _read_tag(self, session_id: str, tag_name: str) -> tuple[str, str | None]:
        try:
            snapshot = await self._port.get_snapshot(tag_name)
        except NotFound:
            return SnapshotRowState.FAILED, None
        except SandboxError as exc:
            logger.warning(f"CodeMinions session {session_id} read of tag {tag_name} failed: {type(exc).__name__}")
            return SnapshotRowState.UNCERTAIN, None
        return _READINESS_ROW_STATE.get(snapshot.readiness, SnapshotRowState.PENDING), snapshot.uid

    # --- resuming, stopping and starting without a marker -----------------------------------------------------------

    @staticmethod
    def _resuming_past_giveup(session: CodeMinionsSession, giveup: datetime | None) -> bool:
        since = session.resuming_since or session.state_since
        return giveup is not None and since is not None and since < giveup

    async def _settle_resuming(
        self,
        session: CodeMinionsSession,
        giveup: datetime | None = None,
    ) -> None:
        """Settle an expired ``resuming`` session. Past ``giveup`` (the resume deadline) it gives up instead: see
        ``_give_up_resuming``. The clock is ``resuming_since``, the one deadline column ``take_over`` never re-stamps
        (it re-stamps ``state_since`` on every pass); a legacy row without it falls back to ``state_since`` as read
        before this take-over."""
        binding = await asyncio.to_thread(self._repo.open_binding, session.id)
        if self._resuming_past_giveup(session, giveup):
            await self._give_up_resuming(session, binding)
            return
        if binding is not None and binding.actor_uid is None:
            await self._settle_in_flight_replace(session, binding)
            return
        await self._settle_bound_resuming(session, binding)

    async def _settle_in_flight_replace(
        self,
        session: CodeMinionsSession,
        binding: CodeMinionsBinding,
    ) -> None:
        if not allow_wake_or_replace():
            await self._give_up_resuming(session, binding)
            return
        # A replace in flight (a continue has no older open binding): finish it under the new name.
        await self._engine.finish_in_flight(session, binding)

    async def _settle_bound_resuming(
        self,
        session: CodeMinionsSession,
        binding: CodeMinionsBinding | None,
    ) -> None:
        actor_name = await asyncio.to_thread(self._actor_name, session.id)
        suspended = await self._engine.reads_suspended(session.id, actor_name) if actor_name else None
        if not allow_wake_or_replace() and (suspended is None or suspended):
            await self._give_up_resuming(session, binding)
            return
        outcome = ResumeOutcome.GONE if suspended is None else ResumeOutcome.RESUMED
        if suspended:
            outcome = await self._engine.resume_actor(session.id, actor_name)
        if outcome == ResumeOutcome.GONE:
            # Already ``resuming``: actor_lost replaces on the current version, or fails without a ready row.
            await self._engine.actor_lost(session.id, LostContext())
            return
        to_state = SessionState.WORK if outcome == ResumeOutcome.RESUMED else SessionState.FAILED
        reason = FailureReason.SANDBOX_FAILED if to_state == SessionState.FAILED else None
        if await asyncio.to_thread(
            settle_transition, self._repo, session.id, SessionState.RESUMING, to_state, reason
        ) and (to_state == SessionState.WORK):
            await self._engine.hello(session.id)

    async def _give_up_resuming(self, session: CodeMinionsSession, binding: CodeMinionsBinding | None) -> None:
        """Past the resume deadline: delete the actor of the open binding (an in-flight replace's new name included),
        then ``failed`` with ``sandbox_failed``, ending that binding. A failed delete leaves the session ``resuming``
        for the next pass."""
        if binding is not None and not await self._engine.delete_actor(session.id, binding.actor_name):
            return
        await asyncio.to_thread(
            settle_transition_and_end,
            self._repo,
            session.id,
            SessionState.RESUMING,
            SessionState.FAILED,
            binding,
            FailureReason.SANDBOX_FAILED,
        )

    async def _settle_stopping(self, session: CodeMinionsSession) -> None:
        """Past the stop deadline (``take_over`` won on it): delete the actor, confirmed (``delete_for_stop``), then
        ``stopped``. A delete it cannot confirm still ends ``stopped`` (stand fix 1: never ``stopping`` for ever),
        keeping the binding open, naming the live actor, for the reconciler's stopped step."""
        binding = await asyncio.to_thread(self._repo.binding, session.id)
        deleted = binding is None or await self._engine.delete_for_stop(session.id, binding)
        await self._engine.reread_before_stopped(session.id)  # the -> stopped write chooses the continue source
        ended = binding if deleted else None
        await asyncio.to_thread(
            settle_transition_and_end, self._repo, session.id, SessionState.STOPPING, SessionState.STOPPED, ended
        )
        if not deleted:
            log_actor_left(session.id, binding)

    async def _settle_starting(self, session: CodeMinionsSession) -> None:
        """Past the start deadline: delete the actor (by the binding's uid, by name without one), then ``failed`` with
        ``start_timeout`` when no actor was bound, ``agent_failed`` when one was bound and no ``hello`` arrived."""
        binding = await asyncio.to_thread(self._repo.binding, session.id)
        if binding is not None and not await self._engine.delete_actor(session.id, binding.actor_name):
            return
        await asyncio.to_thread(
            settle_transition_and_end,
            self._repo,
            session.id,
            SessionState.STARTING,
            SessionState.FAILED,
            binding,
            _start_failure(binding),
        )

    async def _settle_without_hello(self, session: CodeMinionsSession, cutoff: datetime) -> bool:
        """A ``work`` session (phase ``work``, no step) whose open binding has had no ``hello`` since before
        ``cutoff`` (the clock is the binding's creation, so a wake or replace is measured from its own binding): the
        actor is deleted, then the guarded ``work`` -> ``failed`` (``agent_failed``) write wins only while that
        binding is still open with no ``claimed_at``. The binding is re-read right before the delete and a ``hello``
        seen there skips it; a failed delete writes nothing, leaving the session for the next pass. A ``hello`` landing
        between that re-read and the delete is a residual window: the write loses and the session stays ``work`` with
        its actor gone, for the lost path to restore from a snapshot."""
        binding = await asyncio.to_thread(self._repo.open_binding, session.id)
        if session.phase != SessionPhase.WORK or not _unclaimed_before(binding, cutoff):
            return False
        current = await asyncio.to_thread(self._repo.open_binding, session.id)
        if current is None or current.id != binding.id or current.claimed_at is not None:
            return False
        if not await self._engine.delete_actor(session.id, binding.actor_name):
            return False
        won = await asyncio.to_thread(
            self._repo.fail_without_hello, session.id, session.version, binding.id, FailureReason.AGENT_FAILED
        )
        if won:
            logger.info(f"CodeMinions session {session.id} settled work -> failed: no hello on binding {binding.id}")
        else:
            logger.warning(
                f"CodeMinions session {session.id} deleted actor {binding.actor_name} but a hello or another writer "
                f"won; left in {session.state}"
            )
        return won

    # --- helpers ----------------------------------------------------------------------------------------------------

    def _actor_name(self, session_id: str) -> str | None:
        binding = self._repo.binding(session_id)
        return binding.actor_name if binding is not None else None


def _start_failure(binding: CodeMinionsBinding | None) -> FailureReason:
    """Why an expired ``starting`` session failed: ``agent_failed`` when an actor was bound and no ``hello`` arrived
    on it, ``start_timeout`` otherwise (no sandbox bound, or the agent answered and the start still ran out)."""
    if binding is not None and binding.actor_uid is not None and binding.claimed_at is None:
        return FailureReason.AGENT_FAILED
    return FailureReason.START_TIMEOUT


def _unclaimed_before(binding: CodeMinionsBinding | None, cutoff: datetime) -> bool:
    return binding is not None and binding.claimed_at is None and binding.created_at < cutoff
