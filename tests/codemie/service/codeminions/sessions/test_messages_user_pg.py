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

"""The recorded user message cases re-run on PostgreSQL; need an isolated PostgreSQL database.

On sqlite the harness runs the two answers' transactions in turn; here they truly race and the event counter row
lock is what lets only one of them pass. Bodies and fixtures other than ``engine`` come from the sqlite module.
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text

from tests.codemie.service.codeminions.sessions import test_messages_user as cases

pytestmark = [
    pytest.mark.asyncio,  # the imported async cases do not carry the asyncio mark of their own module
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
]


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], pool_size=10)
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_messages_user_pg'))"))
        for table in cases.TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


events = cases.events
sessions = cases.sessions
sid = cases.sid

test_user_message_ordinal_below_agent_event_during_deliver = (
    cases.test_user_message_ordinal_below_agent_event_during_deliver
)
test_concurrent_answers_one_question_closed = cases.test_concurrent_answers_one_question_closed
test_an_answer_naming_any_open_id_is_admitted = cases.test_an_answer_naming_any_open_id_is_admitted
test_a_snapshot_listing_an_answered_id_does_not_reopen_it = (
    cases.test_a_snapshot_listing_an_answered_id_does_not_reopen_it
)
test_the_check_under_the_lock_refuses_a_closed_id = cases.test_the_check_under_the_lock_refuses_a_closed_id
test_answer_to_another_question_closed_and_writes_nothing = (
    cases.test_answer_to_another_question_closed_and_writes_nothing
)
