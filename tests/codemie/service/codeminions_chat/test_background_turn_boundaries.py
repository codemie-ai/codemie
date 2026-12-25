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

"""Unit tests for declarative OpenerSpec, host_event pairing, stopped-turn boundaries, and Assistant-only helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from codemie.core.constants import ChatRole
from codemie.repository import codeminions_turn_boundaries as tb
from codemie.repository.codeminions_turn_boundaries import (
    CloseReason,
    Opener,
    Pairing,
    is_boundary,
    openers_of,
    pair_openers,
    turn_ends,
)
from codemie.service.codeminions.event_kinds import (
    AGENT_TURN_END,
    APPROVAL_DECIDED,
    BACKGROUND_TURN_ENDED,
    BACKGROUND_TURN_STARTED,
    SESSION_STOPPED,
    USER_ANSWER,
    USER_MESSAGE,
)
from codemie.service.codeminions_chat.codeminion_turn_materializer import (
    CODEMINION_REF_KIND,
    entry_extents,
    input_ref,
)
from codemie.service.codeminions_chat.history_pairs import _is_missing, _missing_roles, _PairEntry
from codemie.service.codeminions_chat.history_repair import _holds_inputs
from codemie.service.codeminions_chat.turn_end import _turn_started_at


def _row(
    ordinal: int,
    kind: str,
    *,
    source: str = "agent",
    generation: int = 1,
    message_id: str | None = None,
    input_message_id: str | None = None,
    approval_id: str | None = None,
    delivery_id: str | None = None,
    turn_id: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        ordinal=ordinal,
        kind=kind,
        source=source,
        generation=generation,
        message_id=message_id,
        input_message_id=input_message_id,
        approval_id=approval_id,
        delivery_id=delivery_id,
        turn_id=turn_id,
    )


def test_opener_specs_and_expected_roles():
    user_spec = tb.OPENER_SPECS[USER_MESSAGE]
    assert user_spec.origin == "client_outbox"
    assert user_spec.expected_roles == (ChatRole.USER, ChatRole.ASSISTANT)
    assert user_spec.close_on_generation_advance is False
    assert user_spec.queues_behind_open_turn is True

    approval_spec = tb.OPENER_SPECS[APPROVAL_DECIDED]
    assert approval_spec.origin == "client_outbox"
    assert approval_spec.close_on_generation_advance is False
    assert approval_spec.queues_behind_open_turn is False

    bg_spec = tb.OPENER_SPECS[BACKGROUND_TURN_STARTED]
    assert bg_spec.origin == "host_event"
    assert bg_spec.expected_roles == (ChatRole.ASSISTANT,)
    assert bg_spec.close_on_generation_advance is True
    assert bg_spec.queues_behind_open_turn is True

    assert tb.expected_roles(USER_MESSAGE) == (ChatRole.USER, ChatRole.ASSISTANT)
    assert tb.expected_roles(USER_ANSWER) == (ChatRole.USER, ChatRole.ASSISTANT)
    assert tb.expected_roles(None) == (ChatRole.USER, ChatRole.ASSISTANT)
    assert tb.expected_roles(BACKGROUND_TURN_STARTED) == (ChatRole.ASSISTANT,)


def test_host_event_opener_pairs_without_outbox_and_closes_lost():
    # 1. Host-originated background.turn.started (source=="agent") is admitted by openers_of
    #    while a forged user.message from source=="agent" is still rejected.
    rows = [
        _row(1, USER_MESSAGE, source="user", generation=0, message_id="m-1"),
        _row(2, AGENT_TURN_END, source="agent", generation=1, input_message_id="m-1"),
        _row(3, USER_MESSAGE, source="agent", generation=1, message_id="forged"),
        _row(4, BACKGROUND_TURN_STARTED, source="agent", generation=1, delivery_id="del-1"),
        _row(5, BACKGROUND_TURN_ENDED, source="agent", generation=1, delivery_id="del-1"),
    ]
    found = openers_of(rows)
    assert [(o.ordinal, o.kind, o.message_id) for o in found] == [
        (1, USER_MESSAGE, "m-1"),
        (4, BACKGROUND_TURN_STARTED, "del-1"),
    ]

    # 2. Pairs without any outbox rows (empty delivery/refused/closes).
    pairing = pair_openers(rows)
    assert pairing.open == ()
    assert pairing.unmatched == ()
    assert [(c.opener.ordinal, c.ordinal, c.reason) for c in pairing.closed] == [
        (1, 2, CloseReason.TURN_END),
        (4, 5, CloseReason.TURN_END),
    ]

    # 3. Unclosed background.turn.started is NOT closed by a FIFO agent.turn_end (only client_outbox is).
    fifo_rows = [
        _row(1, BACKGROUND_TURN_STARTED, source="agent", generation=1, delivery_id="del-fifo"),
        _row(2, AGENT_TURN_END, source="agent", generation=1, input_message_id=None),
    ]
    fifo_pairing = pair_openers(fifo_rows)
    assert [o.ordinal for o in fifo_pairing.open] == [1]

    # 4. Unclosed background.turn.started closes as CloseReason.LOST on generation advance.
    gen_rows = [
        _row(1, BACKGROUND_TURN_STARTED, source="agent", generation=1, delivery_id="del-lost"),
        _row(10, BACKGROUND_TURN_STARTED, source="agent", generation=2, delivery_id="del-next"),
    ]
    gen_pairing = pair_openers(gen_rows)
    assert [(o.ordinal, o.message_id) for o in gen_pairing.open] == [(10, "del-next")]
    assert [(c.opener.ordinal, c.ordinal, c.reason) for c in gen_pairing.closed] == [
        (1, 10, CloseReason.LOST),
    ]

    # 5. Unclosed background.turn.started closes as CloseReason.STOPPED on session.stopped.
    stopped_rows = [
        _row(1, BACKGROUND_TURN_STARTED, source="agent", generation=1, delivery_id="del-stop"),
        _row(2, SESSION_STOPPED, source="agent", generation=1),
    ]
    stopped_pairing = pair_openers(stopped_rows)
    assert stopped_pairing.open == ()
    assert [(c.opener.ordinal, c.ordinal, c.reason) for c in stopped_pairing.closed] == [
        (1, 2, CloseReason.STOPPED),
    ]

    # 6. Missing or unmatched delivery_id on background.turn.ended falls back to FIFO closing (CR-006).
    fifo_bg_rows = [
        _row(1, BACKGROUND_TURN_STARTED, source="agent", generation=1, delivery_id="del-a"),
        _row(2, BACKGROUND_TURN_STARTED, source="agent", generation=1, delivery_id="del-b"),
        _row(3, BACKGROUND_TURN_ENDED, source="agent", generation=1, delivery_id=None),
        _row(4, BACKGROUND_TURN_ENDED, source="agent", generation=1, delivery_id="del-unknown"),
    ]
    fifo_bg_pairing = pair_openers(fifo_bg_rows)
    assert fifo_bg_pairing.open == ()
    assert fifo_bg_pairing.unmatched == ()
    assert [(c.opener.ordinal, c.ordinal, c.reason) for c in fifo_bg_pairing.closed] == [
        (1, 3, CloseReason.FIFO),
        (2, 4, CloseReason.FIFO),
    ]

    # 7. EventMarker carries delivery_id (CR-006).
    from codemie.repository.codeminions_event_repository import EventMarker

    marker = EventMarker("s-1", 4, BACKGROUND_TURN_STARTED, None, None, None, None, None, "del-1")
    assert marker.delivery_id == "del-1"


def test_background_turn_boundaries_and_stopped_turn_billing():
    # background.turn.ended is a boundary; a session.stopped immediately after it is NOT a boundary.
    ended = turn_ends(
        [
            _row(1, USER_MESSAGE, source="user"),
            _row(2, AGENT_TURN_END),
            _row(3, BACKGROUND_TURN_STARTED),
            _row(4, BACKGROUND_TURN_ENDED),
            _row(5, SESSION_STOPPED),
        ]
    )
    assert [r.ordinal for r in ended] == [2, 4]

    # A session.stopped after background.turn.started (mid-background-turn) IS a boundary (so it gets billed).
    stopped_mid = turn_ends(
        [
            _row(1, USER_MESSAGE, source="user"),
            _row(2, AGENT_TURN_END),
            _row(3, BACKGROUND_TURN_STARTED),
            _row(4, SESSION_STOPPED),
        ]
    )
    assert [r.ordinal for r in stopped_mid] == [2, 4]
    assert is_boundary(_row(4, BACKGROUND_TURN_ENDED, turn_id=None)) is True
    assert is_boundary(_row(4, SESSION_STOPPED, turn_id="t-bg")) is True
    assert is_boundary(_row(4, SESSION_STOPPED, turn_id=None)) is False


def test_entry_extents_background_turn_queues_behind_open_turn():
    markers = [
        _row(1, USER_MESSAGE, source="user", message_id="m-1"),
        _row(2, BACKGROUND_TURN_STARTED, delivery_id="del-1"),
        _row(3, AGENT_TURN_END, input_message_id="m-1", turn_id="t-1"),
        _row(5, USER_MESSAGE, source="user", message_id="m-2"),
        _row(6, BACKGROUND_TURN_ENDED, delivery_id="del-1", turn_id="t-bg"),
        _row(8, AGENT_TURN_END, input_message_id="m-2", turn_id="t-2"),
    ]
    pairing = pair_openers(markers, agent_ids={"m-1"})
    spans = entry_extents(markers, pairing)
    by_key = {s.key: s for s in spans}

    # Background turn at 2 queued behind open user.message 1 (closed at 3) -> starts at 4.
    assert by_key[2].start == 4
    assert by_key[2].end == 7
    assert by_key[2].turn_ids == ("t-bg",)

    # User message at 5 queued behind open background turn (closed at 6) -> starts at 7.
    assert by_key[5].start == 7
    assert by_key[5].turn_ids == ("t-2",)


def test_assistant_only_entry_helpers_pairs_repair_and_turn_started_at():
    now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
    later = now + timedelta(minutes=5)
    session = SimpleNamespace(id="s-1", reset_seq=0)

    # _missing_roles emits only ASSISTANT for background.turn.started.
    bg_ref = input_ref("s-1", 3)
    bg_roles = tb.expected_roles(BACKGROUND_TURN_STARTED)
    entries = _missing_roles(bg_ref, {}, _PairEntry("", 1, later), bg_roles)
    assert len(entries) == 1
    assert entries[0].role == ChatRole.ASSISTANT
    assert entries[0].history_index == 1
    assert entries[0].history_ref.ref == bg_ref

    # Once ASSISTANT is held, _is_missing is False (does not demand a USER entry).
    held = {(bg_ref, ChatRole.ASSISTANT): 1}
    assert _is_missing(session, 3, held, set(), bg_roles) is False

    # _holds_inputs recognizes Assistant-only entry as complete when kinds map marks ordinal 3 as BACKGROUND_TURN_STARTED.
    chat = ("c-1", entries, None, "u-1", "a-1", [])
    assert _holds_inputs(chat, "s-1", [3], {3: BACKGROUND_TURN_STARTED}) is True
    assert _holds_inputs(("c-1", [], None, "u-1", "a-1", []), "s-1", [3], {3: BACKGROUND_TURN_STARTED}) is False

    # _turn_started_at falls back to Assistant's own date for Assistant-only entry even after an earlier User+Assistant pair.
    user_ref = SimpleNamespace(kind=CODEMINION_REF_KIND, ref=input_ref("s-1", 1))
    bg_href = SimpleNamespace(kind=CODEMINION_REF_KIND, ref=bg_ref)
    history = [
        SimpleNamespace(role=ChatRole.USER, date=now, history_ref=user_ref, history_index=0),
        SimpleNamespace(role=ChatRole.ASSISTANT, date=now, history_ref=user_ref, history_index=0),
        SimpleNamespace(role=ChatRole.ASSISTANT, date=later, history_ref=bg_href, history_index=1),
    ]
    assert _turn_started_at(history, bg_ref) == later.replace(tzinfo=None)
    assert _turn_started_at(history, input_ref("s-1", 1)) == now.replace(tzinfo=None)


def test_has_foreground_turn_excludes_host_event_opener_unit():
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository

    repo = CodeMinionsSessionRepository()
    bg_only = Pairing(
        open=(Opener(3, BACKGROUND_TURN_STARTED, "del-1", frozenset({"del-1"})),), closed=(), unmatched=()
    )

    class _DummyCtx:
        def __enter__(self):
            return SimpleNamespace()

        def __exit__(self, *args):
            return False

    with (
        patch("codemie.repository.codeminions_session_repository.get_session", return_value=_DummyCtx()),
        patch("codemie.repository.codeminions_session_repository.read_pairing", return_value=bg_only),
    ):
        assert repo.has_foreground_turn("s-1", datetime(2026, 12, 23, 12, 0, 0)) is False


def test_virtual_input_zero_keeps_user_and_assistant_roles_even_when_opening_is_background():
    from codemie.service.codeminions_chat.history_pairs import _pairs

    now = datetime(2026, 12, 23, 12, 0, 0)
    session = SimpleNamespace(id="s-1", task="initial task")
    bg_row = SimpleNamespace(ordinal=1, kind=BACKGROUND_TURN_STARTED, stored_at=now, payload={})
    with (
        patch("codemie.service.codeminions_chat.history_pairs._input_events", return_value=[]),
        patch("codemie.service.codeminions_chat.history_pairs._opening_event", return_value=bg_row),
    ):
        entries = _pairs(SimpleNamespace(), session, [0], {}, 0)
    assert [e.role for e in entries] == [ChatRole.USER, ChatRole.ASSISTANT]


def test_history_repair_detects_and_repairs_unheld_background_turn_end_billing():
    from codemie.repository.codeminions_event_repository import EventMarker
    from codemie.service.codeminions_chat.history_repair import HistoryPairRepair

    bg_ref = input_ref("s-1", 3)
    assistant_only = SimpleNamespace(
        role=ChatRole.ASSISTANT,
        history_ref=SimpleNamespace(kind=CODEMINION_REF_KIND, ref=bg_ref),
        request_id=None,
        turn_ids=[],
    )
    chat = ("c-1", [assistant_only], None, "u-1", "a-1", [])
    markers = [
        EventMarker("s-1", 3, BACKGROUND_TURN_STARTED, None, None, None, None, None, "del-1"),
        EventMarker("s-1", 4, BACKGROUND_TURN_ENDED, "turn-bg-1", None, None, None, None, "del-1"),
    ]
    events = SimpleNamespace(
        markers=lambda sids, kinds: [m for m in markers if m.kind in kinds],
        pairings=lambda sids: {"s-1": Pairing(open=(), closed=(), unmatched=())},
    )
    restored: list[str] = []
    turn_end = SimpleNamespace(
        done_counts=lambda sids: {"s-1": 1},
        repair=lambda sid: None,
        restore_turn_ids=lambda sid: restored.append(sid),
    )
    writer = SimpleNamespace(write=lambda sid, force=False: None)
    repair = HistoryPairRepair(writer, events=events, turn_end=turn_end)
    cand = SimpleNamespace(
        session_id="s-1",
        conversation_id="c-1",
        user_id="u-1",
        assistant_id="a-1",
        last_turn_end_ordinal=4,
        turn_count=1,
    )
    assert repair._dropping_turn_ids([cand], {"c-1": chat}, {"s-1": markers}) == {"s-1"}
    repair.repair_one("s-1")
    assert restored == ["s-1"]
