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

from datetime import date
from typing import Final

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from codemie_acs.repository.schema_sql import SCHEMA_PLACEHOLDER, render
from codemie_acs.repository.sqlstate import sqlstate_of

PARTITIONED_TABLES: Final = ("acs_decision_event", "acs_delegated_use_event")
MONTHS_AHEAD: Final = 3

PARTITIONS = text(
    "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
    "WHERE i.inhparent = ANY (CAST(:parents AS regclass[]))"
)


def _add_months(first_of_month: date, months: int) -> date:
    index = first_of_month.year * 12 + first_of_month.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _partition_name(table: str, month: date) -> str:
    return f"{table}_{month:%Y_%m}"


def _existing_partitions(connection: Connection) -> set[str]:
    parents = [render(f"{SCHEMA_PLACEHOLDER}.{table}") for table in PARTITIONED_TABLES]
    return set(connection.execute(PARTITIONS, {"parents": parents}).scalars())


def _create_statement(table: str, month: date):
    following = _add_months(month, 1)
    return text(
        render(
            f"CREATE TABLE {SCHEMA_PLACEHOLDER}.{_partition_name(table, month)} "
            f"PARTITION OF {SCHEMA_PLACEHOLDER}.{table} "
            f"FOR VALUES FROM ('{month:%Y-%m-%d} 00:00:00+00') TO ('{following:%Y-%m-%d} 00:00:00+00')"
        )
    )


def _reject_change_statements(table: str, month: date):
    partition = f"{SCHEMA_PLACEHOLDER}.{_partition_name(table, month)}"
    trigger = f"{table}_reject_change"
    return (
        text(
            render(
                f"CREATE OR REPLACE TRIGGER {trigger} BEFORE UPDATE OR DELETE OR TRUNCATE ON {partition} "
                f"FOR EACH STATEMENT EXECUTE FUNCTION {SCHEMA_PLACEHOLDER}.acs_reject_history_change()"
            )
        ),
        text(render(f"ALTER TABLE {partition} ENABLE ALWAYS TRIGGER {trigger}")),
    )


def _create(connection: Connection, table: str, month: date) -> None:
    connection.execute(_create_statement(table, month))
    for statement in _reject_change_statements(table, month):
        connection.execute(statement)


def ensure_partitions(connection: Connection, today: date) -> dict[str, str | None]:
    existing = _existing_partitions(connection)
    failed: dict[str, str | None] = {}
    for table in PARTITIONED_TABLES:
        for offset in range(MONTHS_AHEAD + 1):
            month = _add_months(today.replace(day=1), offset)
            name = _partition_name(table, month)
            if name in existing:
                continue
            try:
                with connection.begin_nested():
                    _create(connection, table, month)
            except DBAPIError as error:
                failed[name] = sqlstate_of(error)
    return failed
