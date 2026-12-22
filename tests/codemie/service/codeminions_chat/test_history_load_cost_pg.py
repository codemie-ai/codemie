# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""AC9: expanding the history of a chat with 200 CodeMinion entries costs a constant number of DB statements, the same
as with 20, with no cache: the sessions, the markers, the turn pairing (two queries per session), the visible events,
then the decided approvals and the tagged tool calls in one query each. Real PostgreSQL (``HOSTED_TEST_DATABASE_URL``); run with ``-s`` to see the record."""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text

from codemie.core.constants import ChatRole
from codemie.rest_api.models.codeminions import CodeMinionsBinding, CodeMinionsOutboxMessage
from tests.codemie.codeminions_approval_rows import DECISION_TABLES
from tests.codemie.repository.test_codeminions_event_scan import TABLES as EVENT_TABLES
from tests.codemie.service.codeminions_chat.history_load_support import (
    minion_store,
    remove_chat,
    seed_finished_entries,
    timed_materialize,
)
from tests.codemie.service.codeminions_chat.store_support import TABLES, json_serializer

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

# sessions, markers, the turn pairing (its rule rows and outbox rows), visible events, approvals by id, tool-call
# ordinals of the page's tagged children and, apart, those of the entry's tool steps (the late-frame homes); an alias
# lookup would be the ninth.
_MAX_STATEMENTS = 8


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], json_serializer=json_serializer)
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminion_turn_materializer_pg'))"))
        for table in [
            *TABLES,
            *EVENT_TABLES,
            CodeMinionsBinding.__table__,
            CodeMinionsOutboxMessage.__table__,
            *DECISION_TABLES,
        ]:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


def _expand(engine, entries: int) -> tuple[list[str], float]:
    with minion_store(engine):
        chat, session_id = seed_finished_entries(engine, entries)
        try:
            history, statements, elapsed = timed_materialize(engine, chat)
        finally:
            remove_chat(engine, chat, session_id)
    answers = [message for message in history if message.role == ChatRole.ASSISTANT]
    assert len(answers) == entries
    assert [answer.message for answer in answers] == [f"a{entry}" for entry in range(entries)]
    assert all(answer.request_id and answer.money_spent_pending for answer in answers)
    # one turn per entry, billed once; the first entry also holds the turn its approval decision ran
    assert all(answer.turn_ids == [answer.request_id] for answer in answers[1:])
    assert len(answers[0].turn_ids) == 2
    first_cards = [thought for thought in answers[0].thoughts if thought.id.startswith("apr-")]
    assert [card.message for card in first_cards] == ["Allowed"]  # the decided approval was read
    [tool] = [thought for thought in answers[0].thoughts if thought.id == "agent:tc-0"]  # kept: it has arguments
    assert [child.parent_id for child in tool.children] == ["agent:tc-0"]  # the tag was resolved: nested under it
    return statements, elapsed


def test_200_entries_cost_the_same_constant_statements_as_20(engine):
    small, small_seconds = _expand(engine, 20)
    large, large_seconds = _expand(engine, 200)

    print(  # noqa: T201 - the record is the point
        f"\nmaterializer: 20 entries {len(small)} statements, {small_seconds * 1000:.0f} ms; "
        f"200 entries {len(large)} statements, {large_seconds * 1000:.0f} ms"
    )
    assert len(large) == len(small) <= _MAX_STATEMENTS
    assert not [statement for statement in large if "alias" in statement.lower()]
