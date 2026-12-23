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

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import Table, func, insert, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection

from codemie_acs.models import acs_decision_event, acs_delegated_use_event, acs_evidence_gap, acs_writer_session
from codemie_acs.repository.decision_log_event import DecisionLogEvent
from codemie_acs.vocabulary import EvidenceGapRule

DATABASE_FILLED_COLUMN: Final = "writer_xact_id"
CONFLICT_KEY: Final = ("occurred_at", "event_id")
EVENT_TABLES: Final[dict[str, Table]] = {
    "decision": acs_decision_event,
    "delegated_use": acs_delegated_use_event,
}


def insert_session(connection: Connection, rule_revision: str, stored_up_to: datetime) -> str:
    now = func.clock_timestamp()
    return connection.execute(
        insert(acs_writer_session)
        .values(started_at=now, rule_revision=rule_revision, last_seen_at=now, last_flush_at=stored_up_to)
        .returning(acs_writer_session.c.id)
    ).scalar_one()


def stamp_session(connection: Connection, session_id: str, stored_up_to: datetime) -> bool:
    result = connection.execute(
        update(acs_writer_session)
        .where(acs_writer_session.c.id == session_id, acs_writer_session.c.stopped_at.is_(None))
        .values(last_seen_at=func.clock_timestamp(), last_flush_at=stored_up_to)
    )
    return result.rowcount == 1


def close_session(connection: Connection, session_id: str) -> None:
    connection.execute(
        update(acs_writer_session)
        .where(acs_writer_session.c.id == session_id, acs_writer_session.c.stopped_at.is_(None))
        .values(stopped_at=func.clock_timestamp())
    )


def limit_waits(connection: Connection, lock_ms: int, statement_ms: int) -> None:
    connection.exec_driver_sql(
        f"SET LOCAL lock_timeout = {int(lock_ms)}; SET LOCAL statement_timeout = {int(statement_ms)}"
    )


def _row(table: Table, event: DecisionLogEvent) -> dict[str, Any]:
    return {
        column.name: getattr(event, column.name) for column in table.columns if column.name != DATABASE_FILLED_COLUMN
    }


def insert_events(connection: Connection, events: Sequence[DecisionLogEvent]) -> None:
    for kind, table in EVENT_TABLES.items():
        rows = [_row(table, event) for event in events if event.table == kind]
        if rows:
            connection.execute(pg_insert(table).on_conflict_do_nothing(index_elements=CONFLICT_KEY), rows)


def insert_gap_row(
    connection: Connection, session_id: str, starts: datetime, ends: datetime, count: int | None
) -> None:
    connection.execute(
        insert(acs_evidence_gap).values(
            rule=EvidenceGapRule.DECISION_LOG_WRITER,
            window_starts_at=starts,
            window_ends_at=ends,
            alarm_at=func.clock_timestamp(),
            writer_session_id=session_id,
            missed_count=count,
        )
    )
