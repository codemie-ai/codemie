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

"""The lease epoch and ``stale_lease`` tests of ``test_stale_lease`` re-run on PostgreSQL (the lease row is read there
under the owner fence); need an isolated PostgreSQL database."""

from __future__ import annotations

import os

import pytest
from uuid import uuid4

from sqlalchemy import create_engine, text

from tests.codemie.service.codeminions.channel import test_stale_lease as cases
from tests.codemie.service.codeminions.channel.test_hello import TABLES, kms, router  # noqa: F401 - fixtures

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
]


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_stale_lease_pg'))"))
        for table in TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


@pytest.fixture
def world(engine, router):  # noqa: F811 - the fixture above
    """The sqlite module's world on an actor of its own: PostgreSQL keeps every test's rows, and actor names are
    unique."""
    return cases.World(engine, router, actor=f"cm-actor-{uuid4().hex[:12]}")


test_hello_and_messages_carry_the_owner_epoch_in_its_poll_task = (
    cases.test_hello_and_messages_carry_the_owner_epoch_in_its_poll_task
)
test_a_delivery_off_the_poll_task_carries_the_lease_rows_epoch = (
    cases.test_a_delivery_off_the_poll_task_carries_the_lease_rows_epoch
)
test_an_owner_that_dropped_its_lease_sends_nothing = cases.test_an_owner_that_dropped_its_lease_sends_nothing
test_confirmed_stale_lease_on_hello_backs_off_quietly = cases.test_confirmed_stale_lease_on_hello_backs_off_quietly
test_confirmed_stale_lease_on_a_send_leaves_the_row_pending = (
    cases.test_confirmed_stale_lease_on_a_send_leaves_the_row_pending
)
test_impossible_stale_lease_fails_the_session_with_an_alarm = (
    cases.test_impossible_stale_lease_fails_the_session_with_an_alarm
)
