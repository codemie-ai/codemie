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

"""The events page tests re-run on PostgreSQL; need an isolated PostgreSQL database."""

from __future__ import annotations

import os

import pytest

from tests.codemie.service.codeminions.sessions import test_events_page as cases
from tests.codemie.service.codeminions.sessions.test_events_append_pg import engine  # noqa: F401  # fixture

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

events = cases.events
sessions = cases.sessions
sid = cases.sid

test_cursor_round_trips_the_ordinal_alone = cases.test_cursor_round_trips_the_ordinal_alone
test_malformed_cursors_are_invalid = cases.test_malformed_cursors_are_invalid
test_page_interleaves_host_and_gateway_rows_by_ordinal = cases.test_page_interleaves_host_and_gateway_rows_by_ordinal
test_paging_by_small_pages_sees_every_row_once_in_order = cases.test_paging_by_small_pages_sees_every_row_once_in_order
test_rows_appended_between_pages_are_not_skipped = cases.test_rows_appended_between_pages_are_not_skipped
