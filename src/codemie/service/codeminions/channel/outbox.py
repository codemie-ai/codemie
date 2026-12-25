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

"""Outbox rules: the delivery predicate and the derived message ids (spec "Outbox").

The ids are the protocol's correlation: a host answer names the command it answers (a ``session.reset`` row by
``reset_id``, the ``session.agent`` start row by ``input_message_id``, a refusal by ``message_id``), and the backend
settles the owed reset by that id and the session's ``reset_epoch`` (``pending_reset``), never by comparing the times of
events. ``host_holds_agent`` is the one read of whether a host holds an agent (its newest ``agent.state`` is ``work``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlmodel import Session

from codemie.repository.codeminions_agent_contexts import _newest_snapshots
from codemie.rest_api.models.codeminions import (
    CodeMinionsChannelPosition,
    SessionState,
    SnapshotStep,
)
from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions.event_kinds import MESSAGE_REFUSED
from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON, AgentContext, agent_view

OWED_INTERRUPT_PAYLOAD = {
    "drop_approvals": True,
    "stop_background": True,
    "stop_reason": "session_stopped",
}  # the interrupt ahead of an owed reset drops queued approvals and stops background work too

WIRE_STOP_REASON_QUOTA = "quota_limit"
WIRE_STOP_REASON_SESSION = "session_stopped"
WIRE_STOP_REASON_MODEL = "model_changed"


def wire_stop_reason(session_stop_reason: str | None) -> str:
    """Map a backend session ``stop_reason`` onto the runtime E2 wire ``stop_reason``."""
    return WIRE_STOP_REASON_QUOTA if session_stop_reason == LIMIT_REASON else WIRE_STOP_REASON_SESSION


AGENT_KIND = "session.agent"
MESSAGE_KIND = "session.message"
RESET_KIND = "session.reset"
ANSWER_KIND = "session.answer"
APPROVAL_KIND = "session.approval"
CHECKPOINT_KIND = "session.checkpoint"
STOP_KIND = "session.stop"
INTERRUPT_KIND = "session.interrupt"
CONTROL_KINDS = frozenset({CHECKPOINT_KIND, STOP_KIND})
TURN_INPUT_KINDS = frozenset({MESSAGE_KIND, ANSWER_KIND, APPROVAL_KIND})
REFUSED_KIND = MESSAGE_REFUSED
BUSY_CODE = "busy"  # the one retryable refusal code: the agent did not quiesce in time
LOST_ON_MOVE = frozenset({ANSWER_KIND, APPROVAL_KIND, INTERRUPT_KIND})

_FREE_STATES = frozenset({SessionState.STARTING, SessionState.WORK})
_AGENT_NS = uuid5(NAMESPACE_URL, "codemie:codeminions:outbox:session.agent")
_CONTROL_NS = uuid5(NAMESPACE_URL, "codemie:codeminions:outbox:snapshot-control")
_STOP_STEP_NS = uuid5(NAMESPACE_URL, "codemie:codeminions:outbox:session.stop")
_INTERRUPT_NS = uuid5(NAMESPACE_URL, "codemie:codeminions:outbox:session.interrupt")
_RESET_NS = uuid5(NAMESPACE_URL, "codemie:codeminions:outbox:session.reset")
_APPROVAL_NS = uuid5(NAMESPACE_URL, "codemie:codeminions:outbox:session.approval")


@dataclass(frozen=True)
class ControlMessage:
    """An outbox row a guarded session update writes in its own transaction.

    ``message_id`` is derived by the writer when it is None: ``begin_snapshot`` derives it from the new snapshot row
    (``control_message_id``), ``begin_stop_step`` from the stop row (``stop_step_message_id``); ``transition`` needs
    it given (``agent_message`` sets it from the binding).
    """

    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    message_id: str | None = None


def text_content(text: str) -> dict[str, Any]:
    """The payload of ``session.agent`` and ``session.message`` (contract 257a937): ``text`` as the one text part of
    ``content``, with no option. A part type or option the host cannot honour comes back as ``message.refused``
    ``unsupported`` (not retryable), which is handled like every other non-retryable refusal."""
    return MessageContent.of_text(text).payload()


def agent_message_id(binding_id: str, epoch: int = 0) -> str:
    """Id of the one ``session.agent`` message of a binding in a reset ``epoch`` (the chat's Clear count). Epoch 0 is
    the binding's own id; a Clear moves the session to the next epoch, whose agent message has an id of its own, so
    the one of the epoch before is dropped as foreign (``delivery.foreign_agent_row``)."""
    return str(uuid5(_AGENT_NS, binding_id if epoch <= 0 else f"{binding_id}/{epoch}"))


def agent_message(binding_id: str, task: str, epoch: int, model: str | None = None) -> ControlMessage:
    """The ``session.agent`` message of a binding: the session's ``task`` as its text content (with ``options.model``
    when ``model`` is given), id derived from the binding and the reset ``epoch``."""
    content = MessageContent.of_text(task)
    if model:
        content = content.with_options({"model": model})
    return ControlMessage(kind=AGENT_KIND, payload=content.payload(), message_id=agent_message_id(binding_id, epoch))


def control_message_id(snapshot_id: str) -> str:
    """Id of a snapshot's own control message (``session.checkpoint`` / ``session.stop``)."""
    return str(uuid5(_CONTROL_NS, snapshot_id))


def stop_step_message_id(stop_row_id: str) -> str:
    """Id of the ``session.stop`` step's control message, derived from the pre-stop snapshot's ``stop`` row it follows
    (one stop step per stop row). Its own namespace keeps it apart from that row's ``session.checkpoint`` id."""
    return str(uuid5(_STOP_STEP_NS, stop_row_id))


def checkpoint_retry_message_id(refused_id: str) -> str:
    """Id of the retry of a ``session.checkpoint`` the host refused ``busy``, derived from the refused id: the host
    deduplicates by id and the refused one's answer is final, so a retry needs a new id; a retry of a retry derives
    from the id it replaces."""
    return str(uuid5(_CONTROL_NS, f"{refused_id}/retry"))


_RESET_ID_PREFIX = "5e5e5e5e"  # the first eight hex digits of every ``session.reset`` message id


def reset_message_id(seed: str | None = None) -> str:
    """Id of a ``session.reset`` message: a UUID with the fixed prefix that marks it (``is_reset_message_id``), random
    for no ``seed`` and derived from the ``seed`` otherwise. A refusal naming such an id is a reset's, never a turn
    input's."""
    base = str(uuid4() if seed is None else uuid5(_RESET_NS, seed))
    return _RESET_ID_PREFIX + base[len(_RESET_ID_PREFIX) :]


def is_reset_message_id(message_id: object) -> bool:
    """Whether ``message_id`` is a ``session.reset`` message id (``reset_message_id``)."""
    return isinstance(message_id, str) and message_id.startswith(_RESET_ID_PREFIX)


MAX_RESET_ROWS = 64  # the reset rows one epoch may write (busy retries and re-arms); past it no row is written


def epoch_reset_message_id(session_id: str, epoch: int, n: int) -> str:
    """Id of the ``n``-th ``session.reset`` row of the session in reset ``epoch`` (``reset:<epoch>:<n>``): a pass that
    finds the row already written inserts nothing, so a second pass never sends a second reset."""
    return reset_message_id(f"reset:{session_id}:{epoch}:{n}")


def epoch_reset_message_ids(session_id: str, epoch: int) -> list[str]:
    """The ids ``epoch_reset_message_id`` gives for ``n`` = 0 to ``MAX_RESET_ROWS`` - 1, in order of ``n``."""
    return [epoch_reset_message_id(session_id, epoch, n) for n in range(MAX_RESET_ROWS)]


def is_checkpoint_step_message(session: Any, message_id: object) -> bool:
    """True when ``message_id`` is the session's live checkpoint step message in phase ``host``: the one rule for
    which ``busy`` refusal may be retried, shared by routing and the reconciler's redrive. Pure."""
    return (
        isinstance(message_id, str)
        and session.step_kind == CHECKPOINT_KIND
        and session.snapshot_step == SnapshotStep.HOST
        and session.step_message_id == message_id
    )


def approval_message_id(approval_id: str) -> str:
    """Id of the ``session.approval`` message of one approval decision."""
    return str(uuid5(_APPROVAL_NS, approval_id))


def interrupt_message_id(checkpoint_message_id: str) -> str:
    """Id of the ``session.interrupt`` sent before one checkpoint attempt, derived from that attempt's message id
    (the original or a busy retry): each attempt has its own interrupt, in its own namespace."""
    return str(uuid5(_INTERRUPT_NS, checkpoint_message_id))


def is_owed_interrupt(row: Any) -> bool:
    """True for the ``session.interrupt`` row written ahead of an owed ``session.reset``: the only interrupt whose
    payload drops the approvals (a checkpoint attempt's interrupt carries none). Pure."""
    return row.kind == INTERRUPT_KIND and isinstance(row.payload, dict) and row.payload.get("drop_approvals") is True


def deliverable(session: Any, binding: Any, row: Any) -> bool:
    """True when the host may be contacted to send ``row`` now. Pure: reads only its arguments.

    Needs a claimed binding with no ``hello`` due. The live step's own control message (``row.message_id`` is the
    session's ``step_message_id``) goes in phase ``host``, in any state. Any other row goes only when it is not a
    control kind, no step is live and the session is in ``starting``/``work``: a control message never goes as a free
    row, so the predicate does not rely on ``rows_to_lose`` having run first. An interrupt row goes only for the live
    checkpoint attempt (its id is derived from ``step_message_id``) in phase ``host``; it is never a free row.
    """
    if binding.claimed_at is None or binding.hello_due:
        return False
    if row.kind == INTERRUPT_KIND:
        if is_owed_interrupt(row):
            return session.step_kind is None and session.state == SessionState.WORK
        return (
            session.step_message_id is not None
            and row.message_id == interrupt_message_id(session.step_message_id)
            and session.snapshot_step == SnapshotStep.HOST
        )
    if session.step_message_id is not None and row.message_id == session.step_message_id:
        return session.snapshot_step == SnapshotStep.HOST
    return row.kind not in CONTROL_KINDS and session.step_kind is None and session.state in _FREE_STATES


def host_holds_agent(db: Session, session: Any) -> bool:
    """True when the host reports a running agent: the session's newest ``agent.state``, as ``agent_view`` accepts it
    (current generation, above the retire mark, session not suspended/resuming/stopped/failed), has ``state`` ``work``.

    The host's own report decides, with no time comparison and no stored flag: a woken host (restored, fresh process)
    reports a state other than ``work``, so it never counts as holding an agent. Reads the position and the newest
    snapshot in the caller's ``db``.
    """
    position = db.get(CodeMinionsChannelPosition, session.id)
    if position is None:
        return False
    retired = None if position.retired_generation is None else (position.retired_generation, position.retired_seq)
    context = AgentContext(
        state=session.state,
        generation=position.generation,
        retired=retired,
        snapshot=_newest_snapshots(db, [session.id]).get(session.id),
        answered=frozenset(),
    )
    view = agent_view(context)
    return view is not None and view.state == SessionState.WORK
