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

"""Outbox rules: the delivery predicate and the derived message ids (spec "Outbox")."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from codemie.rest_api.models.codeminions import SessionState, SnapshotStep
from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions.event_kinds import MESSAGE_REFUSED

AGENT_KIND = "session.agent"
CHECKPOINT_KIND = "session.checkpoint"
STOP_KIND = "session.stop"
INTERRUPT_KIND = "session.interrupt"
CONTROL_KINDS = frozenset({CHECKPOINT_KIND, STOP_KIND})
REFUSED_KIND = MESSAGE_REFUSED
BUSY_CODE = "busy"  # the one retryable refusal code: the agent did not quiesce in time
LOST_ON_MOVE = frozenset({"session.answer", "session.approval", INTERRUPT_KIND})

_FREE_STATES = frozenset({SessionState.STARTING, SessionState.WORK})
_AGENT_NS = uuid5(NAMESPACE_URL, "codemie:codeminions:outbox:session.agent")
_CONTROL_NS = uuid5(NAMESPACE_URL, "codemie:codeminions:outbox:snapshot-control")
_STOP_STEP_NS = uuid5(NAMESPACE_URL, "codemie:codeminions:outbox:session.stop")
_INTERRUPT_NS = uuid5(NAMESPACE_URL, "codemie:codeminions:outbox:session.interrupt")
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


def agent_message_id(binding_id: str) -> str:
    """Id of the one ``session.agent`` message of a binding."""
    return str(uuid5(_AGENT_NS, binding_id))


def agent_message(binding_id: str, task: str) -> ControlMessage:
    """The ``session.agent`` message of a binding: the session's ``task`` as its text content, id derived from the
    binding."""
    return ControlMessage(kind=AGENT_KIND, payload=text_content(task), message_id=agent_message_id(binding_id))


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
        return (
            session.step_message_id is not None
            and row.message_id == interrupt_message_id(session.step_message_id)
            and session.snapshot_step == SnapshotStep.HOST
        )
    if session.step_message_id is not None and row.message_id == session.step_message_id:
        return session.snapshot_step == SnapshotStep.HOST
    return row.kind not in CONTROL_KINDS and session.step_kind is None and session.state in _FREE_STATES
