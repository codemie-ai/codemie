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


"""Pure row rules of the outbox delivery (``channel.delivery``)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from codemie.service.codeminions.channel.delivery import orphan_control_row
from codemie.service.codeminions.channel.outbox import AGENT_KIND, CHECKPOINT_KIND, INTERRUPT_KIND, STOP_KIND

SESSION = SimpleNamespace(step_message_id="live-step")


def _row(kind: str, snapshot_id: str | None = None, message_id: str = "m-1") -> SimpleNamespace:
    return SimpleNamespace(kind=kind, snapshot_id=snapshot_id, message_id=message_id, payload={})


@pytest.mark.parametrize("kind", [CHECKPOINT_KIND, STOP_KIND, INTERRUPT_KIND])
def test_a_control_or_interrupt_row_whose_snapshot_is_gone_is_an_orphan(kind):
    """CR-007: a ``session.interrupt`` row whose snapshot was deleted is lost like its checkpoint, never left
    ``pending`` for ever."""
    assert orphan_control_row(SESSION, _row(kind)) is True


@pytest.mark.parametrize(
    "row",
    [
        _row(INTERRUPT_KIND, snapshot_id="snap-1"),
        _row(INTERRUPT_KIND, message_id="live-step"),
        _row(AGENT_KIND),
    ],
)
def test_a_row_with_its_snapshot_the_live_step_or_another_kind_is_no_orphan(row):
    assert orphan_control_row(SESSION, row) is False
