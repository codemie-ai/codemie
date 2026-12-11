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

"""The pure pairing fold (``pair_openers``): the supersede rule and refused-only inputs; the restart-candidate filter
(``_unsettled``)."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from types import SimpleNamespace

from codemie.repository.codeminions_turn_boundaries import CloseReason, _unsettled, pair_openers
from codemie.service.codeminions.event_kinds import AGENT_TURN_END, MESSAGE_REFUSED, SESSION_STOPPED, USER_MESSAGE


def _message(ordinal: int, message_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        ordinal=ordinal,
        kind=USER_MESSAGE,
        source="user",
        message_id=message_id,
        input_message_id=None,
        approval_id=None,
    )


def _turn_end(ordinal: int, input_message_id: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        ordinal=ordinal,
        kind=AGENT_TURN_END,
        source="agent",
        message_id=None,
        input_message_id=input_message_id,
        approval_id=None,
    )


def _closes(pairing) -> list[tuple[int, int, CloseReason]]:
    return [(item.opener.ordinal, item.ordinal, item.reason) for item in pairing.closed]


def test_named_turn_end_supersedes_earlier_delivered_input():
    rows = [_message(1, "a"), _message(2, "b"), _turn_end(3, "b")]

    pairing = pair_openers(rows, delivery={1: 10, 2: 11})

    assert pairing.open == ()
    assert _closes(pairing) == [(1, 3, CloseReason.SUPERSEDED), (2, 3, CloseReason.TURN_END)]


def test_supersede_follows_delivery_order_not_event_order():
    """AC4: a's event comes first, but its row is delivered after b's (a deferred approval notice)."""
    rows = [_message(1, "a"), _message(2, "b"), _turn_end(3, "b")]

    pairing = pair_openers(rows, delivery={1: 12, 2: 11})

    assert [opener.ordinal for opener in pairing.open] == [1]
    assert _closes(pairing) == [(2, 3, CloseReason.TURN_END)]


def test_no_delivery_ordinal_supersedes_nothing():
    rows = [_message(1, "a"), _message(2, "b"), _turn_end(3, "b")]

    pairing = pair_openers(rows, delivery={1: 10})

    assert [opener.ordinal for opener in pairing.open] == [1]


def test_fifo_turn_end_supersedes_nothing():
    rows = [_message(1, "a"), _message(2, "b"), _message(3, "c"), _turn_end(4, None)]

    pairing = pair_openers(rows, delivery={1: 10, 2: 11, 3: 12})

    assert [opener.ordinal for opener in pairing.open] == [2, 3]
    assert _closes(pairing) == [(1, 4, CloseReason.FIFO)]


def test_refused_opener_closes_at_own_ordinal():
    rows = [_message(1, "a"), _message(2, "b")]

    pairing = pair_openers(rows, refused={1})

    assert [opener.ordinal for opener in pairing.open] == [2]
    assert _closes(pairing) == [(1, 1, CloseReason.REFUSED)]


def test_no_new_arguments_keeps_current_result():
    rows = [_message(1, "a"), _message(2, "b"), _turn_end(3, "b"), _message(4, "c"), _turn_end(5, None)]

    assert pair_openers(rows, delivery=None, refused=()) == pair_openers(rows)
    pairing = pair_openers(rows)
    assert [opener.ordinal for opener in pairing.open] == [4]
    assert _closes(pairing) == [(1, 5, CloseReason.FIFO), (2, 3, CloseReason.TURN_END)]


def _row(ordinal: int, kind: str, generation: int, **names: str | None) -> SimpleNamespace:
    source = "user" if kind == USER_MESSAGE else "agent"
    fields = {"message_id": None, "input_message_id": None, "approval_id": None, **names}
    return SimpleNamespace(ordinal=ordinal, kind=kind, source=source, generation=generation, **fields)


class _CountingRows(Sequence):
    """Rows that count how many times they are iterated."""

    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows
        self.iterations = 0

    def __getitem__(self, index):
        return self._rows[index]

    def __len__(self) -> int:
        return len(self._rows)

    def __iter__(self) -> Iterator[SimpleNamespace]:
        self.iterations += 1
        return iter(self._rows)


def test_unsettled_reads_rows_a_fixed_number_of_times_for_many_candidates():
    """1,000 candidates, each closed by its own turn end: lost, covered and mixed afters, all settled in place."""
    rows: list[SimpleNamespace] = []
    candidates: dict[int, list[int | None]] = {}
    for i in range(1000):
        opener = 2 * i + 1
        rows.append(_row(opener, USER_MESSAGE, 1, message_id=f"m{i}"))
        rows.append(_row(opener + 1, AGENT_TURN_END, 1, input_message_id=f"m{i}"))
        candidates[opener] = [[None], [1], [None, 2]][i % 3]
    counted = _CountingRows(rows)

    assert _unsettled(counted, (), candidates, delivery={}, refused=()) == {}
    assert counted.iterations <= 3


def test_unsettled_keeps_the_candidates_a_restart_can_still_close():
    rows = [
        _row(1, USER_MESSAGE, 0, message_id="a"),
        _row(2, AGENT_TURN_END, 1, input_message_id="a"),  # a: lost, bound 1 -> settled
        _row(3, USER_MESSAGE, 1, message_id="b"),
        _row(4, USER_MESSAGE, 1, message_id="c"),
        _row(5, AGENT_TURN_END, 2),  # b: FIFO -> kept
        _row(6, USER_MESSAGE, 2, message_id="d"),
        _row(7, AGENT_TURN_END, 3, input_message_id="c"),  # c: lost, bound 1 < 3 -> kept
        _row(8, MESSAGE_REFUSED, 3, message_id="d"),  # d: bound 2 < 3 -> kept
        _row(9, USER_MESSAGE, 3, message_id="e"),
        _row(10, AGENT_TURN_END, 3, input_message_id="e"),  # e: bound 3 -> settled
        _row(11, USER_MESSAGE, 3, message_id="f"),  # f: still open -> kept
        _row(12, USER_MESSAGE, 3, message_id="g"),
        _row(13, MESSAGE_REFUSED, 3, message_id="g"),  # g: covered at 3 -> settled
        _row(14, USER_MESSAGE, 3, message_id="h"),
        _row(15, SESSION_STOPPED, 4),  # h: stopped -> kept
    ]
    candidates = {
        1: [None],
        3: [1],
        4: [None],
        6: [3, None],
        9: [None, 4],
        11: [None],
        12: [3],
        14: [2],
    }

    assert _unsettled(rows, (), candidates, delivery={}, refused=()) == {
        3: [1],
        4: [None],
        6: [3, None],
        11: [None],
        14: [2],
    }
