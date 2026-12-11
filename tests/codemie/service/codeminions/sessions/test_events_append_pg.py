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

"""The backend append API cases re-run on PostgreSQL; need an isolated PostgreSQL database.

Bodies and the ``events``/``sessions``/``sid`` fixtures come from the sqlite module; only ``engine`` differs. Each
test's session row is deleted afterwards, which cascades to its bindings, events and counter.
"""

from __future__ import annotations

import asyncio
import os

import pytest
from sqlalchemy import create_engine, text

from codemie.service.codeminions.sessions.events import append_backend_event
from tests.codemie.service.codeminions.sessions import test_events_append as cases

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], pool_size=10)
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_events_append_pg'))"))
        for table in cases.TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


events = cases.events
sessions = cases.sessions
sid = cases.sid

test_two_appends_store_gateway_seqs_one_and_two = cases.test_two_appends_store_gateway_seqs_one_and_two
test_host_and_gateway_events_with_the_same_seq_are_both_stored = (
    cases.test_host_and_gateway_events_with_the_same_seq_are_both_stored
)
test_non_gateway_kinds_and_event_rejected_are_refused = cases.test_non_gateway_kinds_and_event_rejected_are_refused
test_unknown_session_raises_session_not_found = cases.test_unknown_session_raises_session_not_found
test_schema_invalid_envelope_is_refused = cases.test_schema_invalid_envelope_is_refused
test_payload_over_event_max_bytes_is_refused = cases.test_payload_over_event_max_bytes_is_refused
test_unserved_binding_version_raises_contract_not_served = (
    cases.test_unserved_binding_version_raises_contract_not_served
)
test_revoked_and_stopped_sessions_still_accept_appends = cases.test_revoked_and_stopped_sessions_still_accept_appends
test_append_in_rolled_back_with_its_caller_leaves_no_row = (
    cases.test_append_in_rolled_back_with_its_caller_leaves_no_row
)
test_append_in_does_not_commit_and_commits_with_its_caller = (
    cases.test_append_in_does_not_commit_and_commits_with_its_caller
)
test_concurrent_appends_store_consecutive_seqs = cases.test_concurrent_appends_store_consecutive_seqs


@pytest.mark.asyncio
async def test_many_concurrent_appends_store_gap_free_seqs(engine, events, sid):
    stored = await asyncio.gather(
        *(append_backend_event(sid, "approval.requested", {"parent_id": None}, events=events) for _ in range(8))
    )

    assert sorted(e.seq for e in stored) == list(range(1, 9))
    assert len({r.ordinal for r in cases._rows(engine, sid)}) == 8
