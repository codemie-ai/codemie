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

"""The one replace path of a CodeMinions session (spec "One replace path"; AC9, AC14).

A replace runs on a session a guarded update already moved into ``resuming``. It mints a name and opens a new binding
before create (C108), creates the actor from a snapshot row's tag and template, then the guarded bind write (the same
``bind_actor`` start uses, guarded on ``resuming``) puts the uid on the new binding and ends the old one. A guarded
``resuming -> work`` clears ``stop_reason`` and, when allowed and the source row's reason is ``phase_switch``, writes
the new binding's one ``session.agent`` outbox row in the same update; ``hello`` and a best-effort delivery follow. A
crashed old actor is then deleted by uid (``NotFound`` counts as deleted; a failed delete is only logged, orphans are
2b-2).

Outcomes:

- create fails (any ``SandboxError`` but ``OutcomeUnknown``, including ``SnapshotNotUsable`` and the adapter's tag read
  ``NotFound``/``InvalidState``): ``resuming -> failed``, the new binding ended, a crashed old actor deleted;
- ``OutcomeUnknown``: the session stays ``resuming`` with the new binding open and its name recorded (2b-2);
- the bind write loses: the created actor is deleted, as start does, and its binding ended once it is gone;
- the bind write loses because settle's ``finish_in_flight`` already bound this binding to the created actor: the
  replace counts as done and the actor is kept;
- the egress policy step fails (AC7): the created actor is deleted by uid, then the failed-create outcome; when that
  delete fails too, the session still fails but the new binding stays open, naming the live actor, so settle and the
  reconciler can delete it later;
- the resume fails (requirement 15): as a failed policy step; ``OutcomeUnknown`` on resume: as on create.

A sandbox created from a snapshot is returned SUSPENDED (the port contract), so every replace resumes it after the
egress policy step and before the bind write and ``hello`` (whose reclaim carries the snapshot's claimed token).
Restore and continue use only this create-from-tag path, never a revert.

The egress policy step (``apply_egress_policy``) runs after create and before the bind write, so before any
``hello`` of the new binding. Start calls the same helper; a policy that cannot be built from configuration
(``EgressNotConfigured`` on a lost-actor replace, which is not admitted) is a failure like a port error.

``finish_in_flight`` completes a replace interrupted after create (settle's ``resuming`` branch): a running actor gets
the egress policy step, the bind write and ``work``; a suspended one gets the policy step, the resume, then the same;
one that reads ``NotFound`` or crashed, or fails the policy step or the resume, takes the failed-create outcome, which
also deletes a crashed older actor by uid and ends that older binding once its actor is gone.

The engine builds the ``Replacer`` beside ``Settler``; it lives outside the service module (no import cycle). Logs
carry ids, states and error types only.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from codemie.configs.logger import logger
from codemie.repository.codeminions_session_repository import BindActor
from codemie.rest_api.models.codeminions import SessionState, SnapshotReason, utcnow
from codemie.service.codeminions.sessions.user_kinds import FailureReason
from codemie.service.codeminions.sessions.wake_policy import allow_wake_or_replace
from codemie.service.codeminions.channel import tokens
from codemie.service.codeminions.channel.outbox import agent_message
from codemie.service.codeminions.sessions.egress import EgressNotConfigured, egress_policy_from_config
from codemie.service.codeminions.sessions.settle import ActorUnsettled
from codemie.service.codeminions.sandbox.errors import NotFound, OutcomeUnknown, SandboxError
from codemie.service.codeminions.sandbox.naming import new_name

if TYPE_CHECKING:
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.rest_api.models.codeminions import CodeMinionsBinding, CodeMinionsSession, CodeMinionsSessionSnapshot
    from codemie.service.codeminions.runtime import CodeMinionsRuntime
    from codemie.service.codeminions.sessions.snapshots import SnapshotEngine
    from codemie.service.codeminions.sandbox.port import SandboxPort
    from codemie.service.codeminions.sandbox.values import Actor


class PolicyStep(StrEnum):
    """How the egress policy step ended: ``applied``; ``failed`` with the actor deleted (or already gone); or
    ``undeleted``: failed, and the delete failed too, so the actor without its policy is still there."""

    APPLIED = "applied"
    FAILED = "failed"
    UNDELETED = "undeleted"


async def apply_egress_policy(port: SandboxPort, session_id: str, actor: Actor) -> PolicyStep:
    """The egress policy step of every new binding (AC7): make the created actor's policy equal the manifest
    (``APPLIED``); otherwise the actor is deleted by uid (``NotFound`` counts as deleted) and the caller fails its
    step. ``UNDELETED`` says that delete failed, so the caller must keep a binding that names the actor."""
    try:
        await port.ensure_egress_policy(actor.name, egress_policy_from_config())
        return PolicyStep.APPLIED
    except EgressNotConfigured as exc:
        logger.error(f"CodeMinions session {session_id} egress policy settings {exc.settings} unset or invalid")
    except SandboxError as exc:
        logger.warning(f"CodeMinions session {session_id} egress policy of {actor.name} failed: {type(exc).__name__}")
    if await delete_actor(port, session_id, actor.name, actor.uid):
        return PolicyStep.FAILED
    return PolicyStep.UNDELETED


async def delete_actor(port: SandboxPort, session_id: str, name: str, uid: str | None) -> bool:
    """Delete by uid when known; ``NotFound`` counts as deleted. A failure is only logged (False)."""
    try:
        await port.delete(name, uid=uid)
    except NotFound:
        return True
    except SandboxError as exc:
        logger.warning(f"CodeMinions session {session_id} delete of {name} failed: {type(exc).__name__}")
        return False
    return True


class ReplaceOutcome(StrEnum):
    """How a replace ended: ``replaced`` (``work`` on the new binding), ``failed`` (``failed``), ``unknown`` (still
    ``resuming``, the new binding open for a later settle or 2b-2), ``lost`` (another caller moved the session)."""

    REPLACED = "replaced"
    FAILED = "failed"
    UNKNOWN = "unknown"
    LOST = "lost"


@dataclass(frozen=True)
class ReplaceRequest:
    """The snapshot row to replace from, and whether ``session.agent`` may follow ``hello``."""

    source: CodeMinionsSessionSnapshot
    agent_allowed: bool = True


class _Bound(StrEnum):
    """How the bind write and the move to ``work`` ended: the bind lost, the session left ``resuming``, or ``work``
    (with the ``session.agent`` row written, or without)."""

    LOST = "lost"
    LEFT = "left"
    WORK = "work"
    WORK_AGENT = "work_agent"


@dataclass(frozen=True)
class _OldActor:
    name: str
    uid: str | None


class Replacer:
    """Replaces a ``resuming`` session's actor; built by ``SnapshotEngine`` with itself as ``engine``."""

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

    async def replace(self, session_id: str, request: ReplaceRequest) -> ReplaceOutcome:
        """New binding -> create from ``request.source`` -> policy step -> resume -> bind write -> ``work`` +
        ``hello`` -> delete a crashed old actor. The session must already be ``resuming``."""
        if not allow_wake_or_replace():
            logger.info(f"CodeMinions session {session_id} replace suppressed while wake/replace is disabled")
            return ReplaceOutcome.FAILED
        old, binding = await asyncio.to_thread(self._open_new_binding, session_id, request)
        logger.info(f"CodeMinions session {session_id} replacing with actor {binding.actor_name}")
        source = request.source
        try:
            actor = await self._port.create(binding.actor_name, template=source.template_name, snapshot=source.tag_name)
        except OutcomeUnknown:
            return self._create_unknown(session_id, binding)
        except SandboxError as exc:
            return await self._create_failed(session_id, binding, old, exc)

        agent = request.agent_allowed and source.reason == SnapshotReason.PHASE_SWITCH
        outcome = await self._bind_and_work(session_id, binding, actor, agent, resume=True)
        if outcome in (ReplaceOutcome.REPLACED, ReplaceOutcome.FAILED):
            await self._delete_crashed(session_id, old)
        return outcome

    def _open_new_binding(
        self, session_id: str, request: ReplaceRequest
    ) -> tuple[_OldActor | None, CodeMinionsBinding]:
        """The old open binding's actor and the new binding (name minted, token sealed), in one worker thread."""
        old_binding = self._repo.open_binding(session_id)
        old = _OldActor(old_binding.actor_name, old_binding.actor_uid) if old_binding is not None else None
        previous = self._repo.binding(session_id)
        binding = self._repo.insert_binding(
            session_id,
            new_name(),
            token_enc=tokens.seal(tokens.new_token()),
            bound_session_id=previous.bound_session_id if previous else None,
            source_snapshot_id=request.source.id,
            contract_version=request.source.contract_version,
        )
        return old, binding

    async def finish_in_flight(self, session: CodeMinionsSession, binding: CodeMinionsBinding) -> ReplaceOutcome:
        """Finish a replace interrupted after create: ``binding`` is the newest open one, with no uid yet. A running
        actor gets the egress policy step, the bind write and ``work`` (agent message when the newest restorable row
        is a ``phase_switch``); a suspended one is resumed after the policy step, before the bind write; ``NotFound``
        or crashed, or a failed policy step or resume, fails the session as the in-flight failed outcome; any other
        state is left for a later settle."""
        try:
            suspended = await self._engine.reads_suspended(session.id, binding.actor_name)
        except ActorUnsettled as exc:
            logger.info(f"CodeMinions session {session.id} replace in flight: actor reads {exc}; left")
            return ReplaceOutcome.UNKNOWN
        if suspended is None:
            return await self._in_flight_lost(session.id, binding)
        try:
            actor = await self._port.get(binding.actor_name)
        except SandboxError as exc:
            logger.warning(f"CodeMinions session {session.id} replace in flight read failed: {type(exc).__name__}")
            return ReplaceOutcome.UNKNOWN
        newest = await asyncio.to_thread(self._repo.newest_restorable, session.id)
        agent = newest is not None and newest.reason == SnapshotReason.PHASE_SWITCH
        outcome = await self._bind_and_work(session.id, binding, actor, agent, resume=suspended)
        if outcome == ReplaceOutcome.FAILED:
            await self._release_older(session.id, binding)
        return outcome

    # --- outcomes ---------------------------------------------------------------------------------------------------

    def _create_unknown(self, session_id: str, binding: CodeMinionsBinding) -> ReplaceOutcome:
        """The new binding stays open with its recorded name; the session stays ``resuming`` for 2b-2."""
        logger.warning(f"CodeMinions session {session_id} create of {binding.actor_name} outcome unknown")
        return ReplaceOutcome.UNKNOWN

    async def _create_failed(
        self, session_id: str, binding: CodeMinionsBinding, old: _OldActor | None, exc: SandboxError
    ) -> ReplaceOutcome:
        """``resuming -> failed``, end the new binding, delete a crashed old actor."""
        logger.warning(f"CodeMinions session {session_id} create of {binding.actor_name} failed: {type(exc).__name__}")
        await asyncio.to_thread(self._fail, session_id, binding)
        await self._delete_crashed(session_id, old)
        return ReplaceOutcome.FAILED

    async def _in_flight_lost(self, session_id: str, binding: CodeMinionsBinding) -> ReplaceOutcome:
        """The in-flight actor reads ``NotFound`` or crashed: the failed-create outcome, deleting it by name, then the
        older binding the replace would have ended."""
        logger.warning(f"CodeMinions session {session_id} replace in flight: actor {binding.actor_name} is gone")
        await asyncio.to_thread(self._fail, session_id, binding)
        await self._delete(session_id, _OldActor(binding.actor_name, None))
        await self._release_older(session_id, binding)
        return ReplaceOutcome.FAILED

    async def _release_older(self, session_id: str, in_flight: CodeMinionsBinding) -> None:
        """With the in-flight binding ended, the open one left is the replaced actor's: delete that actor by uid when it
        is crashed and end its binding once the actor is gone. A live (or unreadable) actor keeps its binding. An
        in-flight binding kept open (its actor could not be deleted) leaves the older one as it is."""
        older = await asyncio.to_thread(self._repo.open_binding, session_id)
        if older is None or older.id == in_flight.id:
            return
        if await self._delete_crashed(session_id, _OldActor(older.actor_name, older.actor_uid)):
            await asyncio.to_thread(self._repo.end_binding_by_id, older.id)

    async def _bind_lost(self, session_id: str, binding: CodeMinionsBinding, actor: Actor) -> ReplaceOutcome:
        """Another caller moved the session first: remove what this replace created, as start does. When that caller
        was settle finishing this very replace (the binding is open and carries the actor's uid), keep the actor."""
        current = await asyncio.to_thread(self._repo.open_binding, session_id)
        if current is not None and current.id == binding.id and current.actor_uid == actor.uid:
            logger.info(f"CodeMinions session {session_id} replace was finished by settle on {actor.name}")
            return ReplaceOutcome.REPLACED
        logger.info(f"CodeMinions session {session_id} changed during replace; deleting actor {actor.name}")
        if await self._delete(session_id, _OldActor(actor.name, actor.uid)):
            await asyncio.to_thread(self._repo.end_binding_by_id, binding.id)
        return ReplaceOutcome.LOST

    # --- steps ------------------------------------------------------------------------------------------------------

    async def _bind_and_work(  # noqa: PLR0913  # the session, the new binding and actor, and what the message is
        self,
        session_id: str,
        binding: CodeMinionsBinding,
        actor: Actor,
        agent: bool,
        *,
        resume: bool,
    ) -> ReplaceOutcome:
        """The egress policy step, then (when ``resume``) the resume of the suspended create-from-tag actor, then the
        guarded bind write on ``resuming``, then ``resuming -> work`` clearing ``stop_reason`` (writing the binding's
        ``session.agent`` row when ``agent``; it carries no model: the next message does), then hello and a best-effort
        delivery. A failed policy step or resume fails the session: ``failed``; a resume whose outcome is unknown
        leaves it ``resuming`` (``unknown``).
        ``binding`` is ended once its actor is deleted; when that delete failed it stays open, naming the live actor
        for settle and the reconciler (CR-001)."""
        step = await apply_egress_policy(self._port, session_id, actor)
        if step != PolicyStep.APPLIED:
            await asyncio.to_thread(self._fail, session_id, binding, step == PolicyStep.FAILED)
            return ReplaceOutcome.FAILED
        if resume and (stopped := await self._resume(session_id, binding, actor)) is not None:
            return stopped
        bound = await asyncio.to_thread(self._bind_write, session_id, binding, actor, agent)
        if bound == _Bound.LOST:
            return await self._bind_lost(session_id, binding, actor)
        if bound == _Bound.LEFT:
            return ReplaceOutcome.LOST
        with_agent = bound == _Bound.WORK_AGENT
        logger.info(f"CodeMinions session {session_id} replaced: resuming -> work on {actor.name}")
        await self._engine.hello(session_id)
        if with_agent:
            await self._engine.deliver(session_id)
        return ReplaceOutcome.REPLACED

    async def _resume(self, session_id: str, binding: CodeMinionsBinding, actor: Actor) -> ReplaceOutcome | None:
        """Resume the actor created from a tag, which starts suspended (requirement 15). None when it runs;
        ``OutcomeUnknown`` leaves the session ``resuming`` with the binding open, as an unknown create does; any other
        failure deletes the actor by uid and fails the session, as a failed policy step does."""
        try:
            await self._port.resume(actor.name)
            return None
        except OutcomeUnknown:
            logger.warning(f"CodeMinions session {session_id} resume of {actor.name} outcome unknown")
            return ReplaceOutcome.UNKNOWN
        except SandboxError as exc:
            logger.warning(f"CodeMinions session {session_id} resume of {actor.name} failed: {type(exc).__name__}")
        deleted = await delete_actor(self._port, session_id, actor.name, actor.uid)
        await asyncio.to_thread(self._fail, session_id, binding, deleted)
        return ReplaceOutcome.FAILED

    def _bind_write(  # noqa: PLR0913  # the session, the new binding and actor, and what the message is
        self, session_id: str, binding: CodeMinionsBinding, actor: Actor, agent: bool
    ) -> _Bound:
        """The guarded bind write, then ``resuming -> work`` (with the binding's ``session.agent`` row when ``agent``),
        in one worker thread. While a Clear of the chat is unsettled (``reset_owed`` is ``reset`` or ``start``) no agent
        message is written: the slot waits for the user's next message, which takes it. Once
        that message started the agent session (phase None) a later replace restarts the agent as usual."""
        session = self._repo.get(session_id)
        bind = BindActor(
            session.version if session else -1, SessionState.RESUMING, binding.id, actor.uid, actor.template
        )
        if session is None or not self._repo.bind_actor(session_id, bind):
            return _Bound.LOST
        current = self._repo.get(session_id)
        cleared = agent and current.reset_owed is not None
        message = None
        if agent and not cleared:
            message = agent_message(binding.id, session.task, current.reset_epoch)
        # A lost-path replace left a recovery snapshot time with no ``recovered_at``; a user wake never does.
        recovery: dict[str, Any] = {}
        if current.recovery_snapshot_time is not None and current.recovered_at is None:
            recovery = {"recovery_snapshot_time": current.recovery_snapshot_time, "recovered_at": utcnow()}
        if not self._repo.transition(
            session_id,
            current.version,
            [SessionState.RESUMING],
            SessionState.WORK,
            message=message,
            stop_reason=None,
            **recovery,
        ):
            logger.info(f"CodeMinions session {session_id} left resuming before its replace reached work")
            return _Bound.LEFT
        return _Bound.WORK_AGENT if message is not None else _Bound.WORK

    def _fail(self, session_id: str, binding: CodeMinionsBinding, end_binding: bool = True) -> None:
        """The guarded ``resuming -> failed``; ``binding`` is ended unless ``end_binding`` is False (its actor is still
        there and the binding is what names it)."""
        current = self._repo.get(session_id)
        if current is None or not self._repo.transition(
            session_id,
            current.version,
            [SessionState.RESUMING],
            SessionState.FAILED,
            failure_reason=FailureReason.SANDBOX_FAILED,
        ):
            logger.info(f"CodeMinions session {session_id} left resuming before its failed replace was recorded")
        else:
            logger.info(f"CodeMinions session {session_id} resuming -> failed")
        if end_binding:
            self._repo.end_binding_by_id(binding.id)
        else:
            logger.warning(f"CodeMinions session {session_id} keeps binding {binding.id}: its actor was not deleted")

    async def _delete_crashed(self, session_id: str, old: _OldActor | None) -> bool:
        """Delete the old actor by uid only when it reads crashed (``NotFound`` counts as deleted). True when the old
        actor is gone afterwards."""
        if old is None:
            return False
        try:
            gone = await self._engine.reads_suspended(session_id, old.name) is None
        except ActorUnsettled:
            gone = False
        return gone and await self._delete(session_id, old)

    async def _delete(self, session_id: str, actor: _OldActor) -> bool:
        """Delete by uid when known; ``NotFound`` counts as deleted. A failure is only logged (False)."""
        return await delete_actor(self._port, session_id, actor.name, actor.uid)
