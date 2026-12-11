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

"""Load record for reading a conversation history that holds 200 CodeMinion entries (EPMCDME-17754, AC9).

Records, with no pass/fail limit on time, the DB statement count and wall time of the ``codeminion`` materializer alone
and of a whole ``Conversation.find_by_id``; there is no cache, every read folds the events. The statement-count
equality between 20 and 200 entries is asserted by the regular ``test_history_load_cost_pg.py``.

Not part of the default run: marked ``performance`` and skipped unless ``HOSTED_TEST_DATABASE_URL`` points to an
isolated PostgreSQL database. Run it with::

    HOSTED_TEST_DATABASE_URL=postgresql://postgres:password@localhost:5432/feed_ctrl_test \\
        poetry run pytest -o addopts=--import-mode=importlib -m performance -s \\
        tests/performance/test_history_materializer_load.py
"""

from __future__ import annotations

import os
import time

import pytest
from sqlalchemy import create_engine, text

from codemie.rest_api.models.codeminions import CodeMinionsBinding
from codemie.rest_api.models.conversation import Conversation
from tests.codemie.codeminions_approval_rows import DECISION_TABLES
from tests.codemie.repository.test_codeminions_event_scan import TABLES as EVENT_TABLES
from tests.codemie.service.codeminions_chat.history_load_support import (
    Statements,
    minion_store,
    remove_chat,
    seed_finished_entries,
    timed_materialize,
)
from tests.codemie.service.codeminions_chat.store_support import TABLES, json_serializer

PG_URL = os.environ.get("HOSTED_TEST_DATABASE_URL")
ENTRIES = 200

pytestmark = [
    pytest.mark.performance,
    pytest.mark.skipif(not PG_URL, reason="HOSTED_TEST_DATABASE_URL is not set (isolated PostgreSQL required)"),
]


@pytest.fixture
def engine():
    engine = create_engine(PG_URL, json_serializer=json_serializer)
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminion_turn_materializer_pg'))"))
        for table in [*TABLES, *EVENT_TABLES, CodeMinionsBinding.__table__, *DECISION_TABLES]:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


def _timed_find(engine, chat: str) -> tuple[int, float]:
    with Statements(engine) as statements:
        started = time.perf_counter()
        history = Conversation.find_by_id(chat).history
        elapsed = time.perf_counter() - started
    assert len(history) == 2 * ENTRIES
    assert history[-1].message == f"a{ENTRIES - 1}"
    return len(statements.seen), elapsed


def test_records_the_read_of_200_entries(engine):
    with minion_store(engine):
        chat, session_id = seed_finished_entries(engine, ENTRIES)
        try:
            history, statements, materializer_seconds = timed_materialize(engine, chat)
            find_statements, find_seconds = _timed_find(engine, chat)
        finally:
            remove_chat(engine, chat, session_id)
    print(  # noqa: T201 - the record is the point
        f"\n{ENTRIES} entries: materializer {len(statements)} statements, {materializer_seconds * 1000:.0f} ms; "
        f"find_by_id {find_statements} statements, {find_seconds * 1000:.0f} ms"
    )
    assert len(history) == 2 * ENTRIES
