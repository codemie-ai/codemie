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

"""The backend's own session events: append a gateway kind (``approval.requested``, ``gateway.decision``, ...).

A backend event is stored with origin and source ``gateway`` at generation 0, numbered by the session's gateway seq
(from 1, gap-free per session) and ordered among host events by its ordinal. The kinds allowed are the validating
contract's gateway kinds except ``event.rejected``, which only ingest writes in place of a refused host event. The
validating contract is the version the session's current binding speaks (``answers.speaking_version``). A revoked,
stopped or failed session still takes appends: the record of what the gateway decided outlives the session's run.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from jsonschema import ValidationError
from pydantic import BaseModel
from sqlmodel import Session, select

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_agent_contexts import agent_contexts_in
from codemie.repository.codeminions_session_repository import current_binding_id
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    EventOrigin,
    SessionState,
    utcnow,
)
from codemie.service.codeminions.channel.answers import contract_for, speaking_version
from codemie.service.codeminions.channel.reset_marks import ResetStore
from codemie.service.codeminions.sessions.errors import MessageTooBig, SessionNotFound
from codemie.service.codeminions.sessions.refusals import QuestionClosed, StaleAfterReset
from codemie.service.codeminions.sessions.user_kinds import (
    BACKEND_SOURCES,
    LLM_REFUSED,
    SESSION_STATUS,
    agent_view,
    status_event_for,
)

if TYPE_CHECKING:
    from codemie.service.codeminions.sessions.host_channel import HostChannel

# Ingest's refusal marker: a gateway kind, but never one the backend appends on its own.
_REJECTED = "event.rejected"
# The size check runs before a seq is taken, so it measures the event at the widest seq the column holds (BIGINT):
# it never lets an event through that would be over the limit at its real seq.
_WIDEST_SEQ = 2**63 - 1
# At most one llm.refused of one reason per session within this window, across all gateway pods.
LLM_REFUSED_THROTTLE = timedelta(seconds=60)


class EventRow(BaseModel):
    """One stored event as the events pages return it (``sessions.messages`` re-exports it)."""

    origin: str
    generation: int
    seq: int
    time: str
    kind: str
    source: str
    payload: dict[str, Any]


class BackendEventRefused(ValueError):
    """The event is not one the backend may append: a kind other than a gateway kind, or an event the contract
    refuses (schema, strict JSON or size)."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _wire_size(event: dict[str, Any]) -> int:
    """The event's size as the channel measures a body: UTF-8 compact strict JSON, no ASCII escapes."""
    try:
        wire = json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except ValueError:  # NaN or infinity; a lone surrogate (UnicodeEncodeError)
        raise BackendEventRefused("event refused: payload is not strict JSON") from None
    return len(wire)


def _check_gateway_kind(db: Session, session_id: str, kind: str, event: dict[str, Any]) -> None:
    """The per-kind validation of a gateway kind: its kind list and the E3 schema of the session's contract."""
    binding = db.exec(select(CodeMinionsBinding).where(CodeMinionsBinding.id == current_binding_id(session_id))).first()
    contract = contract_for(speaking_version(binding))
    if kind == _REJECTED or kind not in contract.gateway_kinds:
        raise BackendEventRefused(f"kind {kind!r} is not a gateway kind the backend appends")
    try:
        contract.validate_event(event, origin=EventOrigin.GATEWAY.value)
    except ValidationError as e:
        raise BackendEventRefused(f"event refused by contract version {contract.version}: {e.message}") from None


def _check_backend_kind(db: Session, session_id: str, kind: str, event: dict[str, Any]) -> None:  # noqa: ARG001  # shared handler signature
    """The per-kind validation of a backend-only kind: only the three kinds, no E3 schema."""
    if kind not in BACKEND_SOURCES:
        raise BackendEventRefused(f"kind {kind!r} is not a backend-only kind")


def _check(  # noqa: PLR0913  # the event, its source and the per-kind validator
    db: Session,
    session_id: str,
    kind: str,
    payload: dict[str, Any],
    time: str,
    *,
    source: str = EventOrigin.GATEWAY.value,
    validate_kind: Callable[[Session, str, str, dict[str, Any]], None] = _check_gateway_kind,
) -> None:
    """Every refusal of an append, before anything is written or locked: the session exists, the per-kind
    validation, then strict JSON and ``event_max_bytes`` (shared)."""
    if db.get(CodeMinionsSession, session_id) is None:
        raise SessionNotFound(f"No CodeMinions session {session_id}")
    event = {
        "session": session_id,
        "seq": _WIDEST_SEQ,
        "time": time,
        "kind": kind,
        "source": source,
        "payload": payload,
    }
    validate_kind(db, session_id, kind, event)
    limit = contract_module.host()["limits"]["event_max_bytes"]
    if _wire_size(event) > limit:
        raise BackendEventRefused(f"event refused: over event_max_bytes ({limit})")


def append_backend_event_in(  # noqa: PLR0913  # the event plus the caller's transaction and an injectable repository
    db: Session,
    session_id: str,
    kind: str,
    payload: Mapping[str, Any],
    *,
    time: str | None = None,
    events: CodeMinionsEventRepository | None = None,
) -> CodeMinionsSessionEvent:
    """Append one backend event of ``session_id`` inside the caller's transaction ``db``; never commits.

    ``time`` defaults to now (UTC, ISO-8601). Returns the stored row (origin and source ``gateway``, generation 0,
    the next gateway seq). Raises ``SessionNotFound`` for an unknown session; ``ContractNotServed`` when the current
    binding speaks a version this build does not serve (newer or retired); ``BackendEventRefused`` (a ``ValueError``)
    for a kind that is not a gateway kind or is ``event.rejected``, for an event the contract's schema refuses, for a
    payload that is not strict JSON and for an event over the host's ``event_max_bytes``. Every refusal comes before
    the write, so a refused call leaves the caller's transaction as it found it.

    Lock precondition: the append upserts the session's event counter row, and that row stays locked from the upsert
    until the caller commits or rolls back. Host ingest and every other append on the same session wait for the
    caller's unit of work. So call it as the last write before commit, do no I/O after it inside the transaction, and
    take the caller's own row locks before it (ingest takes the channel position, then the counter, so as long as the
    caller locks its rows first there is no lock cycle).
    """
    payload = dict(payload)
    time = _now() if time is None else time
    _check(db, session_id, kind, payload, time)
    return (events or CodeMinionsEventRepository()).insert_gateway_event_in(db, session_id, kind, payload, time)


def append_user_event_in(  # noqa: PLR0913  # the event plus the caller's transaction and an injectable repository
    db: Session,
    session_id: str,
    kind: str,
    payload: Mapping[str, Any],
    *,
    time: str | None = None,
    events: CodeMinionsEventRepository | None = None,
) -> CodeMinionsSessionEvent:
    """Append one backend-only event (``user.message``, ``user.answer``, ``session.status``) inside the caller's
    transaction ``db``; never commits. No E3 validation: strict JSON and ``event_max_bytes`` still apply.

    Stored with origin ``gateway``, generation 0 and the source of ``BACKEND_SOURCES``. Raises ``SessionNotFound`` and
    ``BackendEventRefused`` (any other kind, non-strict JSON, over the size limit), all before the write. The lock
    precondition is that of ``append_backend_event_in``: the counter row stays locked until the caller's transaction
    ends, so call it as the last write before commit.
    """
    payload = dict(payload)
    time = _now() if time is None else time
    _check(
        db, session_id, kind, payload, time, source=BACKEND_SOURCES.get(kind, "user"), validate_kind=_check_backend_kind
    )
    return (events or CodeMinionsEventRepository()).insert_gateway_event_in(
        db, session_id, kind, payload, time, source=BACKEND_SOURCES[kind]
    )


def _stored_stop_reason(db: Session, session_id: str) -> tuple[str | None, str | None]:
    """The ``(stop_reason, limit_scope)`` stamped on the session when its stop began (every ``-> stopped`` path reads
    it so)."""
    row = db.exec(
        select(CodeMinionsSession.stop_reason, CodeMinionsSession.limit_scope).where(
            CodeMinionsSession.id == session_id
        )
    ).first()
    return (row[0], row[1]) if row is not None else (None, None)


def make_status_recorder(
    events: CodeMinionsEventRepository | None = None,
) -> Callable[[Session, str, str, str, dict[str, Any]], None]:
    """The ``StatusRecorder`` of the session repository: append one ``session.status`` event for the transition
    ``old_state -> new_state`` inside the writer's transaction ``db`` (``append_user_event_in``; nothing for an
    unchanged state). The payload is built from the write's ``fields`` (``recovery_snapshot_time``, ``recovered_at``,
    ``failure_reason``, ``continue_until``, ``revoked``). Any refusal propagates so the writer's transaction rolls
    back."""

    def record(db: Session, session_id: str, old_state: str, new_state: str, fields: dict[str, Any]) -> None:
        stop_reason, limit_scope = (
            _stored_stop_reason(db, session_id) if new_state == SessionState.STOPPED else (None, None)
        )
        payload = status_event_for(
            old_state,
            new_state,
            fields.get("recovery_snapshot_time"),
            fields.get("recovered_at"),
            fields.get("failure_reason"),
            fields.get("continue_until"),
            revoked=bool(fields.get("revoked")),
            stop_reason=stop_reason,
            limit_scope=limit_scope,
        )
        if payload is not None:
            append_user_event_in(db, session_id, SESSION_STATUS, payload, events=events)

    return record


async def append_backend_event(
    session_id: str,
    kind: str,
    payload: Mapping[str, Any],
    *,
    time: str | None = None,
    events: CodeMinionsEventRepository | None = None,
) -> EventRow:
    """``append_backend_event_in`` in a transaction of its own, committed, on a worker thread; the same refusals."""
    repository = events or CodeMinionsEventRepository()

    def append() -> EventRow:
        with repository.unit_of_work() as db:
            row = append_backend_event_in(db, session_id, kind, payload, time=time, events=repository)
            db.commit()
        return EventRow(
            origin=row.origin,
            generation=row.generation,
            seq=row.seq,
            time=row.time,
            kind=row.kind,
            source=row.source,
            payload=row.payload,
        )

    return await asyncio.to_thread(append)


async def append_llm_refused(
    session_id: str, payload: Mapping[str, Any], *, events: CodeMinionsEventRepository | None = None
) -> bool:
    """Append one ``llm.refused`` (source ``gateway``) unless the session has one of the same ``payload["reason"]``
    in the open turn and the last 60 s; True when it was written. Runs in a transaction of its own on a worker
    thread: the event counter lock is taken first, so the check and the insert are one step across gateway pods.
    Changes no session state. Refusals are those of ``append_user_event_in``."""
    repository = events or CodeMinionsEventRepository()

    def append() -> bool:
        with repository.unit_of_work() as db:
            repository.lock_counter_in(db, session_id)
            since = utcnow() - LLM_REFUSED_THROTTLE
            if repository.gateway_refusal_in_turn(session_id, payload.get("reason"), since=since, db=db):
                return False
            append_user_event_in(db, session_id, LLM_REFUSED, payload, events=repository)
            db.commit()
            return True

    return await asyncio.to_thread(append)


def open_question_in(db: Session, session_id: str) -> tuple[str, ...]:
    """The ids of the session's open questions in ask order, read in the caller's transaction ``db``; empty when
    there is none. They are the ``open_question_ids`` of ``agent_view`` over ``agent_contexts_in``: the newest
    ``agent.state`` snapshot of the current generation, less the ids a ``user.answer`` already answers."""
    context = agent_contexts_in(db, [session_id]).get(session_id)
    view = None if context is None else agent_view(context)
    return () if view is None else view.open_question_ids


def refuse_stale_question_in(db: Session, session_id: str, question_id: str) -> None:
    """``StaleAfterReset`` when ``question_id`` was asked before the chat's last Clear (``AgentContext.is_stale``), read
    in the caller's transaction ``db``. Checked before any openness check, wake or fallback of an explicit answer."""
    context = agent_contexts_in(db, [session_id]).get(session_id)
    if context is not None and context.is_stale(question_id):
        raise StaleAfterReset(f"Question {question_id} of session {session_id} was asked before the chat was cleared")


def record_user_input_in(  # noqa: PLR0913  # the user event, the host message and the caller's transaction
    db: Session,
    host: HostChannel,
    session_id: str,
    event: tuple[str, Mapping[str, Any]],
    message: tuple[str, dict[str, Any]],
    *,
    question_id: str | None = None,
    epoch: int | None = None,
) -> None:
    """Record one user input inside the caller's transaction ``db``; never commits: refuse (``StaleAfterReset``) while
    with ``epoch`` (the one captured when the input was admitted) a Clear began since; take the event counter lock,
    re-read the open questions when ``question_id`` is given (``StaleAfterReset`` when a Clear closed it,
    ``QuestionClosed`` unless it is still among them),
    write the host ``message`` (kind, payload) as an outbox row (``HostChannel.enqueue_in``, whose refusals the
    caller maps) and append the backend-only ``event`` (kind, payload plus the row's ``message_id``; over
    ``event_max_bytes`` is ``MessageTooBig``). Under the lock two answers to one question cannot both pass, and the
    event's ordinal is taken before any host event the delivery after the commit can bring in."""
    current = ResetStore.epoch_locked(db, session_id)  # under the row lock the Clear's transaction takes too
    if epoch is not None and epoch != current:
        raise StaleAfterReset(f"The chat of session {session_id} was cleared")
    CodeMinionsEventRepository().lock_counter_in(db, session_id)
    if question_id is not None:
        refuse_stale_question_in(db, session_id, question_id)
    if question_id is not None and question_id not in open_question_in(db, session_id):
        raise QuestionClosed(f"Question {question_id} of session {session_id} is not open")
    message_id = host.enqueue_in(db, session_id, *message)
    kind, payload = event
    try:  # the event names its outbox message, so a refusal or a loss of that message closes its turn
        append_user_event_in(db, session_id, kind, {**payload, "message_id": message_id})
    except BackendEventRefused:  # the kind is a backend kind and the message passed strict JSON: only size is left
        raise MessageTooBig("Message is too large") from None


def input_epoch_of(marks: ResetStore, session_id: str) -> int:
    """The Clear epoch an input is admitted at: the session's ``reset_epoch`` (0 for none), read under the session row
    lock (``ResetStore.epoch`` -> ``epoch_locked``) so an input sent while Clear is running waits for Clear to finish
    and takes the new epoch. A Clear that commits after admission still refuses the input (``StaleAfterReset``)."""
    return marks.epoch(session_id)
