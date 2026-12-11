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

"""The CodeMinions outbox repository tests re-run on PostgreSQL; need an isolated PostgreSQL database.

The bodies and the ``db``/``sid`` fixtures come from the sqlite module; only ``engine`` differs. Every case works on
its own session's rows, so parallel workers do not see each other. One more test is PostgreSQL-only: two concurrent
inserts of one (session, message id) write one row.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, text
from sqlmodel import Session

from codemie.repository import codeminions_outbox_repository as outbox
from tests.codemie.repository import test_codeminions_outbox_repository as cases

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_outbox_repository_pg'))"))
        for table in cases.TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


db = cases.db
sid = cases.sid

test_insert_message_is_idempotent_on_session_and_message_id = (
    cases.test_insert_message_is_idempotent_on_session_and_message_id
)
test_pending_in_order_follows_insertion_and_skips_other_states = (
    cases.test_pending_in_order_follows_insertion_and_skips_other_states
)
test_set_state_counts_an_answered_attempt = cases.test_set_state_counts_an_answered_attempt
test_set_state_moves_only_a_row_in_the_expected_state = cases.test_set_state_moves_only_a_row_in_the_expected_state
test_cover_accepted_covers_only_accepted_rows_up_to_the_ordinal = (
    cases.test_cover_accepted_covers_only_accepted_rows_up_to_the_ordinal
)
test_requeue_after_returns_rows_after_the_checkpoint_to_pending = (
    cases.test_requeue_after_returns_rows_after_the_checkpoint_to_pending
)
test_requeue_after_compares_generation_before_seq = cases.test_requeue_after_compares_generation_before_seq
test_lose_accepted_turns_only_accepted_rows_lost = cases.test_lose_accepted_turns_only_accepted_rows_lost


def test_concurrent_inserts_of_one_message_id_write_one_row(engine, sid):
    def insert(n: int) -> bool:
        with Session(engine) as session:
            written = outbox.insert_message(session, sid, "m-1", "session.message", {"writer": n})
            session.commit()
            return written

    with ThreadPoolExecutor(max_workers=4) as pool:
        written = list(pool.map(insert, range(4)))

    assert written.count(True) == 1
    with Session(engine) as session:
        assert len(outbox.pending_in_order(session, sid)) == 1
