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

"""The history page of a read that took a live cursor first (EPMCDME-19144): a reference entry whose input lies beyond
the cursor is left out before the rows are counted and sliced, so the first page is a full page of the messages inside
the snapshot even when a turn wrote newer references between the two reads. Runs on a real PostgreSQL (JSONB); needs
``HOSTED_TEST_DATABASE_URL``."""

from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine, event, text
from sqlmodel import Session

from codemie.rest_api.models.conversation import Conversation
from codemie.service import conversation_service
from codemie.service.conversation import history_materializer
from codemie.service.conversation_service import ConversationService
from codemie.rest_api.models.index import SortOrder

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

KIND = "codeminion"
CHAT = "chat-1"


def _entry(ordinal: int, date: str) -> dict:
    return {
        "role": "User",
        "message": f"m{ordinal}",
        "date": date,
        "history_ref": {"kind": KIND, "ref": f"s-1:{ordinal}"},
    }


@pytest.fixture
def engine(monkeypatch):
    schema = f"slice_{uuid.uuid4().hex[:12]}"
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])

    @event.listens_for(engine, "connect")
    def _search_path(dbapi_connection, _record):
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f"SET search_path TO {schema}")

    with engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        conn.execute(text(f"SET search_path TO {schema}"))
        Conversation.__table__.create(conn)

    @contextmanager
    def own_session(*_args, **_kwargs):
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(conversation_service, "get_session", own_session)
    monkeypatch.setattr(conversation_service, "materialize", lambda messages, conversation: messages)
    yield engine
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    engine.dispose()


def _store(engine, history: list[dict]) -> None:
    with Session(engine) as session:
        session.add(Conversation(id=str(uuid.uuid4()), conversation_id=CHAT, history=[], user_id="u-1"))
        session.commit()
        session.execute(
            text("UPDATE conversations SET history = CAST(:h AS jsonb) WHERE conversation_id = :c"),
            {"h": json.dumps(history), "c": CHAT},
        )
        session.commit()


def _page(page: int = 0, per_page: int = 3):
    conversation, total, _, _ = ConversationService.get_conversation_history_slice(CHAT, page, per_page, SortOrder.DESC)
    return [m.message for m in conversation.history], total


def test_newer_references_do_not_take_slots_of_the_first_page_when_a_cursor_bound_applies(engine):
    # Dates ascend: the last three entries were written after the cursor (position 5) was taken.
    history = [_entry(n, f"2026-01-0{n}T00:00:00+00:00") for n in range(1, 9)]
    _store(engine, history)

    with history_materializer.bounded({KIND: 5}):
        messages, total = _page()

    assert (messages, total) == (["m5", "m4", "m3"], 5)


def test_without_a_bound_the_page_and_its_count_are_unchanged(engine):
    _store(engine, [_entry(n, f"2026-01-0{n}T00:00:00+00:00") for n in range(1, 9)])

    assert _page() == (["m8", "m7", "m6"], 8)


def test_an_entry_that_is_not_a_reference_or_of_an_unbounded_kind_is_never_cut(engine):
    other = {"role": "User", "message": "plain", "date": "2026-01-09T00:00:00+00:00"}
    kept = {**_entry(9, "2026-01-10T00:00:00+00:00"), "history_ref": {"kind": "other", "ref": "x:9"}, "message": "kept"}
    _store(engine, [_entry(1, "2026-01-01T00:00:00+00:00"), other, kept])

    with history_materializer.bounded({KIND: 5}):
        messages, total = _page()

    assert (messages, total) == (["kept", "plain", "m1"], 3)
