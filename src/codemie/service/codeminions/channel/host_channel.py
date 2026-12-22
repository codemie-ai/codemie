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

"""The real ``HostChannel``: every message is an outbox row, delivered through the E2 ``ChannelClient``.

Any pod delivers: ``deliver`` sends the session's oldest deliverable ``pending`` row, records the answer on the row
(one commit per send) and goes on until no deliverable row is left or an answer the owner must react to comes back.
Deliveries of one session are serialized in this process (the API request, the approval hook and the owner's poll
share one channel), so a row is sent once per process; the answer is recorded only on a row still ``pending``, so a
late answer never overwrites a row another sender answered or the owner requeued or covered. Two pods may still send
the same row: it goes with the same message id, which the host acknowledges once.
That answer is returned in the ``DeliveryResult``, never raised; the row stays ``pending``. Database work runs in a
worker thread. Each send goes as ``identity.call_identity`` of the current binding says: the wire session id is the
binding's bound session id, the stream the one recorded in the channel position, the token the binding's (opened
through ``tokens.open_token``), the contract version the binding's ``speaking_version`` and the ``lease_epoch`` the
session's lease says (``sending_epoch_in``: the owner's own epoch in its poll task, the lease row's on any other path;
a ``409 stale_lease`` leaves the row pending like any non-refusal). Logs carry ids, kinds and error type names.
"""

from __future__ import annotations

import asyncio
import weakref
from dataclasses import replace, dataclass, field
from functools import partial
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Engine, update
from sqlmodel import Session, select

from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.repository.codeminions_lease_repository import sending_epoch_in
from codemie.repository.codeminions_session_repository import current_binding_id, restart_step_clock
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsChannelPosition,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    OutboxState,
)
from codemie.service.codeminions.channel import delivery, pending_reset
from codemie.service.codeminions.channel.answers import speaking_version
from codemie.service.codeminions.channel.client import UNKNOWN_LEASE_EPOCH, ChannelClient
from codemie.service.codeminions.channel.errors import ChannelError, ChannelProtocolError
from codemie.service.codeminions.channel.outbox import AGENT_KIND, RESET_KIND, reset_message_id
from codemie.service.codeminions.channel.identity import AddressOf, CallIdentity, call_identity
from codemie.service.codeminions.sandbox.values import ChannelAddress
from codemie.service.codeminions.sessions.states import STEP_TRAITS


def port_address(port: Any) -> AddressOf:
    """``AddressOf`` over a sandbox port's ``channel_address`` (no RPC): the binding's actor name and uid."""

    def address_of(binding: CodeMinionsBinding) -> ChannelAddress:
        return port.channel_address(binding.actor_name, uid=binding.actor_uid)

    return address_of


@dataclass(frozen=True)
class _Outgoing:
    ordinal: int
    message_id: str
    kind: str
    payload: dict[str, Any]
    snapshot_id: str | None = None
    starts_agent: bool = False  # a stored ``session.message`` that goes as the ``session.agent`` (``reset_owed`` start)


@dataclass(frozen=True)
class _Step:
    """One pass over the session's pending rows: the ids turned ``lost`` and the row to send next (if any)."""

    lost: tuple[str, ...] = ()
    row: _Outgoing | None = None
    target: CallIdentity | None = None  # read inside the same database session as the row


@dataclass
class _Tally:
    accepted: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    lost: list[str] = field(default_factory=list)

    def result(self, held: str | None = None, error: ChannelError | None = None) -> delivery.DeliveryResult:
        return delivery.DeliveryResult(tuple(self.accepted), tuple(self.refused), tuple(self.lost), held, error)


class OutboxHostChannel:
    """``HostChannel`` over the outbox table and a ``ChannelClient``; ``address_of`` maps a binding to its address."""

    def __init__(self, client: ChannelClient, address_of: AddressOf, *, engine: Engine | None = None) -> None:
        # engine None means the application engine (``get_session`` default); tests pass their own.
        self._client = client
        self._address_of = address_of
        self._engine = engine
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    def check(self, kind: str, payload: dict[str, Any], /) -> None:
        """The pre-write checks of ``send`` alone (envelope, payload, size) at this build's current contract version:
        raises ``InvalidRequest`` or ``MessageTooLarge``; no I/O, no row. ``send`` checks again at the version of the
        session's binding."""
        self._client.check_message(str(uuid4()), kind, payload, version=speaking_version(None))

    async def send(self, session_id: UUID | str, kind: str, payload: dict[str, Any], /) -> delivery.DeliveryResult:
        """Check the message at the version of the session's current binding (raising ``InvalidRequest``/
        ``MessageTooLarge`` before any row is written), write its row with no snapshot, then deliver the session's
        rows."""
        message_id = _new_message_id(kind)
        version = await asyncio.to_thread(self._version_of, str(session_id))
        self._client.check_message(message_id, kind, payload, version=version)
        await asyncio.to_thread(self._insert, str(session_id), message_id, kind, payload)
        return replace(await self.deliver(session_id), message_id=message_id)

    def enqueue_in(self, db: Session, session_id: UUID | str, kind: str, payload: dict[str, Any], /) -> str:
        """``send``'s check and row write inside the caller's transaction ``db``: check the message at the version of
        the session's current binding (read through ``db``; ``InvalidRequest``/``MessageTooLarge``/
        ``ContractNotServed`` before anything is written), then insert its ``pending`` row with no snapshot. Does not
        commit and does not deliver: the caller commits, then calls ``deliver``. Returns the row's message id."""
        sid, message_id = str(session_id), _new_message_id(kind)
        binding = _open_binding(db, sid)
        version = speaking_version(binding)
        self._client.check_message(message_id, kind, payload, version=version)
        outbox_repo.insert_message(db, sid, message_id, kind, payload)
        return message_id

    async def hello(self, session_id: UUID | str, /) -> None:
        """Record on the open binding that a ``hello`` is due; the owner sends it."""
        await asyncio.to_thread(self._set_hello_due, str(session_id))

    async def deliver(self, session_id: UUID | str, /) -> delivery.DeliveryResult:
        """Send the session's deliverable rows oldest first, until none is left or a non-terminal answer comes."""
        sid = str(session_id)
        lock = self._locks.setdefault(sid, asyncio.Lock())
        async with lock:
            return await self._deliver(sid)

    async def _deliver(self, sid: str) -> delivery.DeliveryResult:
        tally = _Tally()
        while True:
            step = await asyncio.to_thread(self._next_step, sid)
            tally.lost.extend(step.lost)
            if step.row is None or step.target is None:
                return tally.result()
            error = await self._send(sid, step.target, step.row)
            if error is not None and not delivery.is_refusal(error):
                return self._kept_pending(sid, step.row, tally, error)
            await self._record_answer(sid, step.row, error, tally)

    def _kept_pending(self, sid: str, row: _Outgoing, tally: _Tally, error: ChannelError) -> delivery.DeliveryResult:
        """A non-refusal failure leaves the row ``pending``: log it and end the pass holding that row."""
        logger.info(
            f"CodeMinions outbox row kept pending: session={sid} message={row.message_id} "
            f"kind={row.kind} error={type(error).__name__}"
        )
        return tally.result(held=row.message_id, error=error)

    async def _record_answer(self, sid: str, row: _Outgoing, error: ChannelError | None, tally: _Tally) -> None:
        """Write the row's terminal state (accepted, or refused by the host) and tally it. The write moves only a
        ``pending`` row (``outbox_repo.set_state``): an answer routed before it has settled from the ``pending`` row
        (``pending_reset.on_reset_done`` / ``on_agent_start`` / ``on_turn_end``), and a row that answer ended (lost,
        covered, requeued) is not moved back to ``accepted``. Stored events are not read again here."""
        state = OutboxState.ACCEPTED if error is None else OutboxState.REFUSED
        await asyncio.to_thread(self._set_state, sid, row, state)
        if error is not None and row.kind == RESET_KIND:  # an immediate refusal is the reset's final failure
            await asyncio.to_thread(
                partial(pending_reset.on_refused, self._engine, sid, row.message_id, None, recorded=True)
            )
        (tally.accepted if error is None else tally.refused).append(row.message_id)
        if error is not None:
            logger.warning(
                f"CodeMinions outbox row refused by the host: session={sid} message={row.message_id} "
                f"kind={row.kind} error={type(error).__name__}"
            )

    async def send_unrecorded(self, session_id: UUID | str, kind: str, payload: dict[str, Any], /) -> None:
        """Best-effort direct send with no row; a failure is logged by type and dropped."""
        sid = str(session_id)
        target = await asyncio.to_thread(self._target_only, sid)
        if target is None:
            logger.info(f"CodeMinions unrecorded message not sent (no claimed channel): session={sid} kind={kind}")
            return
        error = await self._send(sid, target, _Outgoing(0, _new_message_id(kind), kind, payload))
        if error is not None:
            logger.info(
                f"CodeMinions unrecorded message not delivered: session={sid} kind={kind} error={type(error).__name__}"
            )

    # --- wire -------------------------------------------------------------------------------------------------------

    async def _send(self, sid: str, target: CallIdentity, row: _Outgoing) -> ChannelError | None:
        try:
            received = await self._client.send(
                target.address,
                target.token,
                target.wire_session_id,
                target.stream,
                row.message_id,
                row.kind,
                row.payload,
                version=target.contract_version,
                lease_epoch=target.lease_epoch or UNKNOWN_LEASE_EPOCH,
            )
        except ChannelError as error:
            return error
        if not received:
            logger.warning(f"CodeMinions host echoed another message id: session={sid} message={row.message_id}")
            return ChannelProtocolError("received another message id")
        return None

    # --- database (worker thread) -----------------------------------------------------------------------------------

    def _insert(self, sid: str, message_id: str, kind: str, payload: dict[str, Any]) -> None:
        with get_session(self._engine) as db:
            outbox_repo.insert_message(db, sid, message_id, kind, payload)
            db.commit()

    def _set_state(self, sid: str, row: _Outgoing, state: OutboxState) -> None:
        """Record the answer; an accepted row of a step kind whose deadline counts from the send (``clock_from_send``)
        restarts the step clock in the same commit, only while it is the live step's message (``restart_step_clock``).
        Rows of other kinds (agent, messages) restart nothing."""
        with get_session(self._engine) as db:
            recorded = outbox_repo.set_state(db, row.ordinal, state)
            # A refused start is ended by that state (no start in flight); ``already_started`` only arrives as an
            # event, handled by ``pending_reset.on_agent_refused``.
            traits = STEP_TRAITS.get(row.kind)
            if recorded and state == OutboxState.ACCEPTED and traits is not None and traits.clock_from_send:
                restart_step_clock(db, sid, row.message_id)
            db.commit()

    def _set_hello_due(self, sid: str) -> None:
        with get_session(self._engine) as db:
            db.exec(
                update(CodeMinionsBinding)
                .where(CodeMinionsBinding.id == current_binding_id(sid))
                .values(hello_due=True)
                .execution_options(synchronize_session=False)
            )
            db.commit()

    def _version_of(self, sid: str) -> int:
        with get_session(self._engine) as db:
            return speaking_version(_open_binding(db, sid))

    def _target_only(self, sid: str) -> CallIdentity | None:
        with get_session(self._engine) as db:
            binding = _open_binding(db, sid)
            return None if binding is None else self._target(db, sid, binding)

    def _next_step(self, sid: str) -> _Step:
        with get_session(self._engine) as db:
            # Binding, then session (unlocked reads to exit early when absent). The locks of the pass: the session row
            # (below), then the outbox rows it writes; the binding row is never locked or written here.
            binding = _open_binding(db, sid)
            session = db.get(CodeMinionsSession, sid)
            if session is None or binding is None:
                return _Step()
            # Lock the session row first (Clear's own lock: CR-001), read the pending rows under it, then refresh
            # the session once more so any step committed alongside a row insert is visible (AR-3).
            db.refresh(session, with_for_update=True)
            rows = outbox_repo.pending_in_order(db, sid)
            db.refresh(session)
            lost = delivery.rows_to_lose(session, binding, rows, _snapshot_states(db, session, rows))
            plan = self._pending_reset(db, session, binding, [row for row in rows if row not in lost])
            lost = [*lost, *plan.lose]
            if plan.insert is not None or plan.fail or plan.give_up is not None or plan.spent:
                rows = outbox_repo.pending_in_order(db, sid)
            remaining = [row for row in rows if row not in lost]
            chosen = delivery.next_deliverable(session, binding, remaining, plan.start_id)
            row = None if chosen is None else _outgoing(chosen, starts_agent=chosen.message_id == plan.start_id)
            target = None if row is None else self._target(db, sid, binding)
            lost_ids = tuple(_lose(db, sid, lost))
            db.commit()
            return _Step(lost=lost_ids, row=row, target=target)

    def _pending_reset(
        self, db: Session, session: CodeMinionsSession, binding: CodeMinionsBinding, rows: list[Any]
    ) -> pending_reset.Plan:
        """Decide and write the owed-reset step of the pass (``pending_reset``); the plan to deliver by."""
        version = speaking_version(binding)
        plan = pending_reset.decide(db, session, binding, rows)
        pending_reset.apply(
            db,
            session,
            plan,
            lambda message_id, kind, payload: self._client.check_message(message_id, kind, payload, version=version),
        )
        return plan

    def _target(self, db: Session, sid: str, binding: CodeMinionsBinding) -> CallIdentity | None:
        """The call identity of a session with a channel position and a token; None before both exist, and None in a
        poll task whose owner dropped the lease (no epoch to send with)."""
        position = db.get(CodeMinionsChannelPosition, sid)
        if position is None or binding.token_enc is None:
            return None
        epoch = sending_epoch_in(db, sid)
        if epoch is None:
            return None
        return call_identity(binding, position, self._address_of, lease_epoch=epoch)


def _new_message_id(kind: str) -> str:
    """A fresh message id; a ``session.reset`` has the id that marks it (``reset_message_id``)."""
    return reset_message_id() if kind == RESET_KIND else str(uuid4())


def _outgoing(chosen: Any, *, starts_agent: bool = False) -> _Outgoing:
    """The wire form of an outbox row: the message that starts a confirmed reset's agent goes as ``session.agent``."""
    kind = AGENT_KIND if starts_agent else chosen.kind
    return _Outgoing(chosen.ordinal, chosen.message_id, kind, chosen.payload, chosen.snapshot_id, starts_agent)


def _open_binding(db: Session, sid: str) -> CodeMinionsBinding | None:
    """The session's current binding (``current_binding_id``: the one definition the repository shares)."""
    return db.exec(select(CodeMinionsBinding).where(CodeMinionsBinding.id == current_binding_id(sid))).first()


def _snapshot_states(db: Session, session: CodeMinionsSession, rows: list[Any]) -> dict[str, str | None]:
    """State of each snapshot (other than the marker) that a pending row belongs to; None when the row is gone."""
    ids = {row.snapshot_id for row in rows if row.snapshot_id and row.snapshot_id != session.snapshot_in_progress}
    states: dict[str, str | None] = {}
    for snapshot_id in ids:
        snapshot = db.get(CodeMinionsSessionSnapshot, snapshot_id)
        states[snapshot_id] = None if snapshot is None else snapshot.state
    return states


def _lose(db: Session, sid: str, rows: list[Any]) -> list[str]:
    ids = []
    for row in rows:
        ids.append(row.message_id)
        logger.info(
            f"CodeMinions outbox row lost before delivery: session={sid} message={row.message_id} kind={row.kind}"
        )
        outbox_repo.set_state(db, row, OutboxState.LOST)
    return ids
