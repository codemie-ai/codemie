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

from datetime import UTC, date, datetime

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from codemie_acs.repository.decision_log_partitions import ensure_partitions
from tests.codemie_acs.evidence_rows import add_one_row_to_each_history_table, make_partitions
from tests.codemie_acs.migration_steps import migrate, migration_module

HISTORY_MIGRATION = "acs_history"
TODAY = date(2026, 12, 22)
NEXT_MONTH = date(2027, 1, 2)
ADDED_NEXT_MONTH = "2027_04"
PARTITIONED = ("acs_decision_event", "acs_delegated_use_event")
HISTORY_TABLES = ("acs_history_event", "acs_history_digest", *PARTITIONED)
CHANGED_COLUMN = {"acs_history_digest": "digest"}
ATTACHED_PARTITIONS = text(
    "SELECT p.relname AS parent, c.relname AS partition FROM pg_inherits i "
    "JOIN pg_class c ON c.oid = i.inhrelid JOIN pg_class p ON p.oid = i.inhparent "
    "WHERE p.relname IN ('acs_decision_event', 'acs_delegated_use_event') AND c.relkind = 'r' ORDER BY 2"
)
TRIGGERS = text(
    "SELECT c.relname AS table_name, t.tgname AS name, p.proname AS function, t.tgenabled AS state "
    "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_proc p ON p.oid = t.tgfoid "
    "WHERE NOT t.tgisinternal AND t.tgname LIKE 'acs\\_%'"
)


def _partition_of_this_month(table: str) -> str:
    return f"{table}_{datetime.now(UTC):%Y_%m}"


def _rows(engine: Engine, table: str) -> list[str]:
    with engine.connect() as connection:
        return list(connection.execute(text(f"SELECT to_jsonb(r)::text FROM {table} r ORDER BY 1")).scalars())


def _refused(engine: Engine, statement: str) -> str:
    with pytest.raises(DBAPIError) as refusal, engine.begin() as connection:
        connection.execute(text(statement))
    return str(refusal.value.orig)


def _attached_partitions(engine: Engine) -> list:
    with engine.connect() as connection:
        return list(connection.execute(ATTACHED_PARTITIONS))


def _acs_triggers(engine: Engine) -> list:
    with engine.connect() as connection:
        return list(connection.execute(TRIGGERS))


def _reject_triggers(engine: Engine) -> list:
    return [row for row in _acs_triggers(engine) if row.function == "acs_reject_history_change"]


def test_update_delete_and_truncate_of_history_tables_and_partitions_are_refused(sync_engine: Engine) -> None:
    add_one_row_to_each_history_table(sync_engine)
    before = {table: _rows(sync_engine, table) for table in HISTORY_TABLES}
    partitions = [partition for _parent, partition in _attached_partitions(sync_engine)]
    assert {_partition_of_this_month(table) for table in PARTITIONED} < set(partitions)

    for target in (*HISTORY_TABLES, *partitions):
        column = CHANGED_COLUMN.get(target, "event_type")
        update = _refused(sync_engine, f"UPDATE {target} SET {column} = 'changed'")
        delete = _refused(sync_engine, f"DELETE FROM {target}")
        truncate = _refused(sync_engine, f"TRUNCATE {target}")
        assert "acs_reject_history_change refuses UPDATE on" in update, target
        assert "acs_reject_history_change refuses DELETE on" in delete, target
        assert "acs_reject_history_change refuses TRUNCATE on" in truncate, target

    assert all(len(rows) == 1 for rows in before.values())
    assert {table: _rows(sync_engine, table) for table in HISTORY_TABLES} == before


def test_only_reject_triggers_are_always_enabled(sync_engine: Engine) -> None:
    make_partitions(sync_engine)

    reject = _reject_triggers(sync_engine)
    others = [row for row in _acs_triggers(sync_engine) if row.function != "acs_reject_history_change"]

    assert sorted((row.table_name, row.name) for row in reject) == sorted(
        [(table, f"{table}_reject_change") for table in HISTORY_TABLES]
        + [(partition, f"{parent}_reject_change") for parent, partition in _attached_partitions(sync_engine)]
    )
    assert {row.state for row in reject} == {"A"}
    assert others
    assert {row.state for row in others} == {"O"}


def _relation_exists(engine: Engine, name: str) -> bool:
    with engine.connect() as connection:
        return connection.execute(text("SELECT to_regclass(:name) IS NOT NULL"), {"name": name}).scalar_one()


def test_downgrade_frees_a_detached_partition_and_a_new_upgrade_works(sync_engine: Engine) -> None:
    migration = migration_module(HISTORY_MIGRATION)
    make_partitions(sync_engine)
    detached = _partition_of_this_month("acs_decision_event")
    with sync_engine.begin() as connection:
        connection.execute(text(f"ALTER TABLE acs_decision_event DETACH PARTITION {detached}"))

    migrate(command.downgrade, migration.down_revision)

    assert _acs_triggers(sync_engine) == []
    assert _relation_exists(sync_engine, detached)

    migrate(command.upgrade, migration.revision)

    assert {row.table_name for row in _reject_triggers(sync_engine)} == set(HISTORY_TABLES)


def test_partition_is_not_made_without_its_reject_trigger(sync_engine: Engine) -> None:
    with sync_engine.begin() as connection:
        ensure_partitions(connection, TODAY)
        connection.execute(text("ALTER FUNCTION acs_reject_history_change() RENAME TO acs_refusal_taken_away"))

    with sync_engine.begin() as connection:
        failed = ensure_partitions(connection, NEXT_MONTH)

    assert failed.keys() == {f"{table}_{ADDED_NEXT_MONTH}" for table in PARTITIONED}
    assert not any(_relation_exists(sync_engine, f"{table}_{ADDED_NEXT_MONTH}") for table in PARTITIONED)
