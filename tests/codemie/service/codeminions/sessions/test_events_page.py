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

"""The events page (``SessionMessages.events``): ordered by ordinal across both origins, ordinal-only cursor.

The bodies and the ``events``/``sessions``/``sid`` fixtures are reused by ``test_events_page_pg.py``.
"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from codemie.service.codeminions.sessions.events import append_backend_event_in
from codemie.service.codeminions.sessions.messages import (
    InvalidCursor,
    SessionMessages,
    decode_cursor,
    encode_cursor,
)
from codemie.service.codeminions_chat.user_sessions import user_event
from tests.codemie.service.codeminions.sessions import test_events_append as base

engine = base.engine
events = base.events
sessions = base.sessions
sid = base.sid


def _b64(value: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


def _host(seq: int) -> dict:
    return {"seq": seq, "time": "2026-11-19T10:00:00Z", "kind": "agent.message", "source": "agent", "payload": {}}


def _messages(sessions, events) -> SessionMessages:
    return SessionMessages(sessions, events, MagicMock(), MagicMock())


def _gateway(events, sid: str, kind: str = "approval.requested") -> None:
    with events.unit_of_work() as db:
        append_backend_event_in(db, sid, kind, {"parent_id": None}, events=events)
        db.commit()


def _walk(messages: SessionMessages, sid: str, limit: int, cursor: str | None = None) -> list[tuple[str, int, int]]:
    seen = []
    for _ in range(50):
        page = messages.events(sid, cursor, limit)
        seen.extend((e.origin, e.generation, e.seq) for e in page.events)
        cursor = page.next
        if cursor is None:
            return seen
    raise AssertionError("paging did not end")


def test_cursor_round_trips_the_ordinal_alone():
    cursor = encode_cursor(42)

    assert json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))) == [42]
    assert decode_cursor(cursor) == 42
    assert decode_cursor(encode_cursor(0)) == 0


@pytest.mark.parametrize(
    "cursor",
    [
        "!!!",  # not base64
        "bm90LWpzb24",  # not JSON
        _b64([1, 2]),  # the old (generation, seq) form
        _b64([]),
        _b64([-1]),
        _b64(["1"]),
        _b64([1.5]),
        _b64([True]),
        _b64([1, 2, 3]),
        _b64(7),
        _b64({"ordinal": 1}),
    ],
)
def test_malformed_cursors_are_invalid(cursor):
    with pytest.raises(InvalidCursor):
        decode_cursor(cursor)


def test_page_interleaves_host_and_gateway_rows_by_ordinal(sessions, events, sid):
    events.open_generation(sid, 0, "st-1", 0)
    events.store_events(sid, 1, [_host(1), _host(2)])
    _gateway(events, sid)
    events.store_events(sid, 1, [_host(1), _host(2), _host(3)])
    _gateway(events, sid, "gateway.decision")

    page = _messages(sessions, events).events(sid, None, 50)

    assert [(e.origin, e.seq, e.kind) for e in page.events] == [
        ("host", 1, "agent.message"),
        ("host", 2, "agent.message"),
        ("gateway", 1, "approval.requested"),
        ("host", 3, "agent.message"),
        ("gateway", 2, "gateway.decision"),
    ]
    assert page.next is None


_TOKEN = "glpat-" + "x" * 20
_DECISION = {
    "decision": "allow",
    "url": "https://h/x",
    "parent_id": None,
    "request": {"method": "POST", "body": f"t={_TOKEN}"},
}


def test_admin_events_carry_no_request_preview(sessions, events, sid):
    with events.unit_of_work() as db:
        append_backend_event_in(db, sid, "gateway.decision", _DECISION, events=events)
        db.commit()

    [event] = _messages(sessions, events).events(sid, None, 50).events

    assert event.payload == {"decision": "allow", "url": "https://h/x", "parent_id": None}


def test_owner_events_page_shows_a_stored_raw_token_preview_masked():
    row = SimpleNamespace(ordinal=1, time="2026-11-26T00:00:00Z", kind="gateway.decision", source="gateway")
    row.payload = _DECISION

    shown = user_event(row)

    assert shown.payload["request"] == {"method": "POST", "body": "t=***"}
    assert _DECISION["request"]["body"] == f"t={_TOKEN}"


def test_paging_by_small_pages_sees_every_row_once_in_order(sessions, events, sid):
    events.open_generation(sid, 0, "st-1", 0)
    events.store_events(sid, 1, [_host(1), _host(2)])
    _gateway(events, sid)
    events.store_events(sid, 1, [_host(1), _host(2), _host(3)])

    seen = _walk(_messages(sessions, events), sid, 2)

    assert seen == [("host", 1, 1), ("host", 1, 2), ("gateway", 0, 1), ("host", 1, 3)]


def test_rows_appended_between_pages_are_not_skipped(sessions, events, sid):
    messages = _messages(sessions, events)
    events.open_generation(sid, 0, "st-1", 0)
    events.store_events(sid, 1, [_host(1), _host(2), _host(3)])
    first = messages.events(sid, None, 2)

    _gateway(events, sid)
    events.store_events(sid, 1, [_host(1), _host(2), _host(3), _host(4), _host(5)])
    rest = _walk(messages, sid, 2, first.next)

    seen = [(e.origin, e.generation, e.seq) for e in first.events] + rest
    assert seen == [("host", 1, 1), ("host", 1, 2), ("host", 1, 3), ("gateway", 0, 1), ("host", 1, 4), ("host", 1, 5)]
