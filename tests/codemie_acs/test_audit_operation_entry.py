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

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from codemie.clients.postgres import PostgresClient
from codemie.rest_api.security.user import User
from codemie_acs.repository.audit_settings import AuditSettingConflictError, set_audit_operation
from codemie_acs.repository.sqlstate import sqlstate_of
from codemie_acs.service.context import make_context, reset_request_context, set_request_context
from tests.codemie_acs.capture import settings, statements

FIRST = User(id="first", username="first", name="First")
IN_FAILED_TRANSACTION = "25P02"


@pytest.fixture
def engine() -> Engine:
    return PostgresClient.get_engine()


@pytest.fixture
def request_context() -> Iterator[None]:
    token = set_request_context(make_context(FIRST, "corr-1"))
    yield
    reset_request_context(token)


@pytest.fixture
def probe_table(engine) -> str:
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE operation_entry_probe (id integer)"))
    return "operation_entry_probe"


def _uuid4() -> str:
    return str(uuid.uuid4())


def _operation(session: Session) -> tuple[str | None, str | None]:
    seen = settings(session)
    return seen["acs.reason"], seen["acs.origin"]


def test_reason_and_origin_hold_one_value_until_the_end_of_their_transaction_or_savepoint(engine, request_context):
    reason, next_reason = _uuid4(), _uuid4()

    with Session(engine) as session:
        set_audit_operation(session, reason=None, origin="")
        assert _operation(session) == (None, None), "empty arguments"

        with statements() as executed:
            set_audit_operation(session, reason=reason, origin="backfill")
        assert len(executed) == 2
        assert _operation(session) == (reason, "backfill"), "first values"

        set_audit_operation(session, reason=reason, origin="backfill")
        assert _operation(session) == (reason, "backfill"), "same values again"

        session.commit()
        assert _operation(session) == (None, None), "next transaction"

        savepoint = session.begin_nested()
        set_audit_operation(session, reason=reason)
        savepoint.rollback()
        assert _operation(session) == (None, None), "rolled-back savepoint"

        set_audit_operation(session, reason=next_reason)
        assert _operation(session) == (next_reason, None), "different value after the savepoint"


@contextmanager
def _database_errors(engine: Engine) -> Iterator[list[BaseException]]:
    errors: list[BaseException] = []

    def record(context) -> None:
        errors.append(context.original_exception)

    event.listen(engine, "handle_error", record)
    try:
        yield errors
    finally:
        event.remove(engine, "handle_error", record)


def _rows(engine: Engine, table: str) -> list[int]:
    with engine.connect() as connection:
        return list(connection.execute(text(f"SELECT id FROM {table}")).scalars())


def test_a_conflict_the_caller_catches_commits_nothing(engine, request_context, probe_table):
    with Session(engine) as session:
        session.execute(text(f"INSERT INTO {probe_table} VALUES (1)"))
        set_audit_operation(session, reason=_uuid4())
        with _database_errors(engine) as errors, pytest.raises(AuditSettingConflictError):
            set_audit_operation(session, reason=_uuid4())
        with pytest.raises(DBAPIError) as refused:
            session.execute(text(f"INSERT INTO {probe_table} VALUES (2)"))
        assert sqlstate_of(refused.value) == IN_FAILED_TRANSACTION
        session.commit()

    assert len(errors) == 1
    assert "acs_" not in str(errors[0])
    assert _rows(engine, probe_table) == []


def test_a_conflict_in_a_rolled_back_savepoint_keeps_the_first_value_of_the_transaction(
    engine, request_context, probe_table
):
    with Session(engine) as session:
        session.execute(text(f"INSERT INTO {probe_table} VALUES (1)"))
        set_audit_operation(session, origin="backfill")
        savepoint = session.begin_nested()
        with pytest.raises(AuditSettingConflictError):
            set_audit_operation(session, origin="repair")
        savepoint.rollback()
        assert _operation(session) == (None, "backfill")
        session.commit()

    assert _rows(engine, probe_table) == [1]
