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

"""What a Clear does to the live feed of a CodeMinion chat (EPMCDME-19144): no cursor, old or new, replays a frame of a
cleared turn; the tail position and the state carry the Clear; the pair writer never writes a cleared turn back."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from codemie.service.codeminions import feature
from codemie.service.codeminions_chat.feed_minion_source import MinionFeedDeps, MinionFeedSource
from tests.codemie.service.codeminions_chat.test_feed_minion_source import (
    _CONVERSATION,
    _OWNER,
    _Approvals,
    _chunk,
    _Events,
    _Sessions,
    _session,
    _two_turns,
)


@pytest.fixture(autouse=True)
def flag_on():
    with patch.object(feature, "codeminions_enabled", return_value=True):
        yield


def _cleared_source(reset_seq: int | None, reset_epoch: int = 1) -> MinionFeedSource:
    deps = MinionFeedDeps(
        events=_Events(_two_turns()),
        approvals=_Approvals(),
        sessions=_Sessions([_session(reset_seq=reset_seq, reset_epoch=reset_epoch)]),
        aliases=dict,
    )
    return MinionFeedSource(lambda: deps)


def test_an_old_cursor_before_the_clear_skips_the_cleared_frames():
    page = _cleared_source(reset_seq=6).page(_CONVERSATION, _OWNER, 0, 100)

    assert page.items == []
    assert page.position == 6


@pytest.mark.parametrize(
    "position",
    [pytest.param(1, id="cursor-inside-the-cleared-range"), pytest.param(0, id="entry-opened-after-the-clear")],
)
def test_a_cursor_inside_the_cleared_range_is_lifted_to_the_clear(position):
    page = _cleared_source(reset_seq=3).page(_CONVERSATION, _OWNER, position, 100)

    assert [item.seq for item in page.items] == [5, 6]  # the frames after the Clear (the input at 4 has none)


def test_no_cursor_after_a_clear_starts_after_it_even_when_the_last_entry_is_cleared():
    page = _cleared_source(reset_seq=6).page(_CONVERSATION, _OWNER, None, 100)

    assert page.items == []


def test_the_tail_position_is_never_below_the_clear():
    assert _cleared_source(reset_seq=9).tail_position(_CONVERSATION, _OWNER) == 9
    assert _cleared_source(reset_seq=2).tail_position(_CONVERSATION, _OWNER) == 6


def test_the_state_carries_the_reset_epoch_so_a_connected_tab_reloads_its_history():
    before = _cleared_source(reset_seq=None, reset_epoch=0).page(_CONVERSATION, _OWNER, 0, 1).state
    after = _cleared_source(reset_seq=6, reset_epoch=2).page(_CONVERSATION, _OWNER, 0, 1).state

    assert (before.reset_epoch, after.reset_epoch) == (0, 2)


def test_a_chat_never_cleared_reads_as_it_always_did():
    page = _cleared_source(reset_seq=None, reset_epoch=0).page(_CONVERSATION, _OWNER, 1, 100)

    assert {2, 5, 6} <= {item.seq for item in page.items}


@pytest.mark.parametrize("position", [pytest.param(0, id="reconnect"), pytest.param(4, id="cursor-after-the-clear")])
def test_a_reconnect_after_a_clear_replays_no_frame_of_a_cleared_entry(position):
    # The Clear is marked at 4 (the second input's ordinal); the stopped turn stored 5 and 6 afterwards.
    page = _cleared_source(reset_seq=4).page(_CONVERSATION, _OWNER, position, 100)

    assert page.items == []


def test_a_session_with_no_input_event_is_filtered_by_the_clear_alone():
    rows = [_chunk(2, "a"), _chunk(3, "b")]

    def source(reset_seq):
        deps = MinionFeedDeps(
            events=_Events(rows),
            approvals=_Approvals(),
            sessions=_Sessions([_session(reset_seq=reset_seq, reset_epoch=1 if reset_seq else 0)]),
            aliases=dict,
        )
        return MinionFeedSource(lambda: deps)

    never = source(None).page(_CONVERSATION, _OWNER, 0, 100)
    cleared = source(2).page(_CONVERSATION, _OWNER, 0, 100)

    assert [item.seq for item in never.items] == [2, 3]  # the virtual entry (key 0) of a chat never cleared
    assert cleared.items == []  # the virtual entry is before the Clear
