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

"""The contract version a snapshot records, re-run on PostgreSQL; needs an isolated PostgreSQL database.

Bodies come from the sqlite module; only ``engine`` differs. The case that matters most here is the race: a ``hello``
recorded after ``setup_done`` began the snapshot (the begin stores no version; the backend step records it). Tests run
one at a time under an advisory lock; sessions each created are deleted afterwards (everything else cascades).
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text

from codemie.rest_api.models.conversation import Conversation

from tests.codemie.service.codeminions.sessions import test_snapshots as cases

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
]

_SESSIONS = cases.CodeMinionsSession.__tablename__
_OWN = text(f"SELECT id FROM {_SESSIONS} WHERE user_id = :user_id")  # only this module's user: others run alongside
_USER = {"user_id": cases.USER.id}


@pytest.fixture
def engine():
    """The test holds a session-level advisory lock throughout, so concurrent workers never see (or delete) each
    other's sessions: the teardown deletes every session of ``cases.USER`` created since the setup."""
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    lock = engine.connect()
    lock.execute(text("SELECT pg_advisory_lock(hashtext('codeminions_snapshots_version_pg'))"))
    with engine.begin() as conn:
        # the real conversations table first: a shared database must never keep the decisions' key-only stub
        for table in [Conversation.__table__, *cases.TABLES]:
            table.create(conn, checkfirst=True)
        before = set(conn.execute(_OWN, _USER).scalars())
    try:
        yield engine
    finally:
        with engine.begin() as conn:
            created = set(conn.execute(_OWN, _USER).scalars()) - before
            for session_id in created:
                conn.execute(text(f"DELETE FROM {_SESSIONS} WHERE id = :id"), {"id": session_id})
        lock.execute(text("SELECT pg_advisory_unlock(hashtext('codeminions_snapshots_version_pg'))"))
        lock.close()
        engine.dispose()


repo = cases.repo
service = cases.service
snapshots = cases.snapshots

test_a_snapshot_records_its_bindings_version = cases.test_a_snapshot_records_its_bindings_version
test_a_hello_recorded_after_setup_done_reaches_the_snapshot_at_the_backend_step = (
    cases.test_a_hello_recorded_after_setup_done_reaches_the_snapshot_at_the_backend_step
)
