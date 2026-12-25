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

"""The one lost-actor path of a CodeMinions session (spec "Restore at detection"; AC4).

The bound actor reads ``NotFound`` or crashed (at a hook step, a settle, an admin resume, stop or suspend, or a resume
that finds it gone). The path takes the ``Step`` handle (``LostContext.step``): the ``session.stop`` step is
dispatched on its kind first, before any row is read: it deletes (``NotFound`` counts as deleted) and ends
``stopped``; it has no marker row. Otherwise the outcome follows the reason of the step's row (``step.row``):

- no marker or ``phase_switch``: end the marker keeping the state, re-read ``pending`` rows, then a
  guarded ``-> resuming`` (skipped when already ``resuming``) and a replace from the newest ready row
  (``replace.Replacer``), or ``failed`` when there is none or the session is not replaceable;
- ``suspend``: ends ``suspended`` whatever the row state; the next resume restores. A parked pause (a provider
  without memory suspend whose suspend tag read ``ready``: ``SnapshotEngine.park_if_snapshotted`` deleted the sandbox
  and kept the binding) reaches this path the same way, when its resume finds the actor gone;
- ``stop`` (a work stop's pre-stop snapshot; its ``session.stop`` step is the kind dispatch above): the stop's own
  end (``NotFound`` counts as deleted, ``stopped``, never ``failed``). Its window comes from the ``-> stopped`` write
  (``_stamp_stop``): the newest ``ready``/``pending`` row is the continue source when the stop row holds no tag, and
  with none there is no window (AC7).

A caller that passes ``LostContext.binding_id`` (the reconciler) gets a fresh read before either guarded move (to
``resuming`` or to ``failed``): nothing happens unless that binding is still open and the session is still ``work``
with no marker. Callers without ``binding_id`` are unchanged.

The engine builds ``ActorLoss`` beside ``Settler`` and ``Replacer`` and delegates ``actor_lost`` to it; it lives
outside the engine module (no import cycle). Logs carry ids, states and error types only.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from codemie.configs.logger import logger
from codemie.rest_api.models.codeminions import SessionPhase, SessionState, SnapshotReason
from codemie.service.codeminions.sessions.user_kinds import FailureReason
from codemie.service.codeminions.channel.outbox import STOP_KIND
from codemie.service.codeminions.sessions.replace import ReplaceRequest
from codemie.service.codeminions.sessions.states import allowed
from codemie.service.codeminions.sessions.wake_policy import allow_wake_or_replace

if TYPE_CHECKING:
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.rest_api.models.codeminions import CodeMinionsSession, CodeMinionsSessionSnapshot
    from codemie.service.codeminions.sessions.settle import LostContext
    from codemie.service.codeminions.sessions.snapshots import SnapshotEngine, Step

# Reasons whose checkpoint the host refused ``busy`` gets a retry with a new id (until the step's deadline guard).
BUSY_RETRY_REASONS = frozenset({SnapshotReason.STOP})
# Reasons whose checkpoint is forced when the host does not answer it in time (a busy refusal not retried, or an
# expired host step): the snapshot is taken anyway, through the provider, with no position (4g D3).
FORCE_REASONS = frozenset({SnapshotReason.STOP, SnapshotReason.SUSPEND})


def _replaceable(session: CodeMinionsSession) -> bool:
    """Only a session in phase ``work`` (never a ``starting`` one) is replaced, from ``work`` or ``resuming``."""
    return session.phase == SessionPhase.WORK and session.state in (SessionState.WORK, SessionState.RESUMING)


class ActorLoss:
    """Handles a lost actor by the step's kind, then its row's reason; built by ``SnapshotEngine`` with itself as
    ``engine``."""

    def __init__(self, repository: CodeMinionsSessionRepository, engine: SnapshotEngine) -> None:
        self._repo = repository
        self._engine = engine

    async def actor_lost(self, session_id: str, context: LostContext) -> None:
        """The one lost-actor path: the ``session.stop`` step by its kind, else by the reason of the context step's
        row (module docstring). Without a context step the session's step is read now, for the kind dispatch only: a
        caller that holds no step ends no row."""
        step = context.step
        if step is None:
            step = await asyncio.to_thread(self._engine.current_step, session_id)
        if step is not None and step.kind == STOP_KIND:
            logger.info(f"CodeMinions session {session_id} actor lost during its {step.kind} step")
            await self._engine.finish_stop(session_id, step)
            return
        held = context.step if context.step is not None and context.step.row is not None else None
        logger.info(
            f"CodeMinions session {session_id} actor lost during "
            f"{held.row.reason if held is not None else 'no snapshot'}"
        )
        if held is not None and held.row.reason == SnapshotReason.STOP:
            await self._engine.finish_stop_row(session_id, held, context.row_state, context.uid)
        elif held is not None and held.row.reason == SnapshotReason.SUSPEND:
            await self._lost_suspend(session_id, held, context)
        else:
            if held is not None and held.row.reason != SnapshotReason.PHASE_SWITCH:
                logger.info(f"CodeMinions session {session_id} snapshot reason {held.row.reason} is not phase_switch")
            await self._lost_continue(session_id, held, context)

    async def _lost_continue(self, session_id: str, step: Step | None, context: LostContext) -> None:
        """End ``step`` keeping the state (when the caller holds one), then replace from the newest restorable row
        (AC9), or ``failed`` when none exists (or the session is not replaceable)."""
        if step is not None and not await asyncio.to_thread(self._end_keeping_state, session_id, step, context):
            return
        await self._engine.reread(session_id)
        session, source = await asyncio.to_thread(self._read_for_replace, session_id, context)
        if session is None:
            return
        if source is None or not _replaceable(session) or not allow_wake_or_replace():
            await asyncio.to_thread(self._lost_fail, session)
            return
        if not await asyncio.to_thread(self._to_resuming, session, source):
            logger.info(f"CodeMinions session {session_id} changed before its lost actor was replaced")
            return
        await self._engine.replace(session_id, ReplaceRequest(source, context.agent_allowed))

    def _read_for_replace(
        self, session_id: str, context: LostContext
    ) -> tuple[CodeMinionsSession | None, CodeMinionsSessionSnapshot | None]:
        """The session to replace (fresh read, binding-checked when the caller confirmed the loss) and the newest
        restorable row (``newest_restorable``: the newest ready row of any reason), in one worker thread."""
        source = self._repo.newest_restorable(session_id)
        if context.binding_id is not None:
            return self._still_lost_on(session_id, context.binding_id), source
        return self._repo.get(session_id), source

    def _to_resuming(self, session: CodeMinionsSession, source: CodeMinionsSessionSnapshot) -> bool:
        """The guarded ``-> resuming`` (skipped when already ``resuming``); False when it loses. It stores the restored
        snapshot's time and clears ``recovered_at``: the session is ``recovering`` until the replace reaches work."""
        if session.state == SessionState.RESUMING:
            return True
        return self._repo.transition(
            session.id,
            session.version,
            [session.state],
            SessionState.RESUMING,
            recovery_snapshot_time=source.taken_at,
            recovered_at=None,
        )

    def _still_lost_on(self, session_id: str, binding_id: str) -> CodeMinionsSession | None:
        """Fresh read for a caller that confirmed the loss on ``binding_id``: the session when that binding is still
        the open one and the session is still ``work`` with no step, else None (logged with ids and states)."""
        session = self._repo.get(session_id)
        binding = self._repo.open_binding(session_id)
        open_id = binding.id if binding is not None else None
        if (
            session is not None
            and open_id == binding_id
            and session.state == SessionState.WORK
            and session.step_kind is None
        ):
            return session
        logger.info(
            f"CodeMinions session {session_id} lost actor on binding {binding_id} no longer current "
            f"(open binding {open_id}, state {session.state if session is not None else None}); left as is"
        )
        return None

    async def _lost_suspend(self, session_id: str, step: Step, context: LostContext) -> None:
        """A suspend meeting a lost actor ends ``suspended`` whatever the row state; the next resume restores."""
        if await asyncio.to_thread(
            self._engine.end_step, session_id, step, context.row_state, context.uid, SessionState.SUSPENDED
        ):
            await self._engine.after_clear(session_id, step.row, context.row_state, resumed=False)

    def _end_keeping_state(self, session_id: str, step: Step, context: LostContext) -> bool:
        session = self._repo.get(session_id)
        if session is None:
            return False
        return self._engine.end_step(session_id, step, context.row_state, context.uid, session.state)

    def _lost_fail(self, session: CodeMinionsSession) -> None:
        if not allowed(SessionState(session.state), SessionState.FAILED):
            logger.info(f"CodeMinions session {session.id} lost its actor in {session.state}; left as is")
            return
        if self._repo.transition(
            session.id,
            session.version,
            [session.state],
            SessionState.FAILED,
            failure_reason=FailureReason.UNRECOVERABLE,
        ):
            logger.info(f"CodeMinions session {session.id} lost its actor with no ready snapshot: -> failed")
        else:
            logger.info(f"CodeMinions session {session.id} changed before its lost actor was failed")
