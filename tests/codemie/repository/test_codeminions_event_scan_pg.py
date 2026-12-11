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

"""The ``tool_call_ordinals`` JSONB query re-run on PostgreSQL; needs an isolated PostgreSQL database.

The body and the ``repo``/``sid`` fixtures come from the sqlite scan module, where ``jsonb_typeof`` is a stand-in
UDF; here it runs on a real JSONB column with the partial tool-call index. Missing tables are created (an already
migrated database is used as is), and each test's session row is deleted afterwards, which cascades to its events.
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text

from tests.codemie.repository import test_codeminions_event_scan as cases

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_event_scan_pg'))"))
        for table in cases.TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


repo = cases.repo
sid = cases.sid

test_tool_call_ordinals_min_per_id = cases.test_tool_call_ordinals_min_per_id
