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

"""The outbox delivery predicate and message-id derivations (spec "Outbox")."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from codemie.rest_api.models.codeminions import SessionState, SnapshotStep
from codemie.service.codeminions.channel.outbox import (
    CHECKPOINT_KIND,
    CONTROL_KINDS,
    INTERRUPT_KIND,
    LOST_ON_MOVE,
    STOP_KIND,
    agent_message,
    agent_message_id,
    approval_message_id,
    control_message_id,
    deliverable,
    interrupt_message_id,
)

NOW = datetime(2026, 1, 1)


def _session(state, marker=None, step=None, step_kind=None, step_message_id=None):
    """A session; a marker begins its checkpoint step, whose live message is the snapshot's control message."""
    if marker is not None:
        step_kind, step_message_id = CHECKPOINT_KIND, control_message_id(marker)
    return SimpleNamespace(
        state=state,
        snapshot_in_progress=marker,
        snapshot_step=step,
        step_kind=step_kind,
        step_message_id=step_message_id,
    )


def _binding(claimed=True, hello_due=False):
    return SimpleNamespace(claimed_at=NOW if claimed else None, hello_due=hello_due)


def _row(snapshot_id=None, kind=None, message_id=None):
    """A row; a snapshot's row is its control message unless told otherwise."""
    if snapshot_id is not None:
        kind = kind or CHECKPOINT_KIND
        message_id = message_id or control_message_id(snapshot_id)
    return SimpleNamespace(
        snapshot_id=snapshot_id, kind=kind or "session.message", message_id=message_id or "m-1", payload={}
    )


ALL_STATES = list(SessionState)


@pytest.mark.parametrize("state", ALL_STATES)
def test_deliverable_is_keyed_on_the_rows_snapshot(state):
    plain = _row()
    control = _row("snap-1")
    free = _session(state)
    # no-snapshot row: only starting/work, and only with no marker
    assert deliverable(free, _binding(), plain) is (state in (SessionState.STARTING, SessionState.WORK))
    # control row without a marker is never deliverable
    assert deliverable(free, _binding(), control) is False
    # marker in step host: the snapshot's own row goes, whatever the state; a plain row does not
    host = _session(state, "snap-1", SnapshotStep.HOST)
    assert deliverable(host, _binding(), control) is True
    assert deliverable(host, _binding(), plain) is False
    assert deliverable(host, _binding(), _row("snap-2")) is False
    # marker in step backend: nothing is sent
    backend = _session(state, "snap-1", SnapshotStep.BACKEND)
    assert deliverable(backend, _binding(), control) is False
    assert deliverable(backend, _binding(), plain) is False


@pytest.mark.parametrize("binding", [_binding(claimed=False), _binding(hello_due=True)])
def test_nothing_is_deliverable_on_an_unclaimed_binding_or_with_a_hello_due(binding):
    assert deliverable(_session(SessionState.WORK), binding, _row()) is False
    host = _session(SessionState.SUSPENDING, "snap-1", SnapshotStep.HOST)
    assert deliverable(host, binding, _row("snap-1")) is False


@pytest.mark.parametrize("kind", sorted(CONTROL_KINDS))
@pytest.mark.parametrize("state", [SessionState.STARTING, SessionState.WORK])
def test_deliverable_refuses_a_control_kind_row_with_no_live_step(state, kind):
    """A control message goes only as the live step's message: with no step it never goes as a free row."""
    assert deliverable(_session(state), _binding(), _row(kind=kind, message_id="ctl-1")) is False


def test_the_live_steps_own_message_goes_in_phase_host_with_no_snapshot():
    """The stop step has no marker and no snapshot row: its control message goes because it is the step's message."""
    stop = _row(kind=STOP_KIND, message_id="stop-1")
    host = _session(SessionState.STOPPING, step=SnapshotStep.HOST, step_kind=STOP_KIND, step_message_id="stop-1")
    assert deliverable(host, _binding(), stop) is True
    assert deliverable(host, _binding(), _row(kind=STOP_KIND, message_id="stop-0")) is False
    assert deliverable(host, _binding(), _row()) is False
    backend = _session(SessionState.STOPPING, step=SnapshotStep.BACKEND, step_kind=STOP_KIND, step_message_id="stop-1")
    assert deliverable(backend, _binding(), stop) is False


def test_message_ids_are_stable_and_never_collide():
    assert agent_message_id("x") == agent_message_id("x")
    ids = {agent_message_id("x"), control_message_id("x"), approval_message_id("x")}
    assert len(ids) == 3


def test_lost_on_move_kinds():
    assert {"session.answer", "session.approval", INTERRUPT_KIND} == LOST_ON_MOVE
    assert INTERRUPT_KIND == "session.interrupt"


def test_interrupt_ids_are_stable_and_in_their_own_namespace():
    assert interrupt_message_id("c-1") == interrupt_message_id("c-1")
    assert interrupt_message_id("c-1") != interrupt_message_id("c-2")
    assert interrupt_message_id("c-1") not in {control_message_id("c-1"), agent_message_id("c-1")}


def _interrupt_row(checkpoint_message_id):
    return _row(kind=INTERRUPT_KIND, message_id=interrupt_message_id(checkpoint_message_id))


def test_interrupt_is_deliverable_only_for_the_live_attempt_in_phase_host():
    live = _session(SessionState.STOPPING, step=SnapshotStep.HOST, step_kind=CHECKPOINT_KIND, step_message_id="c-2")
    assert deliverable(live, _binding(), _interrupt_row("c-2")) is True
    # an older attempt's interrupt (the original, after a busy retry) is not deliverable
    assert deliverable(live, _binding(), _interrupt_row("c-1")) is False
    backend = _session(
        SessionState.STOPPING, step=SnapshotStep.BACKEND, step_kind=CHECKPOINT_KIND, step_message_id="c-2"
    )
    assert deliverable(backend, _binding(), _interrupt_row("c-2")) is False
    no_id = _session(SessionState.STOPPING, step=SnapshotStep.HOST, step_kind=CHECKPOINT_KIND, step_message_id=None)
    assert deliverable(no_id, _binding(), _interrupt_row("c-2")) is False


@pytest.mark.parametrize("state", [SessionState.WORK, SessionState.STARTING])
def test_interrupt_is_never_a_free_row(state):
    assert deliverable(_session(state), _binding(), _interrupt_row("c-1")) is False


@pytest.mark.parametrize("binding", [_binding(claimed=False), _binding(hello_due=True)])
def test_interrupt_needs_a_claimed_binding_with_no_hello_due(binding):
    live = _session(SessionState.STOPPING, step=SnapshotStep.HOST, step_kind=CHECKPOINT_KIND, step_message_id="c-2")
    assert deliverable(live, binding, _interrupt_row("c-2")) is False


def test_agent_message_carries_the_task_under_the_binding_id():
    message = agent_message("b-1", "fix the build", 0)

    assert (message.kind, message.payload, message.message_id) == (
        "session.agent",
        {"content": [{"type": "text", "text": "fix the build"}], "options": {}},
        agent_message_id("b-1"),
    )


def test_row_written_while_resuming_delivered_after_hello():
    """A message accepted while the session wakes (AC6) waits: ``resuming`` with the new binding not yet claimed holds
    it; once the ``hello`` claims the binding and the session is in ``work`` it goes (AC9)."""
    row = _row()

    assert deliverable(_session(SessionState.RESUMING), _binding(claimed=False), row) is False
    assert deliverable(_session(SessionState.RESUMING), _binding(hello_due=True), row) is False
    assert deliverable(_session(SessionState.WORK), _binding(), row) is True


def test_message_payloads_carry_text_as_one_typed_part_and_no_option():
    from jsonschema import ValidationError

    from codemie.clients.codeminions_contract import contract as contract_module
    from codemie.service.codeminions.channel.answers import contract_for
    from codemie.service.codeminions.channel.outbox import text_content

    payload = text_content("fix the build")

    assert payload == {"content": [{"type": "text", "text": "fix the build"}], "options": {}}
    contract = contract_for(contract_module.current())
    contract.check_payload("session.message", payload)
    contract.check_payload("session.agent", payload)
    with pytest.raises(ValidationError):
        contract.check_payload("session.message", {"text": "fix the build"})
