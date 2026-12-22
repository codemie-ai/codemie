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

"""Which outbox rows go to the host, which are dropped, and what an answer does to a row (spec "Outbox", AC7, AC14).

Pure: every function reads only its arguments. ``OutboxHostChannel`` loads the rows and applies the decisions.

- **Read order** (AR-3): the pending rows are read first, then the open binding, then the session. The **live step's
  control message** is the row whose ``message_id`` is the session's ``step_message_id``; it is never lost. A control
  row is lost only when that later session read does not show it as the live step's message, so a step begun (its
  control row written and the session updated in one commit) after the rows were read leaves no row of it among the
  rows, and one begun before is seen by both reads: its control row is held or sent, never lost.
- A row of an **ended snapshot** is never sent: its snapshot is not the session's marker and the snapshot row is no
  longer ``taking`` (or is gone). Only ``begin_snapshot`` sets a marker, always to a freshly inserted row, so a
  snapshot that stopped being the marker never becomes it again.
- A snapshot's **control row** (``session.checkpoint``/``session.stop``) with no snapshot lost its snapshot row (the
  foreign key is ON DELETE SET NULL): only ``begin_snapshot`` writes these kinds, always with the snapshot, so such a
  row must never go as a snapshot-less row.
- A ``session.agent`` row whose id is not the one derived from the open binding belongs to another binding.
- A session that **owes a reset** (``reset_owed``, ``pending_reset``) holds its turn inputs back: while ``reset`` only
  the obligation rows go; while ``start`` only the message that starts the agent (``start_id``). The rule reads the rows
  as of the session row lock, so a late input is just another row behind the obligation.
  The obligation is settled by ids, not by times: ``session.reset.done`` by its ``reset_id`` and ``reset_epoch``,
  ``agent.start`` and ``agent.turn_end`` by the ``input_message_id`` of the start row, a refusal by the id of the row it
  names, a ``hello`` by its ``reset_epoch`` (the transition table, ``pending_reset.TRANSITIONS``). A deadline only ends
  a wait that nothing answered.
- The row sent is the **oldest** pending row for which ``deliverable`` holds, so an older row that may not go yet never
  holds back a newer one that may (a marker's own control row).
- A host **refusal** (a ``4xx`` other than ``409 fenced``/``stream_mismatch`` and ``401``) is terminal; any other
  failure leaves the row ``pending`` for the owner to react to.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from codemie.rest_api.models.codeminions import SnapshotRowState
from codemie.service.codeminions.channel.errors import (
    ChannelError,
    ContractUnsupported,
    HostRefused,
    InvalidRequest,
    MessageTooLarge,
    SeqAhead,
    SeqGap,
)
from codemie.service.codeminions.channel.reset_marks import OWED_START
from codemie.service.codeminions.channel.outbox import (
    AGENT_KIND,
    CONTROL_KINDS,
    INTERRUPT_KIND,
    TURN_INPUT_KINDS,
    agent_message_id,
    deliverable,
    is_owed_interrupt,
)


# 400 invalid_request / contract_unsupported, 413, the 409s other than fenced and stream_mismatch, and any other 4xx
# (HostRefused: a router 403/404/422 the contract does not type). HostMoved (a 401 or another stream), Fenced,
# StreamMismatch, HostUnavailable (a 503, 408 or 429) and protocol errors are not refusals.
_REFUSALS = (InvalidRequest, ContractUnsupported, MessageTooLarge, SeqGap, SeqAhead, HostRefused)


@dataclass(frozen=True)
class DeliveryResult:
    """What one ``deliver`` call did, by message id. ``error`` is the answer that stopped it (the row ``held`` stays
    ``pending``); None when no deliverable row is left. ``message_id`` is set by ``send`` only: the id of the row it
    wrote, which this pass may not have sent (the host was not up; another pass delivers it)."""

    accepted: tuple[str, ...] = ()
    refused: tuple[str, ...] = ()
    lost: tuple[str, ...] = ()
    held: str | None = None
    error: ChannelError | None = None
    message_id: str | None = None  # the row ``send`` wrote (its answers name this id), whenever a pass delivers it


def is_refusal(error: ChannelError) -> bool:
    """True when the host refused the message for good: the row turns ``refused``."""
    return isinstance(error, _REFUSALS)


def is_step_message(session: Any, row: Any) -> bool:
    """True for the live step's control message: ``row.message_id`` is the session's ``step_message_id``."""
    return session.step_message_id is not None and row.message_id == session.step_message_id


def snapshot_ended(session: Any, row: Any, snapshot_state: str | None) -> bool:
    """True when ``row`` belongs to a snapshot that has ended; ``snapshot_state`` is that snapshot row's state (None
    when the row is gone). The live step's message never has."""
    if row.snapshot_id is None or row.snapshot_id == session.snapshot_in_progress or is_step_message(session, row):
        return False
    return snapshot_state != SnapshotRowState.TAKING


def orphan_control_row(session: Any, row: Any) -> bool:
    """True for a control row or a ``session.interrupt`` row with no snapshot (its snapshot row is gone:
    ``snapshot_id`` was set to NULL) that is not the live step's message."""
    snapshot_bound = row.kind in CONTROL_KINDS or row.kind == INTERRUPT_KIND
    return (
        snapshot_bound and row.snapshot_id is None and not is_step_message(session, row) and not is_owed_interrupt(row)
    )


def foreign_agent_row(binding: Any, row: Any, epoch: int = 0) -> bool:
    """True for a ``session.agent`` row that is not the open binding's own in the session's reset ``epoch``."""
    return row.kind == AGENT_KIND and row.message_id != agent_message_id(binding.id, epoch)


def rows_to_lose(
    session: Any, binding: Any, rows: Sequence[Any], snapshot_states: Mapping[str, str | None]
) -> list[Any]:
    """The pending rows that must never be sent: rows of an ended snapshot, control rows whose snapshot row is gone and
    other bindings' ``session.agent``."""
    return [
        row
        for row in rows
        if foreign_agent_row(binding, row, getattr(session, "reset_epoch", 0) or 0)
        or orphan_control_row(session, row)
        or snapshot_ended(session, row, snapshot_states.get(row.snapshot_id) if row.snapshot_id else None)
    ]


def next_deliverable(session: Any, binding: Any, rows: Sequence[Any], start_id: str | None = None) -> Any | None:
    """The oldest of ``rows`` (in ``ordinal`` order) that may be sent now, or None. While the session owes a reset
    (``reset_owed``) a turn input does not go, except the message ``start_id`` that starts the agent once the reset is
    confirmed; an older row that may not go never blocks a newer one."""
    owed = getattr(session, "reset_owed", None)
    for row in rows:
        if (
            owed is not None
            and row.kind in TURN_INPUT_KINDS
            and not (owed == OWED_START and row.message_id == start_id)
        ):
            continue
        if deliverable(session, binding, row):
            return row
    return None
