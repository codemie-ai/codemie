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

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from codemie.clients.postgres import PostgresClient
from codemie.rest_api.security.user import User
from codemie_acs.service.audit_values import recorded_time
from codemie_acs.service.context import (
    AcsChannel,
    AcsContext,
    AcsTime,
    Subject,
    SubjectType,
    make_anonymous_context,
    make_context,
    reset_request_context,
    set_request_context,
)
from codemie_acs.service.mode import AcsMode
from tests.codemie_acs.capture import settings_at_a_write

READER = User(id="reader", username="reader", name="Reader")
CALLER = User(id="caller", username="caller", name="Caller")
READER_SUBJECT = Subject("reader", SubjectType.USER, READER)


@contextmanager
def _request(context: AcsContext | None) -> Iterator[None]:
    token = set_request_context(context)
    try:
        yield
    finally:
        reset_request_context(token)


def test_the_channel_is_that_of_the_context_and_a_missing_channel_or_correlation_id_is_empty():
    cases = (
        (
            make_context(READER, "corr-1", caller=CALLER, channel=AcsChannel.TEAMS),
            ("caller", "reader", "corr-1", "teams"),
        ),
        (make_anonymous_context("corr-2", stream=False), ("anonymous", "anonymous", "corr-2", "anonymous")),
        (AcsContext(READER_SUBJECT, READER_SUBJECT, correlation_id=None), ("reader", "reader", None, None)),
    )

    for context, expected in cases:
        with _request(context), PostgresClient.get_engine().begin() as connection:
            seen = settings_at_a_write(connection)
        assert (
            seen["acs.actor_id"],
            seen["acs.subject_id"],
            seen["acs.correlation_id"],
            seen["acs.channel"],
        ) == expected


def test_a_reused_connection_holds_the_time_of_its_current_transaction_only():
    filled = AcsTime(AcsMode.ENFORCE, 4, None)
    from_time_part = make_context(READER, "corr-1")
    from_time_part.time.get_or_fill(lambda: filled)
    seen = []

    with PostgresClient.get_engine().connect() as connection:
        for context in (from_time_part, make_context(READER, "corr-2"), None):
            with _request(context), connection.begin():
                settings_at_a_write(connection)
                seen.append(recorded_time(connection))

    assert seen == [filled, AcsTime(AcsMode.LEGACY, 1, None), None]
