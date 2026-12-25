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

"""CodeMinions session service: start, get, list, suspend, resume and stop (spec "Admin router", "State machine").

Every state change is a guarded repository update; a lost race is refused (``SessionConflict``), never retried. Port
calls go only through ``runtime.port`` and run after the guarded update that records their step. Get and list read
the database only: they never settle a marker and never call the port.

The service raises the typed errors below, never HTTP exceptions; the router maps them (404/409/422/503). Logs carry
ids, states and error types only, never the task or the configuration.

Admin transitions (suspend, resume, stop) check availability first (503, no state change, no port call), then settle
an expired step of the session (the step deadline; a live one is left alone), then answer 409 when the snapshot
marker is set, the state is outside the allowed set, or the guarded update loses. Suspend and stop from ``work``
only begin a snapshot and message the host; the host's reply drives the ``SnapshotEngine`` backend step
(``checkpoint_done`` -> ``suspended``; ``session_stopped`` -> durable suspend, tag, delete).

Restore admits the session, picks a source row, wins one guarded ``-> resuming`` update and then runs the engine's
one replace path (``replace.Replacer``); a second caller loses that update (409) and makes no create. Continue of
any stopped session (a work stop or a suspend stop) does the same from the continue source chosen at the stop
(``continue_source``; 4g AC7). Fork is out of S0 (AC6).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError

from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.rest_api.models.codeminions import (
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    utcnow,
)
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import STOP_INTENT_RUN_STATES, BindActor, SnapshotStart
from codemie.service.codeminions.channel import answers, tokens
from codemie.configs.codeminions_limits import read_limit_stop_grace_seconds
from codemie.service.codeminions.quota import pending_answers
from codemie.service.codeminions.quota.enforcement import still_exhausted
from codemie.service.codeminions.quota.policy import StopDecision, stop_policy
from codemie.service.codeminions.sessions.agent_load_timeout import agent_load_timeout_s
from codemie.service.codeminions.sessions.refusals import (
    AlreadyStopping,
    ChatHasSession,
    StopRequested,
    refusal,
    step_live,
    stop_requested,
)
from codemie.service.codeminions.channel.errors import InvalidRequest, MessageTooLarge
from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions.channel.outbox import (
    AGENT_KIND,
    ControlMessage,
    text_content,
    wire_stop_reason,
)
from codemie.service.codeminions.sessions.egress import (
    EgressNotConfigured,
    EgressPolicy,
    egress_from_config,
    egress_policy_from_config,
)
from codemie.service.codeminions.sessions.errors import (
    CodeMinionsSessionError,
    CodeMinionsUnavailable,
    InvalidStartSetup,
    SessionConflict,
    SessionNotFound,
    SessionTooLarge,
    SnapshotNotFound,
    message_refusals,
)
from codemie.service.codeminions.channel.reset_marks import ResetStore
from codemie.service.codeminions.sessions.events import append_user_event_in, input_epoch_of, record_user_input_in
from codemie.service.codeminions.sessions.session_inserted import after_insert
from codemie.service.codeminions.sessions.settings_prefixes import check_session_prefixes
from codemie.service.codeminions.sessions.start_setup import validate_start_setup
from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON, USER_MESSAGE, FailureReason, revoked_shape
from codemie.service.codeminions.sessions.wake_policy import allow_wake_or_replace, cleanup_only_scope
from codemie.service.codeminions.sessions.replace import PolicyStep, ReplaceRequest, apply_egress_policy, delete_actor
from codemie.service.codeminions.sessions.snapshots import (
    KIND_CHECKPOINT,
    KIND_STOP,
    LostContext,
    ResumeOutcome,
    SnapshotEngine,
    reread_pending,
    reread_uncertain,
)
from codemie.service.codeminions.sandbox.errors import NotFound, OutcomeUnknown, SandboxError
from codemie.service.codeminions.sandbox.naming import new_name

if TYPE_CHECKING:
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.rest_api.models.codeminions import CodeMinionsBinding
    from codemie.rest_api.security.user import User
    from codemie.service.codeminions.runtime import CodeMinionsRuntime
    from codemie.service.codeminions.sessions.host_channel import HostChannel
    from codemie.service.codeminions.sandbox.port import SandboxPort
    from codemie.service.codeminions.sandbox.values import Actor

__all__ = [
    "CodeMinionsSessionError",
    "CodeMinionsSessionService",
    "CodeMinionsUnavailable",
    "InvalidStartSetup",
    "KIND_START",
    "KIND_STOP",
    "MAX_START_BYTES",
    "STOP_REASON_ADMIN",
    "STOP_REASON_REVOKED",
    "STOP_REASON_USER",
    "SessionConflict",
    "SessionNotFound",
    "SessionTooLarge",
    "SessionView",
    "SnapshotNotFound",
    "StartRequest",
    "require_available",
]

# The E2 message limit (spec v2 §5.2): task plus configuration, as JSON bytes, must fit it.
MAX_START_BYTES = 1024 * 1024
STOP_REASON_ADMIN = "admin"
# The stop of a revoked session, whoever asks for it: a hard stop with no snapshot (``_hard_stop``).
STOP_REASON_REVOKED = "revoked"
_STOPPED_AS_REVOKED = "stopped as revoked"
# The stop the session owner asks for: from the user API, or for a session whose chat was deleted.
STOP_REASON_USER = "user"
_OPERATION_BY_VERB = {"stopped": "stop", "continued": "continue"}
# A user wake is never a recovery: clear what an earlier recovery left so the view reports ``waking``.
_WAKE: dict[str, Any] = {"recovery_snapshot_time": None, "recovered_at": None}

KIND_START = "session.start"


_APPLY_ATTEMPTS = 3
_APPLY_RETRY_DELAY_S = 0.2


@dataclass(frozen=True)
class StartRequest:
    """What ``start`` needs besides the user."""

    task: str
    configuration: dict[str, Any]
    template: str | None = None
    project: str | None = None
    setting_ids: dict[str, list[str]] | None = None
    # Public host group ids by phase, snapshotted on the session; the gateway resolves them on every request.
    public_hosts: dict[str, list[str]] | None = None
    tool_call_policy: str | None = None  # stored as ``approve_for_me`` when None
    assistant_id: str | None = None
    conversation_id: str | None = None
    model: str | None = None
    first_message: str | None = None
    instructions: str | None = None
    plugins: list[dict[str, Any]] | None = None


async def require_available(runtime: CodeMinionsRuntime | None) -> SandboxPort:
    """The runtime's port; ``CodeMinionsUnavailable`` (503) when it is missing or reports itself unavailable."""
    if runtime is None:
        raise CodeMinionsUnavailable("CodeMinions runtime is not configured")
    verdict = await runtime.availability()
    if not verdict.available:
        raise CodeMinionsUnavailable(verdict.reason or "CodeMinions is unavailable")
    return runtime.port


# --- read model -----------------------------------------------------------------------------------------------------


class SessionView(BaseModel):
    """A session as get and list return it, with its latest snapshot's reason and state."""

    id: str
    user_id: str
    task: str
    configuration: dict[str, Any]
    configuration_version: int
    template: str | None
    state: str
    phase: str
    version: int
    created_at: datetime
    updated_at: datetime
    stop_reason: str | None
    snapshot_step: str | None
    continue_until: datetime | None
    actor_name: str | None
    latest_snapshot_reason: str | None
    latest_snapshot_state: str | None
    revoked: bool
    revoked_at: datetime | None
    project: str | None
    setting_ids: dict[str, Any]
    tool_call_policy: str

    @classmethod
    def build(
        cls,
        session: CodeMinionsSession,
        actor_name: str | None,
        snapshot: CodeMinionsSessionSnapshot | None,
    ) -> SessionView:
        """The admin view keeps the raw ``state``, ``revoked`` and ``revoked_at``; only ``stop_reason`` reads as a
        revoked session does in the user view (one shared projection)."""
        revoked = revoked_shape(session)
        return cls(
            id=session.id,
            user_id=session.user_id,
            task=session.task,
            configuration=session.configuration,
            configuration_version=session.configuration_version,
            template=session.template,
            state=session.state,
            phase=session.phase,
            version=session.version,
            created_at=session.created_at,
            updated_at=session.updated_at,
            stop_reason=revoked.stop_reason if revoked else session.stop_reason,
            snapshot_step=session.snapshot_step,
            continue_until=session.continue_until,
            actor_name=actor_name,
            latest_snapshot_reason=snapshot.reason if snapshot else None,
            latest_snapshot_state=snapshot.state if snapshot else None,
            revoked=session.revoked,
            revoked_at=_aware(session.revoked_at),
            project=session.project,
            setting_ids=session.setting_ids,
            tool_call_policy=session.tool_call_policy,
        )


def _aware(moment: datetime | None) -> datetime | None:
    """``revoked_at`` is timezone-aware on PostgreSQL and comes back naive (UTC) on sqlite; answer aware either way."""
    if moment is not None and moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment


def _past_retention(source: CodeMinionsSessionSnapshot, continue_source: CodeMinionsSessionSnapshot | None) -> bool:
    """``source`` is the session's continue source (``continue_source``) and its retention has passed. Any other row,
    stamped by an earlier stop or never stamped (a stop row that turned ``ready`` after its stop), is not retained."""
    if continue_source is None or continue_source.id != source.id or continue_source.retain_until is None:
        return False
    return continue_source.retain_until <= utcnow()


def _start_bytes(task: str, configuration: dict[str, Any]) -> int:
    return len(json.dumps({"task": task, "configuration": configuration}, ensure_ascii=False).encode("utf-8"))


# --- service --------------------------------------------------------------------------------------------------------

CloseReason = Literal["stopped", "revoked"]
# Closes a stopped or revoked session's still-pending approvals (EPMCDME-17376 AR-1); the wiring passes
# `ApprovalService.close_pending` (AR-19), so this module imports nothing of the approvals.
ClosePending = Callable[[str, CloseReason], Awaitable[Any]]


# ClosePending: async without await, signature fixed by the type it implements
async def _no_close(session_id: str, reason: CloseReason) -> None:  # noqa: ARG001  # NOSONAR(S7503)
    return None


class CodeMinionsSessionService:
    """Orchestrates session lifecycle over the guarded repository, the gated sandbox port and the host channel."""

    def __init__(
        self,
        repository: CodeMinionsSessionRepository,
        runtime: CodeMinionsRuntime | None,
        host: HostChannel,
        snapshots: SnapshotEngine | None = None,
        *,
        close_pending: ClosePending | None = None,
    ) -> None:
        self._repo = repository
        self._runtime = runtime
        self._host = host
        self._close_pending = close_pending or _no_close
        if snapshots is None:
            snapshots = SnapshotEngine(repository, runtime, host)
            # Settle of its own engine runs a recorded stop intent here (EPMCDME-17754 F3); a shared engine is told by
            # its owner (``CodeMinionsWiring``).
            snapshots.honour_stops_with(self.honour_stop_intent)
        self._snapshots = snapshots

    # --- reads ------------------------------------------------------------------------------------------------------

    def get(self, session_id: str) -> SessionView:
        return self._view(self._require(session_id))

    def list(
        self,
        user_id: str | None = None,
        conversation_id: str | None = None,
        assistant_id: str | None = None,
        owned_only: bool = False,
    ) -> list[SessionView]:
        """Sessions newest first; ``owned_only`` leaves out those with no assistant (the admin API's)."""
        sessions = self._repo.list(
            user_id=user_id, conversation_id=conversation_id, assistant_id=assistant_id, owned_only=owned_only
        )
        return [self._view(session) for session in sessions]

    # --- start ------------------------------------------------------------------------------------------------------

    async def start(self, user: User, request: StartRequest) -> SessionView:
        """Setup check (AC4) -> size check -> the prefix-conflict check over every phase's settings (a 422 when two
        share a gateway address, before anything is built) -> ``session.start`` payload with its E4 egress, pre-checked
        -> availability -> session and binding (name recorded before create) -> create -> the egress policy step (AC7;
        a failure deletes the actor by uid and fails the start) -> record the actor (guarded on ``starting``) ->
        ``session.start``. The configuration is stored and sent as given."""
        task, configuration = request.task, request.configuration
        validate_start_setup(configuration)
        if _start_bytes(task, configuration) > MAX_START_BYTES:
            raise SessionTooLarge(f"Task plus configuration exceed {MAX_START_BYTES} bytes")
        await asyncio.to_thread(check_session_prefixes, user.id, request.project, request.setting_ids)
        start_payload = self._start_payload(configuration, request.model, request.instructions, request.plugins)
        self._check_agent(task)
        port = await self._available_port()

        name = new_name()
        session = await asyncio.to_thread(self._insert_session, user, request, name)
        await asyncio.to_thread(after_insert, session)
        logger.info(f"CodeMinions session {session.id} starting with actor {name}")
        await self._launch(port, session, name, request.template, start_payload)
        return await asyncio.to_thread(self.get, session.id)

    async def _launch(
        self, port: SandboxPort, session: CodeMinionsSession, name: str, template: str | None, payload: dict[str, Any]
    ) -> None:
        """The fresh-actor path of a ``starting`` session whose open binding records ``name``: create (no snapshot)
        -> the egress policy step (AC7) -> record the actor, guarded on ``starting`` at ``session.version`` ->
        ``session.start``. A failed create or policy step fails the session."""
        try:
            actor = await port.create(name, template)
        except SandboxError as exc:
            # OutcomeUnknown leaves the recorded name (binding stays open) for 2b reconciliation.
            await asyncio.to_thread(self._fail_starting, session)
            cause = "outcome unknown" if isinstance(exc, OutcomeUnknown) else type(exc).__name__
            logger.warning(f"CodeMinions session {session.id} create of {name} failed: {cause}")
            return

        if (step := await apply_egress_policy(port, session.id, actor)) != PolicyStep.APPLIED:
            await asyncio.to_thread(self._fail_policy_step, session, step)
            return

        if not await asyncio.to_thread(self._record_actor, session, actor):
            # A stop during setup won the session first; remove what this start created.
            logger.info(f"CodeMinions session {session.id} was stopped during create; deleting actor {name}")
            await self._delete_actor(session.id, name, actor.uid)
            return

        await self._send(session.id, KIND_START, payload)

    def _insert_session(self, user: User, request: StartRequest, name: str) -> CodeMinionsSession:
        """The session and its binding with the name recorded before create (token sealed), in one worker thread.
        ``project``, ``setting_ids`` and ``tool_call_policy`` come from the request, stored as given and never sent to
        the host. The binding binds the new session's own
        id and has no contract version until its first ``hello``.

        ``first_message`` is stored as ``user.message`` in the same transaction, counter lock first, so it takes an
        ordinal below any event the launch brings in. A second session on one ``conversation_id`` is
        ``ChatHasSession``."""

        def record_first_message(db, session: CodeMinionsSession) -> None:
            CodeMinionsEventRepository().lock_counter_in(db, session.id)
            first = MessageContent.of_text(request.first_message)
            if request.model:  # the model the session starts on, as every later message carries its own
                first = first.with_options({"model": request.model})
            append_user_event_in(db, session.id, USER_MESSAGE, first.stored())

        try:
            return self._insert(user, request, name, None if request.first_message is None else record_first_message)
        except IntegrityError:
            if request.conversation_id is None:
                raise
            raise ChatHasSession(f"Chat {request.conversation_id} already has a session") from None

    def _insert(self, user: User, request: StartRequest, name: str, in_transaction) -> CodeMinionsSession:
        policy = request.tool_call_policy or ToolCallPolicy.APPROVE_FOR_ME.value
        return self._repo.insert_session(
            user_id=user.id,
            task=request.task,
            configuration=request.configuration,
            actor_name=name,
            token_enc=tokens.seal(tokens.new_token()),
            project=request.project,
            setting_ids=request.setting_ids,
            public_hosts=request.public_hosts,
            tool_call_policy=policy,
            assistant_id=request.assistant_id,
            conversation_id=request.conversation_id,
            model=request.model,
            in_transaction=in_transaction,
        )

    def _fail_policy_step(self, session: CodeMinionsSession, step: PolicyStep) -> None:
        """A failed egress policy step: ``FAILED`` means the actor is gone, so its binding is ended and frees the slot;
        ``UNDELETED`` keeps the binding naming the live actor for settle and the reconciler."""
        if step == PolicyStep.FAILED and (binding := self._repo.open_binding(session.id)) is not None:
            self._repo.end_binding_by_id(binding.id)
        self._fail_starting(session)

    def _fail_starting(self, session: CodeMinionsSession) -> None:
        """The guarded ``starting -> failed`` of a failed create or policy step; the binding keeps its name."""
        if not self._repo.transition(
            session.id,
            session.version,
            [SessionState.STARTING],
            SessionState.FAILED,
            failure_reason=FailureReason.SANDBOX_FAILED,
        ):
            logger.info(f"CodeMinions session {session.id} left starting before its failed create was recorded")

    def _record_actor(self, session: CodeMinionsSession, actor: Actor) -> bool:
        """The guarded bind write of the created actor on ``starting``; False when a stop won first."""
        binding = self._repo.binding(session.id)
        return binding is not None and self._repo.bind_actor(
            session.id, BindActor(session.version, SessionState.STARTING, binding.id, actor.uid, actor.template)
        )

    @staticmethod
    def _admit_egress_policy() -> EgressPolicy:
        """The actor's egress policy, built and validated before any row or create (AC8): unset or invalid egress
        settings, or one host and port on both rules, refuse the request (503). Logs the setting names, never values."""
        try:
            return egress_policy_from_config()
        except EgressNotConfigured as exc:
            logger.error(f"CodeMinions request refused: egress policy settings {exc.settings} unset or invalid")
            raise CodeMinionsUnavailable(str(exc)) from None

    def _check_agent(self, task: str) -> None:
        """The ``session.agent`` message the first start sends, checked now so no row is written for a task the
        contract would refuse (422)."""
        try:
            self._host.check(AGENT_KIND, text_content(task))
        except MessageTooLarge:
            raise SessionTooLarge("The session.agent message exceeds the channel message limit") from None
        except InvalidRequest:
            raise InvalidStartSetup("task breaks the session.agent contract") from None

    def _start_payload(
        self,
        configuration: dict[str, Any],
        model: str | None = None,
        instructions: str | None = None,
        plugins: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """The ``session.start`` payload: its E4 ``egress`` (the interceptor's gateway and LLM hosts) plus the stored
        ``repositories``, ``setup``, ``model``, ``instructions`` and ``plugins`` (each only when set and non-blank, the
        model verbatim; the last two top-level, never in the configuration; instructions over ``MAX_START_BYTES`` are
        422), plus ``agent_load_timeout_s`` always (``CODEMINIONS_AGENT_LOAD_TIMEOUT_S``), checked like the send will
        check it, before any row or actor exists: unset egress settings or a payload the contract refuses refuse the
        start (503), an oversized one is 422. Nothing is sent that the pre-write check would drop."""
        self._admit_egress_policy()
        try:
            payload: dict[str, Any] = {"egress": egress_from_config()}
        except EgressNotConfigured as exc:
            logger.error(f"CodeMinions session start refused: egress settings unset {exc.settings}")
            raise CodeMinionsUnavailable(str(exc)) from None
        repositories = configuration.get("repositories")
        if repositories is not None:
            payload["repositories"] = [
                {key: entry[key] for key in ("name", "url", "branch") if entry.get(key) is not None}
                for entry in repositories
            ]
        if configuration.get("setup") is not None:
            payload["setup"] = configuration["setup"]
        payload["agent_load_timeout_s"] = agent_load_timeout_s()
        if configuration.get("files_first") is True:
            payload["hold"] = True  # the host starts no turn until the first input, which waits for the hello's check
        if model:
            payload["model"] = model
        if instructions and instructions.strip():
            if len(instructions.encode("utf-8")) > MAX_START_BYTES:
                raise SessionTooLarge(f"The instructions field exceeds {MAX_START_BYTES} bytes")
            payload["instructions"] = instructions
        if plugins:
            payload["plugins"] = plugins
        try:
            self._host.check(KIND_START, payload)
        except MessageTooLarge:
            if "instructions" in payload and self._fits_without(payload, "instructions"):
                raise SessionTooLarge("The instructions field makes the session.start message too large") from None
            raise SessionTooLarge("The session.start message exceeds the channel message limit") from None
        except InvalidRequest as exc:
            logger.error(f"CodeMinions session start refused: session.start breaks the contract ({exc.detail})")
            raise CodeMinionsUnavailable("CodeMinions session.start is invalid; check the egress settings") from None
        return payload

    def _fits_without(self, payload: dict[str, Any], key: str) -> bool:
        """Whether the ``session.start`` message passes the channel's size check once ``key`` is left out."""
        try:
            self._host.check(KIND_START, {k: v for k, v in payload.items() if k != key})
        except MessageTooLarge:
            return False
        except InvalidRequest:
            return False
        return True

    # --- suspend and resume -----------------------------------------------------------------------------------------

    async def suspend(self, session_id: str) -> SessionView:
        """``work -> suspending`` with a ``suspend`` snapshot begun in the same guarded update, then
        ``session.checkpoint``. The host's ``checkpoint_done`` (or a forced snapshot after a ``busy`` refusal) drives
        the backend step to ``suspended``; a failed snapshot resumes, sends ``hello`` and returns to ``work``
        (``SnapshotEngine.fail_snapshot``). On a provider without memory suspend a ``ready`` suspend tag parks the
        sandbox (deleted, binding kept; ``SnapshotEngine.park_if_snapshotted``) and resume restores from the tag."""
        session = await self._admissible(session_id, (SessionState.WORK,), "suspended")
        session = await self._unless_actor_lost(session, "suspended")
        message = ControlMessage(KIND_CHECKPOINT, {"reason": SnapshotReason.SUSPEND.value})
        await asyncio.to_thread(self._begin_snapshot, session, SnapshotReason.SUSPEND, SessionState.SUSPENDING, message)
        await self._snapshots.deliver(session.id)
        return await asyncio.to_thread(self.get, session.id)

    async def resume(self, session_id: str) -> SessionView:
        """``suspended -> resuming`` -> ``port.resume`` -> ``work`` + ``hello``. A refused resume gives ``failed``; an
        actor that is gone (``NotFound`` or crashed) goes to ``actor_lost``: replace from the newest ready row on the
        current ``resuming`` version, ``failed`` without one. A Stop recorded while it was resuming runs at its end
        (``honour_stop_intent``)."""
        await self._resume(session_id)
        await self.honour_stop_intent(session_id)
        return await asyncio.to_thread(self.get, session_id)

    async def _resume(self, session_id: str) -> SessionView:
        session = await self._admissible(session_id, (SessionState.SUSPENDED,), "resumed")
        if not await asyncio.to_thread(
            self._repo.transition,
            session.id,
            session.version,
            [SessionState.SUSPENDED],
            SessionState.RESUMING,
            **_WAKE,
        ):
            raise SessionConflict(f"Session {session.id} changed while resuming")

        outcome = await self._resume_bound(session.id)
        if outcome == ResumeOutcome.UNKNOWN:
            # Left ``resuming``: settle past the step deadline re-reads the actor and resumes again or fails it.
            logger.warning(f"CodeMinions session {session.id} resume outcome unknown; left resuming for settle")
            return await asyncio.to_thread(self.get, session.id)
        if outcome == ResumeOutcome.GONE:
            await self._snapshots.actor_lost(session.id, LostContext())
            return await asyncio.to_thread(self.get, session.id)
        resumed = outcome == ResumeOutcome.RESUMED
        if await asyncio.to_thread(self._finish_resume, session.id, resumed) and resumed:
            await self._snapshots.hello(session.id)
        return await asyncio.to_thread(self.get, session.id)

    def _finish_resume(self, session_id: str, resumed: bool) -> bool:
        """The guarded ``resuming -> work`` (``failed`` for a refused resume) on the current version."""
        current = self._require(session_id)
        to_state = SessionState.WORK if resumed else SessionState.FAILED
        reason = {} if resumed else {"failure_reason": FailureReason.SANDBOX_FAILED}
        won = self._repo.transition(current.id, current.version, [SessionState.RESUMING], to_state, **reason)
        if won:
            logger.info(f"CodeMinions session {session_id} resuming -> {to_state}")
        return won

    async def _resume_bound(self, session_id: str) -> ResumeOutcome:
        """Resume the bound actor; no binding is ``REFUSED`` (2a: the session fails)."""
        binding = await asyncio.to_thread(self._repo.binding, session_id)
        if binding is None:
            return ResumeOutcome.REFUSED
        return await self._snapshots.resume_actor(session_id, binding.actor_name)

    async def _unless_actor_lost(self, session: CodeMinionsSession, verb: str) -> CodeMinionsSession:
        """Read the open binding's actor of a ``work`` session before its guarded update. ``NotFound`` or crashed runs
        ``actor_lost`` (no ``session.agent`` after its replace) and the session read after it goes on: ``work`` on the
        new sandbox proceeds, any other state (``failed`` without a ready row) is 409. A live, unreadable or
        transitional actor leaves the session as read."""
        binding = await asyncio.to_thread(self._repo.open_binding, session.id)
        if binding is None or not await self._snapshots.reads_gone(session.id, binding.actor_name):
            return session
        await self._snapshots.actor_lost(session.id, LostContext(agent_allowed=False))
        current = await asyncio.to_thread(self._require, session.id)
        if current.state != SessionState.WORK or current.snapshot_in_progress is not None:
            raise SessionConflict(f"Session {session.id} lost its actor and cannot be {verb} from {current.state}")
        return current

    # --- restore and continue ---------------------------------------------------------------------------------------

    async def restore(self, session_id: str) -> SessionView:
        """Replace a lost actor (spec "Restore"): from ``work``, ``suspended`` or ``failed`` in phase ``work`` with no
        marker, only when the bound actor reads ``NotFound`` or crashed (a live one is 409). The source is the newest
        ready row of any reason (``newest_restorable``), after a re-read of ``pending`` rows; never sends
        ``session.start``. With no source (AC9) the session is failed, as lost-actor replace
        does, and the answer is 409. A replace its own settle just finished is returned.
        A ``failed`` session with a ``stop_reason`` (a failed continue) first has its open binding's actor, the failed
        attempt's, deleted by uid and that binding ended; when the delete fails it is 503 with nothing changed (AR3-1).
        An unset or invalid egress policy is 503 before anything is read or changed."""
        self._admit_egress_policy()
        before = await asyncio.to_thread(self._repo.open_binding, session_id)
        session = await self._admissible(
            session_id, (SessionState.WORK, SessionState.SUSPENDED, SessionState.FAILED), "restored"
        )
        if await asyncio.to_thread(self._replaced_by_settle, session, before):
            return await asyncio.to_thread(self.get, session.id)
        if session.phase != SessionPhase.WORK:
            raise SessionConflict(f"Session {session.id} cannot be restored in phase {session.phase}")
        if session.state == SessionState.FAILED and session.stop_reason is not None:
            await self._release_failed_attempt(session)
        await self._require_actor_gone(session)
        source = await self._restore_source(session)
        return await self._replace_from(session, source)

    async def continue_session(
        self,
        session_id: str,
        content: MessageContent | None = None,
        *,
        epoch: int | None = None,
        apply_answers: bool = True,
    ) -> SessionView:
        """Continue a ``stopped`` session before ``continue_until`` by same-session restore from its continue source
        (AC7): work stops and suspend stops take the same path (``_continue_from_stop``), with no ``session.start``.
        Only ``stopped`` is admitted: every other state (``failed`` included) is 409 ``not_stopped``.
        An unset or invalid egress policy is 503 before anything is read or changed. A ``content`` is checked as a
        message is (413/422) before anything changes and, after the continue's own transition (never ``busy``), is
        stored as ``user.message`` with its ``session.message`` outbox row in one transaction; the row waits until
        the new binding is claimed. ``epoch`` is the Clear epoch the content was admitted at (``StaleAfterReset`` when a
        Clear began since; None: read now). Set apply_answers=False to deliver files before replay."""
        self._admit_egress_policy()
        if content is not None and epoch is None:
            epoch = await asyncio.to_thread(input_epoch_of, ResetStore(self._repo.engine), session_id)
        message = None if content is None else ("session.message", content.payload())
        if message is not None:
            with message_refusals():
                self._host.check(*message)
        view = await self._continue(session_id, apply_answers)
        if message is None:
            return view
        with message_refusals():
            await asyncio.to_thread(self._record_content, session_id, content, message, epoch)
        await self._host.deliver(UUID(session_id))
        logger.info(f"CodeMinions session {session_id} continue text recorded")
        return await asyncio.to_thread(self.get, session_id)

    def _record_content(
        self, session_id: str, content: MessageContent, message: tuple[str, dict[str, Any]], epoch: int | None
    ) -> None:
        """The continue content's ``user.message`` and outbox row, in one transaction (``record_user_input_in``)."""
        with get_session(self._repo.engine) as db:
            record_user_input_in(db, self._host, session_id, (USER_MESSAGE, content.stored()), message, epoch=epoch)
            db.commit()

    async def _continue(self, session_id: str, apply_answers: bool = True) -> SessionView:
        """The continue itself: admission, the typed 409/410, the leftover actor, then the restore."""
        session = await self._admissible(session_id, (SessionState.STOPPED,), "continued")
        if (stale := refusal(session, None, "continue")) is not None:
            raise stale
        # A stop that could not confirm its delete before the deadline left the binding open on the live actor
        # (stand fix 1); delete it first, as restore does for a failed continue, or the replace would orphan it.
        await self._release_failed_attempt(session)
        return await self._continue_from_stop(session, apply_answers)

    async def _continue_from_stop(self, session: CodeMinionsSession, apply_answers: bool = True) -> SessionView:
        """From ``stopped`` (inside its window, checked at admission): the continue source chosen at the stop
        (``continue_source``), its ``uncertain`` and ``pending`` rows re-read first unless it is ``ready``. ``ready``
        is restored; still ``pending`` or ``uncertain`` is 409 (its tag may yet exist, so no older row is taken);
        ``failed`` or gone falls back to the newest ready row (``newest_restorable``), and none is 409. Any source must
        be at a contract version this build serves (else 409, nothing changed). The guarded ``stopped -> resuming``
        clears ``continue_until`` and the replace path follows, at the source's contract version."""
        source = await asyncio.to_thread(self._repo.continue_source, session.id)
        if source is None or source.state != SnapshotRowState.READY:
            await reread_uncertain(self._repo, self._runtime.port, session.id)
            await reread_pending(self._repo, self._runtime.port, session.id)
            source = None if source is None else await asyncio.to_thread(self._repo.get_snapshot, source.id)
        if source is not None and source.state in (SnapshotRowState.PENDING, SnapshotRowState.UNCERTAIN):
            raise SessionConflict(f"Session {session.id} continue snapshot is not ready yet")
        if source is None or source.state != SnapshotRowState.READY:
            source = await asyncio.to_thread(self._repo.newest_restorable, session.id)
            if source is None:
                raise SessionConflict(f"Session {session.id} has no ready snapshot to continue from")
        self._require_served_version(session, source)
        view = await self._replace_from(session, source, continue_until=None)
        if apply_answers:
            await self.apply_pending_answers(session.id)
        return view

    async def apply_pending_answers(self, session_id: str) -> None:
        """After the restore: the answers kept while the session was stopped by a limit go to it, each once
        (``pending_answers.apply``: claim and outbox row in one transaction, so a crash retries it). A failed write is
        retried ``_APPLY_ATTEMPTS`` times (each attempt is rolled back whole); when all fail the failure is logged by
        type only (the answer is user content) and raised, so a kept answer is never silently stranded."""
        for attempt in range(1, _APPLY_ATTEMPTS + 1):
            try:
                written = await asyncio.to_thread(self._write_pending_answers, session_id)
                break
            except Exception as exc:  # noqa: BLE001  # logged by type, retried, then surfaced
                logger.warning(
                    f"CodeMinions session {session_id} pending answers not applied "
                    f"(attempt {attempt}/{_APPLY_ATTEMPTS}): {type(exc).__name__}"
                )
                if attempt == _APPLY_ATTEMPTS:
                    raise
                await asyncio.sleep(_APPLY_RETRY_DELAY_S * attempt)
        if written:
            await self._host.deliver(UUID(session_id))

    def _write_pending_answers(self, session_id: str) -> int:
        with get_session(self._repo.engine) as db:
            written = pending_answers.apply(db, self._host, session_id)
            db.commit()
        return written

    def _replaced_by_settle(self, session: CodeMinionsSession, before: CodeMinionsBinding | None) -> bool:
        """True when settling inside admission finished a replace: ``work`` on a bound open binding that is not the one
        bound before (another binding, or the in-flight one that had no uid until settle bound it)."""
        if session.state != SessionState.WORK:
            return False
        after = self._repo.open_binding(session.id)
        if after is None or after.actor_uid is None:
            return False
        return before is None or before.actor_uid is None or after.id != before.id

    async def _release_failed_attempt(self, session: CodeMinionsSession) -> None:
        """Delete the open binding's actor of a failed continue by uid (read from the sandbox service when the binding
        never recorded it; ``NotFound`` counts as deleted), then end that binding. A failed read or delete is 503 with
        nothing changed: the admin's restore is what ends the failed attempt's keep-for-inspection hold. Continue
        uses it too, for the actor a stop left behind on a ``stopped`` session's open binding."""
        binding = await asyncio.to_thread(self._repo.open_binding, session.id)
        if binding is None:
            return
        uid = binding.actor_uid
        try:
            if uid is None:
                uid = (await self._runtime.port.get(binding.actor_name)).uid
        except NotFound:
            uid = None
        except SandboxError as exc:
            raise CodeMinionsUnavailable(f"failed continue actor could not be read: {type(exc).__name__}") from exc
        if not await delete_actor(self._runtime.port, session.id, binding.actor_name, uid):
            raise CodeMinionsUnavailable("failed continue actor could not be deleted")
        await asyncio.to_thread(self._repo.end_binding_by_id, binding.id)
        logger.info(f"CodeMinions session {session.id} restore deleted the failed attempt's actor {binding.actor_name}")

    async def _require_actor_gone(self, session: CodeMinionsSession) -> None:
        """409 unless the open binding's actor reads ``NotFound`` or crashed (no open binding counts as gone)."""
        binding = await asyncio.to_thread(self._repo.open_binding, session.id)
        if binding is None:
            return
        if not await self._snapshots.reads_gone(session.id, binding.actor_name):
            raise SessionConflict(f"Session {session.id} actor is not lost")

    async def _restore_source(self, session: CodeMinionsSession) -> CodeMinionsSessionSnapshot:
        """The newest restorable row after a re-read of ``pending`` rows (AC9; no routing on ``stop_reason``). Any
        source must be at a contract version this build serves (409, nothing changed). The session's continue source
        (``continue_source``: a failed continue's, any reason) is taken only while retained; past retention it is 409
        with nothing changed (AC3). A session back in ``work`` or ``suspended`` has none, so an earlier stop's stamp
        never refuses its restore (AC8). None fails the session (its actor is gone, so it has nothing left to run on)
        and is 409."""
        await reread_pending(self._repo, self._runtime.port, session.id)
        source = await asyncio.to_thread(self._repo.newest_restorable, session.id)
        if source is None:
            await asyncio.to_thread(self._fail_unrestorable, session)
            raise SessionConflict(f"Session {session.id} has no ready snapshot to restore from")
        self._require_served_version(session, source)  # before any write: an unserved version changes nothing
        if _past_retention(source, await asyncio.to_thread(self._repo.continue_source, session.id)):
            # AC3: refused at admission with nothing changed; the session keeps its state.
            raise SessionConflict(f"Session {session.id} stop snapshot is past retention")
        return source

    @staticmethod
    def _require_served_version(session: CodeMinionsSession, source: CodeMinionsSessionSnapshot) -> None:
        """409 when this build does not serve the source row's contract version (nothing is changed)."""
        if not answers.served(source.contract_version):
            raise SessionConflict(
                f"Session {session.id} snapshot {source.id} is at contract version {source.contract_version}, "
                "which this build does not serve"
            )

    def _fail_unrestorable(self, session: CodeMinionsSession) -> None:
        """The guarded ``work|suspended -> failed`` of a restore with no source, on the admitted version (as the
        lost-actor path's failure: the binding is left for the reconciler). A ``failed`` session stays as it is."""
        if session.state == SessionState.FAILED:
            return
        if self._repo.transition(
            session.id,
            session.version,
            [session.state],
            SessionState.FAILED,
            failure_reason=FailureReason.UNRECOVERABLE,
        ):
            logger.info(f"CodeMinions session {session.id} has no source to restore from: {session.state} -> failed")
        else:
            logger.info(f"CodeMinions session {session.id} changed before its unrestorable restore was failed")

    async def _replace_from(
        self, session: CodeMinionsSession, source: CodeMinionsSessionSnapshot, **fields: Any
    ) -> SessionView:
        """The guarded ``-> resuming`` (setting ``fields``; 409 when it loses), then the engine's replace."""
        if not await asyncio.to_thread(
            self._repo.transition,
            session.id,
            session.version,
            [session.state],
            SessionState.RESUMING,
            **_WAKE,
            **fields,
        ):
            raise SessionConflict(f"Session {session.id} changed before its replace began")
        logger.info(f"CodeMinions session {session.id} {session.state} -> resuming (replace from {source.id})")
        outcome = await self._snapshots.replace(session.id, ReplaceRequest(source))
        logger.info(f"CodeMinions session {session.id} replace {outcome}")
        await self.honour_stop_intent(session.id)  # a Stop recorded while it was resuming
        return await asyncio.to_thread(self.get, session.id)

    # --- revoke -----------------------------------------------------------------------------------------------------

    async def revoke(self, session_id: str) -> SessionView:
        """Mark the session revoked, in any state. A flag write guarded on ``revoked = false`` that never bumps
        ``version``; an already revoked session is not written and answers its current view. Its pending approvals
        are closed. From then on a ``stop`` of the session, whoever asks, is the revoke stop (``_hard_stop`` with
        ``revoked``, no snapshot), and a settle gives up its ``resuming`` at once (``Settler.settle``)."""
        await asyncio.to_thread(self._require, session_id)
        await asyncio.to_thread(self._repo.revoke, session_id)
        await self._close_pending_approvals(session_id, "revoked")
        return await asyncio.to_thread(self.get, session_id)

    # --- stop -------------------------------------------------------------------------------------------------------

    async def stop(
        self,
        session_id: str,
        stop_reason: str = STOP_REASON_ADMIN,
        *,
        after_step: bool = False,
        replace_limit: bool = False,
    ) -> SessionView:
        """Dispatch by state: ``starting`` (no snapshot), ``work`` (stop snapshot), ``suspended`` (reuse the suspend
        snapshot, no resume). A revoked session takes the hard stop (no snapshot) from any of those states, with
        ``stop_reason`` ``revoked`` whatever was asked; its ``resuming`` is given up by the settle in admission, live
        ``stopping``/``suspending`` markers are preempted without taking or forcing a snapshot, and a ``stopped``
        revoked session with an open binding deletes its actor inline.
        Other states, a set marker or a lost guarded update answer 409 (``AlreadyStopping`` for a ``stopping``
        session), except a ``starting`` session that settle just failed at the start deadline: that one is already
        ended and returns its view. ``stop_reason`` (``admin``, ``user`` or ``revoked``) is stored on the session.

        ``after_step`` (the chat Stop, EPMCDME-17754 F3; the admin API never sets it) first records ``stop_reason`` as
        the session's stop intent (``request_stop``: in a live state, the first reason holds), before the admission
        settle and any sandbox work. The settle in admission then runs it when no step is live
        (``honour_stop_intent``); with a step live (suspending, resuming, a checkpoint) the answer is the typed
        ``StopRequested`` and the stop runs once the step ends, with the stored reason."""
        before = await asyncio.to_thread(self._repo.get, session_id)
        if after_step:
            await self._record_stop_intent(session_id, before, stop_reason, replace_limit=replace_limit)
        try:
            session = await self._admissible_for_stop(session_id)
        except SessionConflict as exc:
            if await asyncio.to_thread(self._failed_from_starting, before):
                return await asyncio.to_thread(self.get, session_id)
            if after_step and not isinstance(exc, AlreadyStopping):
                await asyncio.to_thread(self._raise_if_requested, session_id)
            raise
        revoked_view = await self._stop_revoked_override(session)
        if revoked_view is not None:
            await self._close_pending_approvals(session_id, "stopped")
            return revoked_view
        # The chat Stop keeps the reason recorded first; the admin stop stores its own, as before.
        reason = (session.stop_requested_reason or stop_reason) if after_step else stop_reason
        view = await self._stop_admitted(session, reason)
        await self._close_pending_approvals(session_id, "stopped")
        return view

    async def _record_stop_intent(
        self,
        session_id: str,
        before: CodeMinionsSession | None,
        stop_reason: str,
        *,
        replace_limit: bool = False,
    ) -> None:
        await self._available_port()  # 503 before the intent is written
        if before is None:
            raise SessionNotFound(f"Session {session_id} not found")
        await asyncio.to_thread(self._repo.request_stop, session_id, stop_reason, replace_limit=replace_limit)

    async def _stop_revoked_override(self, session: CodeMinionsSession) -> SessionView | None:
        if not session.revoked:
            return None
        if session.state == SessionState.STOPPED:
            return await self._delete_stopped_open_binding(session.id)
        if session.state in (SessionState.STOPPING, SessionState.SUSPENDING) or session.step_kind is not None:
            return await self._preempt_revoked_stop(session)
        return None

    async def _admissible_for_stop(self, session_id: str) -> CodeMinionsSession:
        """Admission for ``stop``: allows revoked preemption of live ``stopping``/``suspending`` (or marked ``work``)
        sessions and inline actor deletion of revoked ``stopped`` sessions with an open binding."""
        await self._available_port()
        await asyncio.to_thread(self._require, session_id)
        await self._snapshots.settle(session_id)
        session = await asyncio.to_thread(self._require, session_id)
        if session.revoked:
            if session.state == SessionState.STOPPED:
                binding = await asyncio.to_thread(self._repo.open_binding, session_id)
                if binding is not None:
                    return session
                raise refusal(session, None, "stop")
            if session.state in (SessionState.STOPPING, SessionState.SUSPENDING) or (
                session.state == SessionState.WORK and session.step_kind is not None
            ):
                return session
        if session.step_kind is not None or session.state not in (
            SessionState.STARTING,
            SessionState.WORK,
            SessionState.SUSPENDED,
        ):
            raise refusal(session, None, "stop") or SessionConflict(
                f"Session {session_id} cannot be stopped from {session.state}"
            )
        return session

    def _raise_if_requested(self, session_id: str) -> None:
        """``StopRequested`` when the session holds a stop intent and a step is live: the stop runs at its end."""
        current = self._repo.get(session_id)
        if current is not None and stop_requested(current):
            raise StopRequested(f"Session {session_id} stops when its step ends")

    async def honour_stop_intent(self, session_id: str) -> None:
        """Run the session's recorded stop intent with its stored reason, when no step is live and the session is in
        a state a stop runs from (``STOP_INTENT_RUN_STATES``); otherwise nothing. The stop's first write (into
        ``stopping``, ``stopped`` or ``failed``) clears the intent, so a second caller finds none. A refusal (a lost
        race, a state the stop cannot run from yet) is logged and leaves the intent for the next settle or the
        reconcile pass. Run after every settle (``SnapshotEngine.honour_stops_with``) and at the end of an inline
        resume or replace."""
        session = await asyncio.to_thread(self._repo.get, session_id)
        if session is None or session.stop_requested_reason is None or step_live(session):
            return
        if session.state not in STOP_INTENT_RUN_STATES:
            return
        interrupt = True  # every other reason keeps its interrupt
        if (
            session.state in (SessionState.WORK, SessionState.STARTING, SessionState.SUSPENDED)
            and session.stop_requested_reason == LIMIT_REASON
        ):
            decision = await self._limit_decision(session)
            if decision == StopDecision.WAIT or await self._withdraw_if_restored(session, decision):
                return
            interrupt = decision == StopDecision.STOP_INTERRUPT
        logger.info(f"CodeMinions session {session_id} runs the stop recorded during its step, from {session.state}")
        try:
            await self._stop_admitted(session, session.stop_requested_reason, interrupt=interrupt)
        except CodeMinionsSessionError as exc:
            logger.info(f"CodeMinions session {session_id} recorded stop not run yet: {type(exc).__name__}")
            return
        await self._close_pending_approvals(session_id, "stopped")

    async def _limit_decision(self, session: CodeMinionsSession) -> StopDecision:
        """The ``stop_policy`` verdict for a ``limit`` intent on a WORK session. A null clock is stamped first, so
        the grace counts from first sight; the grace is read once."""
        now = utcnow()
        if session.stop_requested_at is None:
            await asyncio.to_thread(self._repo.stamp_stop_requested_at, session.id, now)
            session = await asyncio.to_thread(self._repo.get, session.id) or session
        quiet = await asyncio.to_thread(self._repo.is_quiet, session.id, now)
        has_fg = False if quiet else await asyncio.to_thread(self._repo.has_foreground_turn, session.id, now)
        grace_s = await asyncio.to_thread(read_limit_stop_grace_seconds)
        return stop_policy(session, now, grace_s, quiet, has_fg)

    async def _withdraw_if_restored(self, session: CodeMinionsSession, decision: StopDecision) -> bool:
        """True after dropping the ``limit`` intent of a session about to be stopped whose cap no longer
        applies: nothing is sent. Every stop is re-checked, a quiet one too: an intent recorded in a transient state
        settles to WORK or SUSPENDED later, when the cap may be lifted."""
        if decision == StopDecision.WAIT:
            return False
        if await asyncio.to_thread(still_exhausted, self._repo, session, utcnow()):
            return False
        await asyncio.to_thread(self._repo.clear_limit_intent, session.id)
        return True

    async def _close_pending_approvals(self, session_id: str, reason: CloseReason) -> None:
        """EPMCDME-17376 AR-1: a stopped or revoked session's pending approvals are closed through the injected hook
        (AR-19); never fails the caller."""
        try:
            await self._close_pending(session_id, reason)
        except Exception as exc:  # noqa: BLE001  # best effort; the approvals' read side closes them too
            logger.warning(f"CodeMinions session approvals not closed: session={session_id} error={type(exc).__name__}")

    def _failed_from_starting(self, before: CodeMinionsSession | None) -> bool:
        """True when the session read ``starting`` before admission and reads ``failed`` after its settle."""
        if before is None or before.state != SessionState.STARTING:
            return False
        current = self._repo.get(before.id)
        return current is not None and current.state == SessionState.FAILED

    async def _stop_admitted(
        self,
        session: CodeMinionsSession,
        stop_reason: str,
        *,
        interrupt: bool = True,
    ) -> SessionView:
        if session.revoked:
            return await self._hard_stop(session, STOP_REASON_REVOKED, _STOPPED_AS_REVOKED)
        if session.state == SessionState.STARTING:
            return await self._hard_stop(session, stop_reason, "stopped during setup")
        if session.state == SessionState.WORK:
            return await self._stop_from_work(session, stop_reason, interrupt=interrupt)
        return await self._stop_suspended(session, stop_reason)

    async def _stop_from_work(
        self,
        session: CodeMinionsSession,
        stop_reason: str,
        *,
        interrupt: bool = True,
    ) -> SessionView:
        """``work -> stopping`` with the pre-stop snapshot: a ``stop`` marker carrying ``session.interrupt`` then
        ``session.checkpoint`` (marker ``host``). ``interrupt`` follows the ``stop_policy`` decision: False for a
        ``limit`` stop of a quiet session (nothing runs), True after the grace and for every other reason. Then
        re-read pending rows. Its ``checkpoint_done`` drives durable suspend -> tag -> resume, then
        the ``session.stop`` step (no marker, no row) whose ``session_stopped`` drives
        the delete -> ``stopped`` (``SnapshotEngine``). The session reads ``stopping`` throughout. A lost actor is
        replaced first (``_unless_actor_lost``) when wake/replace is permitted; otherwise it is stopped directly."""
        if allow_wake_or_replace():
            session = await self._unless_actor_lost(session, "stopped")
        else:
            binding = await asyncio.to_thread(self._repo.open_binding, session.id)
            if binding is not None and await self._snapshots.reads_gone(session.id, binding.actor_name):
                won = await asyncio.to_thread(
                    self._repo.transition,
                    session.id,
                    session.version,
                    [SessionState.WORK],
                    SessionState.STOPPING,
                    stop_reason=stop_reason,
                )
                if not won:
                    raise SessionConflict(f"Session {session.id} changed while stopping")
                await reread_pending(self._repo, self._runtime.port, session.id)
                return await self._delete_and_stop(session.id, "stopped with lost actor")
        bg_stop_reason = wire_stop_reason(stop_reason)
        snapshot_id = await asyncio.to_thread(
            self._begin_snapshot,
            session,
            SnapshotReason.STOP,
            SessionState.STOPPING,
            ControlMessage(
                KIND_CHECKPOINT,
                {
                    "reason": SnapshotReason.STOP.value,
                    "stop_background": True,
                    "stop_reason": bg_stop_reason,
                },
            ),
            interrupt=interrupt,
            stop_background=True,
            stop_reason=stop_reason,
        )
        await self._snapshots.deliver(session.id)
        await reread_pending(self._repo, self._runtime.port, session.id, exclude_id=snapshot_id)
        return await asyncio.to_thread(self.get, session.id)

    async def _stop_suspended(self, session: CodeMinionsSession, stop_reason: str) -> SessionView:
        """``suspended -> stopping`` rewriting the latest suspend row's reason to ``stop``, re-read pending rows,
        then delete the sandbox without a resume -> ``stopped``. A failed delete leaves ``stopping`` for settle."""
        await asyncio.to_thread(self._begin_stop_suspended, session, stop_reason)
        await reread_pending(self._repo, self._runtime.port, session.id)
        return await self._delete_and_stop(session.id, "stopped from suspended")

    def _begin_stop_suspended(self, session: CodeMinionsSession, stop_reason: str) -> None:
        """``suspended -> stopping`` rewriting the latest suspend row's reason; 409 without a row or when it loses."""
        row = self._repo.latest_snapshot(session.id, reason=SnapshotReason.SUSPEND)
        if row is None:
            raise SessionConflict(f"Session {session.id} has no suspend snapshot to reuse")
        if not self._repo.stop_suspended(session.id, session.version, row.id, stop_reason=stop_reason):
            raise SessionConflict(f"Session {session.id} changed while stopping")

    async def _hard_stop(self, session: CodeMinionsSession, stop_reason: str, how: str) -> SessionView:
        """``<current state> -> stopping`` (guarded on the state and version read), re-read pending rows,
        ``session.stop``, delete, ``-> stopped``. No snapshot and no lost-actor replace: the stop during setup and the
        revoke stop of a ``starting``, ``work`` or ``suspended`` session."""
        won = await asyncio.to_thread(
            self._repo.transition,
            session.id,
            session.version,
            [SessionState(session.state)],
            SessionState.STOPPING,
            stop_reason=stop_reason,
        )
        if not won:
            raise SessionConflict(f"Session {session.id} changed while stopping")

        await reread_pending(self._repo, self._runtime.port, session.id)
        if allow_wake_or_replace():
            # No marker and the sandbox is deleted next: a best-effort direct send that writes no outbox row.
            await self._send_unrecorded(session.id, KIND_STOP, {})
        return await self._delete_and_stop(session.id, how)

    async def _preempt_revoked_stop(self, session: CodeMinionsSession) -> SessionView:
        """Preempt a live ``stopping``/``suspending`` (or marked ``work``) step on a revoked session without taking
        or forcing a snapshot: clear the marker, delete the actor and move to ``stopped``."""
        step = await asyncio.to_thread(self._snapshots.step_of, session)
        if session.state == SessionState.STOPPING:
            if step is not None:
                row_state = SnapshotRowState.DELETED if step.kind == KIND_STOP else SnapshotRowState.FAILED
                await asyncio.to_thread(
                    self._snapshots.end_step, session.id, step, row_state, None, SessionState.STOPPING
                )
            return await self._delete_and_stop(session.id, _STOPPED_AS_REVOKED)
        if session.state == SessionState.SUSPENDING:
            if step is not None:
                await asyncio.to_thread(
                    self._snapshots.end_step, session.id, step, SnapshotRowState.FAILED, None, SessionState.SUSPENDED
                )
            return await self._finish_preempted_revoked_stop(session.id)
        if step is not None:
            await asyncio.to_thread(
                self._snapshots.end_step, session.id, step, SnapshotRowState.FAILED, None, session.state
            )
        return await self._finish_preempted_revoked_stop(session.id)

    async def _finish_preempted_revoked_stop(self, session_id: str) -> SessionView:
        from codemie.service.codeminions.sessions.states import allowed

        current = await asyncio.to_thread(self._require, session_id)
        if current.state == SessionState.STOPPED:
            return await self._delete_stopped_open_binding(current.id)
        if current.state == SessionState.STOPPING:
            return await self._delete_and_stop(current.id, _STOPPED_AS_REVOKED)
        if not allowed(SessionState(current.state), SessionState.STOPPING):
            raise SessionConflict(f"Session {current.id} moved to {current.state} while revoking")
        return await self._hard_stop(current, STOP_REASON_REVOKED, _STOPPED_AS_REVOKED)

    async def settle_for_admin_stop(self, session_id: str, *, allow_wake: bool = True) -> None:
        """Public admin facade: verify provider availability and settle a live stopping session."""
        await self._available_port()
        if allow_wake:
            await self._snapshots.settle(session_id)
        else:
            with cleanup_only_scope():
                await self._snapshots.settle(session_id)

    async def retry_actor_delete(self, session_id: str, *, state: str) -> None:
        """Public admin facade: retry actor deletion on unmarked stopping or terminal+open-binding sessions."""
        await self._available_port()
        if state == SessionState.STOPPING.value:
            await self._delete_and_stop(session_id, "stopped by admin")
        else:
            await self._delete_stopped_open_binding(session_id)

    async def stop_for_admin(
        self,
        session_id: str,
        *,
        stop_reason: str = STOP_REASON_ADMIN,
        after_step: bool = False,
        allow_wake: bool = True,
        replace_limit: bool = False,
    ) -> SessionView:
        """Public admin facade: stop a session, optionally suppressing wake/replace."""
        if allow_wake:
            return await self.stop(
                session_id,
                stop_reason=stop_reason,
                after_step=after_step,
                replace_limit=replace_limit,
            )
        with cleanup_only_scope():
            return await self.stop(
                session_id,
                stop_reason=stop_reason,
                after_step=after_step,
                replace_limit=replace_limit,
            )

    async def _delete_stopped_open_binding(self, session_id: str) -> SessionView:
        """Delete the leftover actor of a ``stopped`` session with an open binding and end that binding inline."""
        binding = await asyncio.to_thread(self._repo.open_binding, session_id)
        if binding is not None and await self._delete_actor(session_id, binding.actor_name, binding.actor_uid):
            await asyncio.to_thread(self._repo.end_binding_by_id, binding.id)
        return await asyncio.to_thread(self.get, session_id)

    async def _delete_and_stop(self, session_id: str, how: str) -> SessionView:
        """Delete the bound actor (``NotFound`` counts as deleted), re-read the ``uncertain`` and ``pending`` rows so
        the ``-> stopped`` write chooses the continue source from fresh states (``reread_before_stopped``), then
        ``stopping -> stopped`` and end the binding. A failed delete leaves ``stopping``; the step deadline settles it
        (delete -> stopped)."""
        binding = await asyncio.to_thread(self._repo.binding, session_id)
        if binding is not None and not await self._delete_actor(session_id, binding.actor_name, binding.actor_uid):
            return await asyncio.to_thread(self.get, session_id)

        await self._snapshots.reread_before_stopped(session_id)
        await asyncio.to_thread(self._end_stopped, session_id, binding, how)
        return await asyncio.to_thread(self.get, session_id)

    def _end_stopped(self, session_id: str, binding: CodeMinionsBinding | None, how: str) -> None:
        """The guarded ``stopping -> stopped`` on the current version; the winner ends ``binding`` (the deleted
        actor's) only: the session is continuable once ``stopped`` commits, so a continue may already have opened the
        next binding."""
        current = self._require(session_id)
        if self._repo.transition(current.id, current.version, [SessionState.STOPPING], SessionState.STOPPED):
            if binding is not None:
                self._repo.end_binding_by_id(binding.id)
            logger.info(f"CodeMinions session {session_id} {how}")

    # --- helpers ----------------------------------------------------------------------------------------------------

    async def _admissible(self, session_id: str, states: tuple[SessionState, ...], verb: str) -> CodeMinionsSession:
        """Availability (503, before any state change), then 404, then settle an expired step (``settle.Settler``),
        then 409 on a live step (with or without a marker) or a disallowed state, judged on the state settling left."""
        await self._available_port()
        await asyncio.to_thread(self._require, session_id)
        await self._snapshots.settle(session_id)
        session = await asyncio.to_thread(self._require, session_id)
        operation = _OPERATION_BY_VERB.get(verb, verb)
        if session.step_kind is not None or session.state not in states:
            raise refusal(session, None, operation) or SessionConflict(
                f"Session {session_id} cannot be {verb} from {session.state}"
            )
        return session

    def _begin_snapshot(
        self,
        session: CodeMinionsSession,
        reason: SnapshotReason,
        to_state: SessionState,
        message: ControlMessage,
        interrupt: bool = False,
        stop_background: bool = False,
        **fields: Any,
    ) -> str:
        """Begin a snapshot moving the session to ``to_state`` (and setting ``fields``) in the same guarded update,
        which also writes the snapshot's own control row (``message``), preceded by a ``session.interrupt`` row when
        ``interrupt`` (the stop of a ``work`` session only); 409 when it loses."""
        try:
            snapshot_id = self._repo.begin_snapshot(
                session.id,
                session.version,
                reason,
                new_name(),
                SnapshotStart(to_state=to_state, template_name=session.template),
                message=message,
                interrupt=interrupt,
                stop_background=stop_background,
                **fields,
            )
        except ValueError:
            # The session left its state between the read and the update (the edge is no longer allowed).
            snapshot_id = None
        if snapshot_id is None:
            raise SessionConflict(f"Session {session.id} changed before its {reason} snapshot began")
        logger.info(f"CodeMinions session {session.id} {session.state} -> {to_state} ({reason} snapshot {snapshot_id})")
        return snapshot_id

    async def _available_port(self) -> SandboxPort:
        return await require_available(self._runtime)

    async def _delete_actor(self, session_id: str, name: str, uid: str | None) -> bool:
        """Delete the session's actor (by uid when recorded); ``NotFound`` counts as deleted. False on failure."""
        try:
            await self._runtime.port.delete(name, uid=uid)
        except NotFound:
            return True
        except SandboxError as exc:
            logger.warning(f"CodeMinions session {session_id} delete of {name} failed: {type(exc).__name__}")
            return False
        return True

    async def _send(self, session_id: str, kind: str, payload: dict[str, Any]) -> None:
        """Write a row with no snapshot and deliver it (``HostChannel.send``); a failure is logged only."""
        try:
            await self._host.send(UUID(session_id), kind, payload)
        except Exception as exc:
            logger.warning(f"CodeMinions session {session_id} host message {kind} failed: {type(exc).__name__}")

    async def _send_unrecorded(self, session_id: str, kind: str, payload: dict[str, Any]) -> None:
        """Best-effort direct send, no row; a failure is logged only."""
        try:
            await self._host.send_unrecorded(UUID(session_id), kind, payload)
        except Exception as exc:
            logger.warning(f"CodeMinions session {session_id} host message {kind} failed: {type(exc).__name__}")

    def _require(self, session_id: str) -> CodeMinionsSession:
        session = self._repo.get(session_id)
        if session is None:
            raise SessionNotFound(f"Session {session_id} not found")
        return session

    def _view(self, session: CodeMinionsSession) -> SessionView:
        binding = self._repo.binding(session.id)
        return SessionView.build(
            session,
            binding.actor_name if binding else None,
            self._repo.latest_snapshot(session.id),
        )
