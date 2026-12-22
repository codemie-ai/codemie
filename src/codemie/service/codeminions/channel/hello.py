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

"""The owner's ``hello``: the poll-loop rule, the reclaim from a snapshot and the Host-moved procedure.

Spec "Poll loop", "hello and tokens" and "Host moved" (AC8, AC9). Only the session's owner runs these. ``hello``
always comes before ``open_generation``, and the new generation's stream is the one the ``hello`` answer names
(3a PN-3). After a host restart the rows the host lost (after the restored checkpoint, by (generation, seq)) go back
to ``pending`` with their ids, and answers, approvals and interrupts turn ``lost`` (``requeue_after``). The Host-moved
``hello`` ignores the poll-loop rule: the restarted host holds no fence, and the marker's own row is resent.

Database work runs in a worker thread. Logs carry ids, states, seqs and error type names, never a token.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import Engine
from sqlmodel import Session, select

from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_lease_repository import CodeMinionsLeaseRepository, LeaseRow, current_owner
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    OutboxState,
    SessionState,
    SnapshotStep,
)
from codemie.service.codeminions.sessions.user_kinds import FailureReason
from codemie.service.codeminions.channel import fence, files_contract, pending_reset, tokens
from codemie.service.codeminions.channel.client import UNKNOWN_LEASE_EPOCH, ChannelClient, HelloAnswer
from codemie.service.codeminions.channel.errors import (
    ChannelError,
    ChannelUnauthorized,
    ContractNotServed,
    HostMoved,
    SeqAhead,
    SeqGap,
    StaleLease,
    StreamMismatch,
    log_reason,
)
from codemie.service.codeminions.channel.identity import AddressOf, CallIdentity, call_identity
from codemie.service.codeminions.sessions.states import allowed
from codemie.service.monitoring.base_monitoring_service import BaseMonitoringService

_HELLO_STATES = frozenset({SessionState.STARTING, SessionState.WORK})
_ENDED_STATES = frozenset({SessionState.STOPPED, SessionState.FAILED})
_OWN_ROW_ANSWERED = frozenset({OutboxState.ACCEPTED, OutboxState.COVERED})
_MAX_ROUNDS = 4  # hello rounds of one reaction before it is held for the next cycle (a host that keeps moving)
_MAX_AHEAD = 2  # consecutive seq_ahead answers to hello that fail the session (the host is ahead of storage)
_FAIL_TRIES = 3  # guarded transitions to failed, each on a fresh read of the session
STALE_LEASE_IMPOSSIBLE_METRIC = "codeminions_stale_lease_impossible"


class HelloOutcome(StrEnum):
    SKIPPED = "skipped"  # no hello due, the poll-loop rule forbids it, or no open binding / ended session
    CLAIMED = "claimed"  # hello answered; the current generation goes on
    OPENED = "opened"  # hello answered and a new generation opened (first hello, reclaim or Host moved)
    HELD = "held"  # a failure to retry later; hello stays due
    FAILED = "failed"  # the session was moved to failed (401 to hello, a second seq_ahead in a row, a retired version,
    # an impossible stale_lease)
    LOST = "lost"  # 409 stale_lease the lease row confirms: this pod lost the lease; its poll task stops quietly


def stale_lease_impossible(row: LeaseRow | None, owner_id: str | None, sent: int | None, host: int) -> bool:
    """Whether a ``409 stale_lease`` (the host accepted ``host``, the request carried ``sent``) is impossible by the
    lease row, the user decision "Failure with alarm". Pure.

    Confirmed (False): the row is gone or another owner holds it (this pod lost the lease), or it holds this pod at an
    epoch above the one sent and below the host's (this pod's view was behind its own re-claim). Impossible (True): the
    row still holds this pod at an epoch at or above the host's ``lease_epoch`` (the host should have taken it), or at
    the very epoch sent while the host has seen a higher one (the session's epoch went back, which the lease rule
    forbids: ``codeminions_lease_repository``, epoch rule).
    """
    if row is None or owner_id is None or row.owner_id != owner_id:
        return False
    return row.epoch >= host or (sent is not None and row.epoch <= sent)


def may_hello(session: Any, binding: Any, own_row: Any) -> bool:
    """The poll-loop rule: may the owner send ``hello`` now? Pure: reads only its arguments.

    Without a step: only in ``starting``/``work``. Under a step: only in step ``host`` while the step's own
    control row (``own_row``, None when absent) is not yet ``accepted`` or ``covered``, so the ``hello`` lifts only an
    earlier fence, never the snapshot's own. This is also the post-resume ``hello`` of a work stop: the ``session.stop``
    step's control row is still ``pending``, so the ``hello`` lifts the pre-stop checkpoint's fence and the row is
    delivered after it. Never without a binding holding a token.
    """
    if binding is None or binding.token_enc is None:
        return False
    if session.step_kind is None:
        return session.state in _HELLO_STATES
    if session.snapshot_step != SnapshotStep.HOST:
        return False
    return own_row is None or own_row.state not in _OWN_ROW_ANSWERED


@dataclass(frozen=True)
class _Context:
    """Plain values read in one pass: the session, its open binding (``call``: whom to call, at which version) and
    its channel position."""

    session_id: str
    state: str
    binding_id: str
    call: CallIdentity
    generation: int  # 0: no position yet
    stored_seq: int
    due: bool  # an unclaimed binding or a hello_due flag
    allowed: bool  # may_hello
    reclaim: dict[str, str] | None = field(default=None, repr=False)  # first hello on a binding made from a snapshot
    source_checkpoint: tuple[int, int] | None = None

    @property
    def stream(self) -> str | None:
        return self.call.stream


@dataclass(frozen=True)
class _Unserved:
    """A session whose open binding is at a contract version this build does not serve (``error``)."""

    session_id: str
    state: str
    binding_id: str
    error: ContractNotServed


@dataclass(frozen=True)
class _Restart:
    """The ``hello`` that follows a host restart and where the new generation starts."""

    stream: str | None  # sent with the hello; None on a changed stream (nothing to compare with yet)
    after_seq: int  # the hello's after_seq and the new generation's start seq
    upto_seq: int | None  # restored checkpoint: newest at or below this seq of the current generation (None: newest)
    requeue: bool = True


class HelloRunner:
    """Runs a session's ``hello`` and Host-moved procedure for its owner; one instance per owner process."""

    def __init__(  # noqa: PLR0913  # collaborators injected explicitly
        self,
        client: ChannelClient,
        address_of: AddressOf,
        sessions: CodeMinionsSessionRepository,
        events: CodeMinionsEventRepository,
        *,
        engine: Engine | None = None,
        leases: CodeMinionsLeaseRepository | None = None,
    ) -> None:
        # engine None means the application engine (``get_session`` default); tests pass their own.
        self._client = client
        self._address_of = address_of
        self._sessions = sessions
        self._events = events
        self._engine = engine
        self._leases = leases or CodeMinionsLeaseRepository(engine)

    async def run_hello(self, session_id: UUID | str, *, takeover: bool = False) -> HelloOutcome:
        """Send a due ``hello`` (also on ``takeover`` or an unclaimed binding) when the poll-loop rule allows it.

        The first ``hello`` on a binding made from a snapshot re-claims the channel from the snapshot's claimed token
        on the new actor's fresh host and opens a generation at seq 0. A first ``hello`` with no position opens
        generation 1 at 0.

        A binding at a contract version this build does not serve is classified here (spec "A stored version this build
        does not serve"), before any ``hello`` or reclaim: a newer version (a newer build wrote it) is held with the
        session untouched, a retired one (no build serves it) fails the session. The rule itself is
        ``answers.served``, which the session service's continue and restore admission also apply, as a 409.
        """
        ctx = await asyncio.to_thread(self._load, str(session_id))
        if isinstance(ctx, _Unserved):
            return await self._unserved(ctx)
        if ctx is None or not (takeover or ctx.due) or not ctx.allowed:
            return HelloOutcome.SKIPPED
        if ctx.reclaim is not None:
            return await self._reclaim(ctx)
        return await self._hello(ctx, rounds=0, ahead=0)

    async def on_host_moved(self, session_id: UUID | str, error: ChannelError) -> HelloOutcome:
        """React to ``HostMoved`` (or ``StreamMismatch``/``SeqAhead``) from a send, an events poll or an ack.

        Runs whatever the poll-loop rule says: the restarted host holds no fence.
        """
        ctx = await asyncio.to_thread(self._load, str(session_id))
        if ctx is None or isinstance(ctx, _Unserved) or ctx.state in _ENDED_STATES:
            return HelloOutcome.SKIPPED  # an unserved version is classified by the next cycle's run_hello
        return await self._react(ctx, error, rounds=0, ahead=0)

    async def on_stale_lease(self, session_id: UUID | str, error: StaleLease) -> HelloOutcome:
        """React to ``409 stale_lease`` from a ``hello`` or a send, by the lease row (``stale_lease_impossible``).

        Confirmed: ``LOST``, logged at info; nothing is retried, no Host-moved procedure runs, the session is not
        failed and its pending rows wait for the owner that holds the lease (the caller stops the poll task).
        Impossible: an alarm (an error log with the session and the epochs, and ``STALE_LEASE_IMPOSSIBLE_METRIC``),
        then the session fails (``FAILED``), never a silent back-off.
        """
        sid = str(session_id)
        owner = current_owner()
        owner_id = owner.owner_id if owner is not None and owner.session_id == sid else None
        row = await asyncio.to_thread(self._leases.row, sid)
        if not stale_lease_impossible(row, owner_id, error.sent_epoch, error.lease_epoch):
            logger.info(
                f"CodeMinions lease lost to the host's newer epoch, backing off: session={sid} "
                f"sent_epoch={error.sent_epoch} host_epoch={error.lease_epoch}"
            )
            return HelloOutcome.LOST
        logger.error(
            f"CodeMinions impossible stale_lease, failing the session: session={sid} owner={owner_id} "
            f"lease_epoch={row.epoch if row else None} sent_epoch={error.sent_epoch} host_epoch={error.lease_epoch}"
        )
        BaseMonitoringService.send_count_metric(
            STALE_LEASE_IMPOSSIBLE_METRIC,
            description="A host refused the owner's lease epoch while the lease row still holds that owner",
            attributes={"session": sid},
        )
        await asyncio.to_thread(self._fail_sync, sid)
        return HelloOutcome.FAILED

    # --- procedure --------------------------------------------------------------------------------------------------

    async def _hello(self, ctx: _Context, rounds: int, ahead: int) -> HelloOutcome:
        """``hello(after_seq=stored_seq)`` on the recorded stream, then branch on the answer."""
        try:
            answer = await self._call(ctx, ctx.stream, ctx.stored_seq)
        except ChannelError as error:
            return await self._react(ctx, error, rounds, _ahead_count(error, ahead))
        if ctx.generation == 0:
            return await self._open(ctx, answer, _Restart(stream=None, after_seq=0, upto_seq=None, requeue=False))
        await asyncio.to_thread(
            self._sessions.record_hello,
            ctx.binding_id,
            answer.version,
            supports_files=files_contract.supports_files(answer),
            start_id=answer.start_id,
            reset_epoch=answer.reset_epoch,
        )
        return HelloOutcome.CLAIMED

    async def _react(self, ctx: _Context, error: ChannelError, rounds: int, ahead: int) -> HelloOutcome:  # noqa: PLR0911  # one early return per distinct outcome
        if isinstance(error, StaleLease):
            return await self.on_stale_lease(ctx.session_id, error)
        if isinstance(error, ChannelUnauthorized) or ahead >= _MAX_AHEAD:
            return await self._fail(ctx, error)
        if rounds >= _MAX_ROUNDS:
            return await self._hold(ctx, error)
        cause = error.cause if isinstance(error, HostMoved) else error
        if isinstance(cause, ChannelUnauthorized):  # a 401 to a send: hello at stored_seq and branch on its answer
            return await self._hello(ctx, rounds + 1, ahead)
        restart = _restart_for(ctx, error)
        if restart is None:
            return await self._hold(ctx, error)
        try:
            answer = await self._call(ctx, restart.stream, restart.after_seq)
        except ChannelError as again:
            return await self._react(ctx, again, rounds + 1, _ahead_count(again, ahead))
        return await self._open(ctx, answer, restart)

    async def _reclaim(self, ctx: _Context) -> HelloOutcome:
        """The first ``hello`` on a binding made from a snapshot (restore, replace, continue of a suspend stop). Every
        new actor is a fresh host (runtime rule D4: new stream, empty event log, seq and epoch 0), so the ``hello``
        carries no stream and ``after_seq`` 0, never the restored checkpoint's seq, and the new generation opens at 0.
        The rows requeued are those after the RESTORED snapshot's checkpoint, which the restored sandbox does not hold;
        a source with no checkpoint gives no position to requeue after and requeues nothing (the newest stored
        checkpoint may lie after the snapshot, so it is no stand-in). A forced snapshot (a stop or pause checkpoint the
        host refused ``busy`` or never answered, 4g D3) is such a source: a restore or continue from it re-claims the
        channel with no position and requeues no rows; its ``accepted`` rows turn ``lost`` instead, in the transaction
        that opens the generation, since the fresh host holds none of them (so the pairing closes their inputs)."""
        try:
            answer = await self._call(ctx, None, 0)
        except ChannelError as error:
            if isinstance(error, StaleLease):
                return await self.on_stale_lease(ctx.session_id, error)
            if isinstance(error, ChannelUnauthorized):
                return await self._fail(ctx, error)
            return await self._hold(ctx, error)
        restart = _Restart(stream=None, after_seq=0, upto_seq=None, requeue=ctx.source_checkpoint is not None)
        return await self._open(ctx, answer, restart, restored=ctx.source_checkpoint)

    async def _call(self, ctx: _Context, stream: str | None, after_seq: int) -> HelloAnswer:
        """The ``hello`` request. An answer (or a router error) that lands after the owner's fence deadline raises
        ``OwnershipLapsed`` instead, so a lapsed poll task writes nothing on it (AC7)."""
        try:
            call = ctx.call
            answer = await self._client.hello(
                call.address,
                call.token,
                call.wire_session_id,
                stream,
                after_seq,
                reclaim=ctx.reclaim,
                version=call.contract_version,
                lease_epoch=call.lease_epoch or UNKNOWN_LEASE_EPOCH,
            )
        except ChannelError:
            fence.check()
            raise
        fence.check()
        return answer

    async def _open(
        self,
        ctx: _Context,
        answer: HelloAnswer,
        restart: _Restart,
        restored: tuple[int, int] | None = None,
    ) -> HelloOutcome:
        await asyncio.to_thread(self._open_sync, ctx, answer, restart, restored)
        return HelloOutcome.OPENED

    async def _unserved(self, ctx: _Unserved) -> HelloOutcome:
        if ctx.state in _ENDED_STATES:
            return HelloOutcome.SKIPPED
        if ctx.error.newer:  # never failed here: a newer build serves it
            return await self._hold(ctx, ctx.error)
        return await self._fail(ctx, ctx.error)

    async def _hold(self, ctx: _Context | _Unserved, error: ChannelError) -> HelloOutcome:
        logger.warning(
            f"CodeMinions hello held: session={ctx.session_id} binding={ctx.binding_id} error={type(error).__name__} "
            f"reason={log_reason(error)}"
        )
        await asyncio.to_thread(self._sessions.mark_hello_due, ctx.binding_id)
        return HelloOutcome.HELD

    async def _fail(self, ctx: _Context | _Unserved, error: ChannelError) -> HelloOutcome:
        logger.error(f"CodeMinions hello failed the session: session={ctx.session_id} error={type(error).__name__}")
        await asyncio.to_thread(self._fail_sync, ctx.session_id)
        return HelloOutcome.FAILED

    # --- database (worker thread) -----------------------------------------------------------------------------------

    def _load(self, sid: str) -> _Context | _Unserved | None:
        session = self._sessions.get(sid)
        binding = self._sessions.open_binding(sid)
        if session is None or binding is None or binding.token_enc is None:
            return None
        position = self._events.position(sid)
        epoch = self._leases.sending_epoch(sid)
        if epoch is None:  # this poll task's owner dropped the lease: nothing may be sent
            raise fence.OwnershipLapsed("ownership lapsed: lease dropped")
        try:
            call = call_identity(binding, position, self._address_of, lease_epoch=epoch)
        except ContractNotServed as error:
            return _Unserved(session_id=sid, state=session.state, binding_id=binding.id, error=error)
        reclaim, checkpoint = self._reclaim_of(binding)
        return _Context(
            session_id=sid,
            state=session.state,
            binding_id=binding.id,
            call=call,
            generation=0 if position is None else position.generation,
            stored_seq=0 if position is None else position.stored_seq,
            due=binding.claimed_at is None or binding.hello_due,
            allowed=may_hello(session, binding, self._own_row(session)),
            reclaim=reclaim,
            source_checkpoint=checkpoint,
        )

    def _reclaim_of(self, binding: CodeMinionsBinding) -> tuple[dict[str, str] | None, tuple[int, int] | None]:
        """The reclaim pair and checkpoint of an unclaimed binding made from a snapshot; (None, None) otherwise."""
        if binding.claimed_at is not None or binding.source_snapshot_id is None:
            return None, None
        source = self._sessions.get_snapshot(binding.source_snapshot_id)
        if source is None or source.claimed_token_enc is None:
            logger.warning(
                f"CodeMinions reclaim source missing: binding={binding.id} snapshot={binding.source_snapshot_id}"
            )
            return None, None
        pair = {"current": tokens.open_token(source.claimed_token_enc), "new": tokens.open_token(binding.token_enc)}
        checkpoint = None
        if source.checkpoint_generation is not None and source.checkpoint_seq is not None:
            checkpoint = (source.checkpoint_generation, source.checkpoint_seq)
        return pair, checkpoint

    def _own_row(self, session: CodeMinionsSession) -> CodeMinionsOutboxMessage | None:
        if session.step_message_id is None:
            return None
        # The step names its own control row: after a busy refusal the newest checkpoint attempt, for a stop step its
        # session.stop message.
        statement = select(CodeMinionsOutboxMessage).where(
            CodeMinionsOutboxMessage.session_id == session.id,
            CodeMinionsOutboxMessage.message_id == session.step_message_id,
        )
        with get_session(self._engine) as db:
            return db.exec(statement).first()

    def _open_sync(
        self, ctx: _Context, answer: HelloAnswer, restart: _Restart, restored: tuple[int, int] | None
    ) -> None:
        """Open the new generation and, after a host restart, requeue what the host lost, in one transaction: a crash
        between the two would leave the generation open with the lost rows still ``accepted``, and the next
        ``hello`` on that stream would not repeat the requeue. A reclaim with no restored position requeues nothing
        and turns the ``accepted`` rows ``lost`` in that transaction. The binding records the answered contract
        version."""
        sid, stream = ctx.session_id, answer.stream
        if restart.requeue and restored is None:
            restored = self._events.newest_checkpoint(sid, ctx.generation, restart.upto_seq) or (0, 0)
        counts: list[tuple[int, int]] = []

        def requeue(db: Session) -> None:
            counts.append(outbox_repo.requeue_after(db, sid, *restored))

        def lose_accepted(db: Session) -> None:
            counts.append((0, outbox_repo.lose_accepted(db, sid)))

        writes = []
        if restart.requeue and restored is not None:
            writes.append(requeue)
        elif ctx.reclaim is not None and not restart.requeue:
            writes.append(lose_accepted)
        if ctx.generation != 0 and stream != ctx.stream:  # a new stream ends a wait for ``agent.start`` (AC2.12)
            writes.append(lambda db: pending_reset.release_agent_start(db, sid))

        def then(db: Session) -> None:
            # Lock the session row before requeue/lose_accepted updates outbox rows, matching Clear's lock order.
            db.exec(select(CodeMinionsSession.id).where(CodeMinionsSession.id == sid).with_for_update()).first()
            for write in writes:
                write(db)

        if not self._events.open_generation(
            sid, ctx.generation, stream, restart.after_seq, then=then if writes else None
        ):
            logger.warning(f"CodeMinions generation moved by another writer: session={sid} from={ctx.generation}")
        elif counts:
            requeued, lost = counts[0]
            logger.info(
                f"CodeMinions rows after checkpoint {restored} requeued: session={sid} requeued={requeued} lost={lost}"
            )
        logger.info(
            f"CodeMinions generation opened after hello: session={sid} from={ctx.generation} "
            f"start_seq={restart.after_seq}"
        )
        self._sessions.record_hello(
            ctx.binding_id,
            answer.version,
            supports_files=files_contract.supports_files(answer),
            start_id=answer.start_id,
            reset_epoch=answer.reset_epoch,
        )

    def _fail_sync(self, sid: str) -> None:
        """Fail the session after a failed ``hello``. A ``stopping`` session is left alone: its stop step's deadline
        ends it as a failed hello (delete, ``stopped``, ``continue_until`` from the pre-stop tag, a forced one with no
        position included)."""
        for _ in range(_FAIL_TRIES):
            session = self._sessions.get(sid)
            if (
                session is None
                or session.state == SessionState.STOPPING
                or not allowed(SessionState(session.state), SessionState.FAILED)
            ):
                return
            if self._sessions.transition(
                sid, session.version, [session.state], SessionState.FAILED, failure_reason=FailureReason.AGENT_FAILED
            ):
                return


def _ahead_count(error: ChannelError, before: int) -> int:
    """Consecutive ``seq_ahead`` answers to ``hello``, counting ``error``."""
    cause = error.cause if isinstance(error, HostMoved) else error
    return before + 1 if isinstance(cause, SeqAhead) else 0


def _restart_for(ctx: _Context, error: ChannelError) -> _Restart | None:
    """Where the host restarted from, read off the error; None when it says nothing about the stream or seq."""
    if isinstance(error, SeqGap):  # the host dropped events below oldest_seq: go on from there, nothing was lost on it
        return _Restart(stream=ctx.stream, after_seq=max(error.oldest_seq - 1, 0), upto_seq=None, requeue=False)
    if isinstance(error, HostMoved | StreamMismatch | SeqAhead):
        stream, latest = error.stream, error.latest_seq
    else:
        return None
    if stream is not None and stream != ctx.stream:
        return _Restart(stream=None, after_seq=0, upto_seq=None)
    if latest is None:
        return None
    return _Restart(stream=ctx.stream, after_seq=latest, upto_seq=latest)
