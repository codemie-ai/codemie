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

import pytest
from sqlalchemy import text, update
from sqlalchemy.orm import Session

from codemie.clients.postgres import PostgresClient
from codemie.rest_api.security.user import User
from codemie_acs.models import acs_mode
from codemie_acs.service.audit_values import changes_nothing
from codemie_acs.service.context import make_context, reset_request_context, set_request_context
from codemie_acs.service.facade import read_time
from tests.codemie_acs.capture import mode_reads, settings, statements

WRITER = User(id="writer", username="writer", name="Writer")
WRITE = text("UPDATE acs_mode SET epoch = epoch")
READS = (
    "SELECT 1",
    "\n  select id from assistants",
    "(SELECT 1) UNION ALL (SELECT 2)",
    "/* route */ SELECT 1",
    "-- route\nSELECT 1",
    "WITH a AS (SELECT 1) SELECT * FROM a",
    "SELECT update_date, deleted FROM assistants",
    "SELECT id FROM assistants FOR UPDATE",
    "SELECT id FROM assistants FOR NO KEY UPDATE SKIP LOCKED",
    "SHOW jit",
    "SET TRANSACTION SNAPSHOT 'x'",
    "SAVEPOINT s",
    "RELEASE SAVEPOINT s",
    "ROLLBACK TO SAVEPOINT s",
)
WRITES = (
    "INSERT INTO a VALUES (1)",
    "update a set b = 1",
    "DELETE FROM a",
    "MERGE INTO a USING b ON true WHEN MATCHED THEN DELETE",
    "WITH a AS (UPDATE b SET c = 1 RETURNING *) SELECT * FROM a",
    "WITH a AS (DELETE FROM b RETURNING *) SELECT * FROM a",
    "SET LOCAL lock_timeout = 1; UPDATE a SET b = 1",
    "SELECT 1; INSERT INTO a VALUES (1)",
    "TRUNCATE a",
    "COPY a FROM STDIN",
    "CALL a()",
    "DO $$ BEGIN END $$",
    "ALTER TABLE a ADD b int",
    "",
)


@pytest.fixture
def request_context() -> Iterator[None]:
    token = set_request_context(make_context(WRITER, "corr"))
    yield
    reset_request_context(token)


@pytest.fixture
def connection(request_context):
    with PostgresClient.get_engine().connect() as opened:
        yield opened


def _set_statements(executed: list[str]) -> list[str]:
    return [s for s in executed if "set_config" in s]


def test_only_a_statement_that_is_surely_a_read_counts_as_one():
    assert [s for s in READS if not changes_nothing(s)] == []
    assert [s for s in WRITES if changes_nothing(s)] == []


def test_a_transaction_that_only_reads_runs_no_audit_statement(connection):
    with statements() as executed:
        connection.execute(text("SELECT 1"))
        connection.execute(text("SELECT mode FROM acs_mode FOR UPDATE"))
        connection.commit()

    assert _set_statements(executed) == []


def test_the_first_write_sets_the_values_and_later_writes_do_not(connection):
    with statements() as executed:
        connection.execute(text("SELECT 1"))
        connection.execute(WRITE)
        connection.execute(WRITE)

    assert len(executed) == 4
    assert len(_set_statements(executed)) == 1
    assert settings(connection)["acs.actor_id"] == "writer"


def test_a_write_after_the_rollback_of_the_savepoint_that_set_the_values_sets_them_again(connection):
    savepoint = connection.begin_nested()
    connection.execute(WRITE)
    savepoint.rollback()
    assert settings(connection)["acs.actor_id"] is None

    connection.execute(WRITE)

    assert settings(connection)["acs.actor_id"] == "writer"


def test_a_savepoint_with_a_failed_write_can_be_rolled_back(connection):
    with pytest.raises(Exception, match="no_such_table"), connection.begin_nested():
        connection.execute(text("INSERT INTO no_such_table VALUES (1)"))

    connection.execute(WRITE)

    assert settings(connection)["acs.actor_id"] == "writer"


def test_an_orm_flush_sets_the_values(request_context):
    with Session(PostgresClient.get_engine()) as session, statements() as executed:
        session.execute(update(acs_mode).values(epoch=acs_mode.c.epoch))
        assert settings(session)["acs.actor_id"] == "writer"

    assert len(_set_statements(executed)) == 1


def test_a_write_uses_the_epoch_that_a_check_read_before_in_its_transaction(sync_engine, monkeypatch):
    token = set_request_context(make_context(WRITER, "corr", stream=True))
    try:
        with PostgresClient.get_engine().begin() as connection:
            monkeypatch.setattr("codemie_acs.service.facade.get_session", lambda: Session(connection))
            before = read_time("site")
            with sync_engine.begin() as other:
                other.execute(text("UPDATE acs_mode SET epoch = epoch + 1"))
            with statements() as executed:
                connection.execute(text("CREATE TEMP TABLE t (x int)"))
            assert settings(connection)["acs.epoch"] == str(before.epoch)
            assert mode_reads(executed) == []
    finally:
        reset_request_context(token)
