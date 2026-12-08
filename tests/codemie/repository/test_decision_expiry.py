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

"""The decision expiry rule on the database clock: one read carrying the database time, and the rule's Python and SQL
forms agreeing."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import event, select
from sqlmodel import Session, SQLModel

from codemie.core.lease import db_now
from codemie.repository.decision_expiry import lapsed, lapsed_sql, read_at_db_time
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource, DecisionState
from tests.codemie.decision_rows import DECISION_TABLES
from tests.codemie.decision_clock import real_utcnow
from tests.codemie.sqlite_harness import constrained_sqlite_engine

_D = ConversationDecision


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=DECISION_TABLES)
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO conversations (id) VALUES ('c-1')")
    yield engine
    engine.dispose()


def _approved(key: str, expires_in: timedelta) -> ConversationDecision:
    now = real_utcnow()
    return ConversationDecision(
        conversation_id="c-1",
        group_id=key,
        source=DecisionSource.ASSISTANT,
        action="write_file",
        subject={"path": key},
        subject_key=key,
        state=DecisionState.APPROVED,
        decided_by="u",
        decided_at=now,
        expires_at=now + expires_in,
    )


def test_the_read_returns_the_database_time_and_no_rows_in_one_statement(engine):
    statements = []
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))

    with Session(engine) as db:
        read = read_at_db_time(db, lambda now: [_D.conversation_id == "c-1"], order_by=[_D.created_at])

    assert read.rows == []
    assert abs((read.db_now - real_utcnow()).total_seconds()) < 5
    assert len([s for s in statements if s.lstrip().upper().startswith("SELECT")]) == 1


def test_the_python_and_sql_rules_agree_an_hour_either_side_of_the_database_time(engine):
    rows = [_approved("past", timedelta(hours=-1)), _approved("ahead", timedelta(hours=1))]
    with Session(engine) as db:
        db.add_all(rows)
        db.commit()
        read = read_at_db_time(db, lambda now: [_D.conversation_id == "c-1"], order_by=[_D.subject_key])
        in_sql = set(db.execute(select(_D.subject_key).where(lapsed_sql(db_now("sqlite")))).scalars())

    in_python = {row.subject_key for row in read.rows if lapsed(row, read.db_now)}
    assert in_python == in_sql == {"past"}


def test_judging_an_approval_with_an_expiry_needs_a_time():
    with pytest.raises(ValueError):
        lapsed(_approved("t", timedelta(hours=1)), None)


def test_a_pending_row_needs_no_time():
    row = _approved("t", timedelta(hours=1))
    row.state = DecisionState.PENDING
    assert lapsed(row, None) is False
