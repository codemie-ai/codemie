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

"""The session state table: which transitions the guarded updates may perform (spec "State machine"), and the
lifecycle step table: which step kinds may be live in each state and what each kind's step does."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from codemie.rest_api.models.codeminions import SessionState as State
from codemie.service.codeminions.channel.outbox import CHECKPOINT_KIND, STOP_KIND

ALLOWED: dict[State, frozenset[State]] = {
    State.STARTING: frozenset({State.WORK, State.STOPPING, State.FAILED}),
    State.WORK: frozenset({State.SUSPENDING, State.STOPPING, State.FAILED, State.RESUMING}),
    State.SUSPENDING: frozenset({State.SUSPENDED, State.WORK, State.FAILED}),
    State.SUSPENDED: frozenset({State.RESUMING, State.STOPPING, State.FAILED}),
    State.RESUMING: frozenset({State.WORK, State.FAILED}),
    State.STOPPING: frozenset({State.STOPPED, State.FAILED, State.WORK}),
    State.STOPPED: frozenset({State.RESUMING}),
    State.FAILED: frozenset({State.RESUMING}),
}


@dataclass(frozen=True)
class StepKindTraits:
    """What a step of one kind does: ``owns_snapshot`` - the step is a snapshot's (it has a ``taking`` row);
    ``clock_from_send`` - its deadline counts from the accepted send of its control message, not from its begin."""

    owns_snapshot: bool
    clock_from_send: bool


_NO_STEP: frozenset[str] = frozenset()

# Which step kinds may be live in each state: where the begin writers may begin them. ``begin_snapshot`` begins a
# checkpoint step in ``starting`` (setup's phase switch, which lands it in ``work``), ``work``, ``suspending`` or
# ``stopping``; ``begin_stop_step`` swaps it for the stop step in ``stopping``. Never a step in ``stopped``/``failed``.
STEP_KINDS_BY_STATE: Mapping[State, frozenset[str]] = {
    State.STARTING: frozenset({CHECKPOINT_KIND}),
    State.WORK: frozenset({CHECKPOINT_KIND}),
    State.SUSPENDING: frozenset({CHECKPOINT_KIND}),
    State.SUSPENDED: _NO_STEP,
    State.RESUMING: _NO_STEP,
    State.STOPPING: frozenset({CHECKPOINT_KIND, STOP_KIND}),
    State.STOPPED: _NO_STEP,
    State.FAILED: _NO_STEP,
}

STEP_TRAITS: Mapping[str, StepKindTraits] = {
    CHECKPOINT_KIND: StepKindTraits(owns_snapshot=True, clock_from_send=False),
    STOP_KIND: StepKindTraits(owns_snapshot=False, clock_from_send=True),
}


def allowed(src: State, dst: State) -> bool:
    """True when ``src -> dst`` is an edge of the state machine.

    ``stopped`` and ``failed`` may only be revived via ``resuming`` (same-session restore or continue).
    """
    return dst in ALLOWED[State(src)]
