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

"""The ``caller_by_actor`` cases re-run on PostgreSQL; need an isolated PostgreSQL database.

Bodies come from the sqlite module; only ``engine`` differs. Rows of each test are deleted afterwards (sessions
cascade to bindings).
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text

from tests.codemie.service.codeminions.sessions import test_callers as cases

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
]


@pytest.fixture
def engine(tag):
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_callers_pg'))"))
        for table in cases.TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    with engine.begin() as conn:
        conn.execute(
            text(f"DELETE FROM {cases.CodeMinionsSession.__tablename__} WHERE user_id = :user_id"),
            {"user_id": f"u-{tag}"},
        )
    engine.dispose()


tag = cases.tag
repository = cases.repository

test_current_binding_gives_the_exact_caller = cases.test_current_binding_gives_the_exact_caller
test_defaults_are_enums_and_empty_tuples = cases.test_defaults_are_enums_and_empty_tuples
test_wrong_uid_null_uid_and_unknown_name_give_none = cases.test_wrong_uid_null_uid_and_unknown_name_give_none
test_ended_binding_gives_none = cases.test_ended_binding_gives_none
test_old_binding_during_replace_gives_none_new_one_resolves = (
    cases.test_old_binding_during_replace_gives_none_new_one_resolves
)
test_two_calls_read_the_database_twice = cases.test_two_calls_read_the_database_twice
