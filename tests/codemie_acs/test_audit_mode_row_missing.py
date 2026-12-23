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

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError, ProgrammingError

from codemie.clients.postgres import PostgresClient, get_async_session, get_session
from codemie.rest_api.security.user import User
from codemie_acs.service.audit_values import recorded_time
from codemie_acs.service.context import make_context, reset_request_context, set_request_context
from tests.codemie_acs.capture import NO_OP_WRITE, Logged, settings_at_a_write, settings_at_a_write_async

READER = User(id="reader", username="reader", name="Reader")
UNREADABLE_MODES = {
    "unknown mode": (
        "ALTER TABLE acs_mode DROP CONSTRAINT acs_mode_mode_valid",
        "UPDATE acs_mode SET mode = 'later'",
    ),
    "no row": ("DELETE FROM acs_mode",),
}


def _failures(captured_logs: list[Logged]) -> list[str]:
    return [r.message for r in captured_logs if r.message.startswith("acs_mode_read_failed:")]


def test_an_unreadable_mode_leaves_the_transaction_usable_with_no_epoch(sync_engine, captured_logs):
    for cause, changes in UNREADABLE_MODES.items():
        with sync_engine.begin() as connection:
            for change in changes:
                connection.execute(text(change))
        captured_logs.clear()
        context = make_context(READER, "corr-1")
        token = set_request_context(context)
        try:
            with get_session() as session:
                seen = settings_at_a_write(session)
                recorded = recorded_time(session.connection())
        finally:
            reset_request_context(token)

        assert _failures(captured_logs) == [f"acs_mode_read_failed: cause={cause}, correlation_id=corr-1, domain=acs"]
        assert (seen["acs.actor_id"], seen["acs.subject_id"], seen["acs.epoch"]) == ("reader", "reader", None), cause
        assert context.time.value is None, cause
        assert recorded is None, cause


@pytest.mark.asyncio
async def test_an_sql_error_of_the_mode_read_is_logged_and_breaks_the_transaction(sync_engine, captured_logs):
    with sync_engine.begin() as connection:
        connection.execute(text("ALTER TABLE acs_mode RENAME TO acs_mode_gone"))
    context = make_context(READER, "corr-1")
    token = set_request_context(context)
    try:
        with pytest.raises(ProgrammingError, match="acs_mode"), get_session() as session:
            session.execute(NO_OP_WRITE)
        sync_failures = _failures(captured_logs)
        captured_logs.clear()
        with pytest.raises(ProgrammingError, match="acs_mode"):
            async with get_async_session() as async_session:
                await async_session.execute(NO_OP_WRITE)
    finally:
        reset_request_context(token)

    line = "acs_mode_read_failed: cause=ProgrammingError, sqlstate=42P01, correlation_id=corr-1, domain=acs"
    assert sync_failures == [line]
    assert _failures(captured_logs) == [line]
    assert context.time.value is None


@contextmanager
def _no_mode_table(sync_engine: Engine) -> Iterator[None]:
    with sync_engine.begin() as connection:
        connection.execute(text("ALTER TABLE acs_mode RENAME TO acs_mode_gone"))
    yield
    with sync_engine.begin() as connection:
        connection.execute(text("ALTER TABLE acs_mode_gone RENAME TO acs_mode"))


@pytest.fixture
def reader_context():
    token = set_request_context(make_context(READER, "corr-1"))
    yield
    reset_request_context(token)


def test_a_connection_refuses_a_second_write_after_the_values_could_not_be_set(sync_engine, reader_context):
    engine = PostgresClient.get_engine()
    with engine.connect() as connection:
        with _no_mode_table(sync_engine), pytest.raises(ProgrammingError, match="acs_mode"):
            connection.execute(NO_OP_WRITE)
        with pytest.raises(DBAPIError, match="current transaction is aborted"):
            connection.execute(NO_OP_WRITE)

    assert engine.pool.checkedout() == 0
    with engine.begin() as connection:
        assert settings_at_a_write(connection)["acs.actor_id"] == "reader"


@pytest.mark.asyncio
async def test_an_async_connection_refuses_a_second_write_after_the_values_could_not_be_set(
    sync_engine, reader_context
):
    engine = PostgresClient.get_async_engine()
    async with engine.connect() as connection:
        with _no_mode_table(sync_engine), pytest.raises(ProgrammingError, match="acs_mode"):
            await connection.execute(NO_OP_WRITE)
        with pytest.raises(DBAPIError, match="current transaction is aborted"):
            await connection.execute(NO_OP_WRITE)

    assert engine.pool.checkedout() == 0
    async with engine.begin() as connection:
        assert (await settings_at_a_write_async(connection))["acs.actor_id"] == "reader"
