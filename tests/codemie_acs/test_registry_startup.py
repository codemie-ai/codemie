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

from collections.abc import Iterable, Mapping
from typing import Any

import pytest
from sqlalchemy import Connection, select, text
from sqlalchemy.exc import ProgrammingError

from codemie.configs import config
from codemie_acs import bootstrap
from codemie_acs.bootstrap import STARTUP_FAILED_METRIC, is_acs_name
from codemie_acs.legacy.adapter import LIST_ACCESS
from codemie_acs.models import ACS_METADATA
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from tests.codemie_acs.capture import metric_names, statements
from tests.codemie_acs.registry_snapshot import SYNCED_ROWS
from tests.codemie_acs.test_mode_table import LEGACY_TABLE_TRIGGERS

WRITE_VERBS = ("INSERT", "UPDATE", "DELETE")


def _writes(executed: list[str]) -> list[str]:
    return [statement for statement in executed if statement.lstrip().upper().startswith(WRITE_VERBS)]


def _registry_writes(executed: list[str]) -> list[str]:
    return [
        statement
        for statement in _writes(executed)
        if statement.split()[2] in {*SYNCED_ROWS, "acs_system_authority", "acs_registry_revision"}
    ]


def _comparable(rows: Iterable[Mapping[str, Any]]) -> set[frozenset[tuple[str, Any]]]:
    return {frozenset(row.items()) for row in rows}


def _synced_rows(connection: Connection, name: str) -> set[frozenset[tuple[str, Any]]]:
    columns = [ACS_METADATA.tables[name].c[column] for column in SYNCED_ROWS[name](SHIPPED_REGISTRY)[0]]
    return _comparable(connection.execute(select(*columns)).mappings())


def test_startup_steps_write_the_shipped_registry_and_keep_legacy_mode(sync_engine):
    with statements() as first_executed:
        bootstrap.run_startup_steps()

    with sync_engine.connect() as connection:
        synced = {name: _synced_rows(connection, name) for name in SYNCED_ROWS}
        revisions = connection.execute(text("SELECT revision FROM acs_registry_revision")).scalars().all()
        modes = connection.execute(text("SELECT mode FROM acs_mode")).scalars().all()
        triggers = connection.execute(LEGACY_TABLE_TRIGGERS, {"s": config.DEFAULT_DB_SCHEMA}).all()

    assert synced == {name: _comparable(rows(SHIPPED_REGISTRY)) for name, rows in SYNCED_ROWS.items()}
    assert revisions == [SHIPPED_REGISTRY.revision]
    assert [statement.split()[:3] for statement in _registry_writes(first_executed)] == [
        ["INSERT", "INTO", "acs_permission"],
        ["INSERT", "INTO", "acs_type_rule"],
        ["INSERT", "INTO", "acs_operation"],
        ["DELETE", "FROM", "acs_system_authority"],
        ["INSERT", "INTO", "acs_role"],
        ["INSERT", "INTO", "acs_role_permission"],
        ["DELETE", "FROM", "acs_role_permission"],
        ["INSERT", "INTO", "acs_registry_revision"],
    ]
    assert modes == ["legacy"]
    assert [
        (table, trigger, function)
        for table, trigger, function in triggers
        if not is_acs_name(table) and (trigger.startswith("acs_") or function.startswith("acs_"))
    ] == []

    with statements() as executed:
        bootstrap.run_startup_steps()

    assert _registry_writes(executed) == []


def _break_the_sync(sync_engine, *statements_after: str) -> None:
    with sync_engine.begin() as connection:
        connection.execute(text("DROP TABLE acs_registry_revision"))
        for statement in statements_after:
            connection.execute(text(statement))


def _messages(records) -> list[str]:
    return [record.message for record in records]


def test_a_failed_sync_in_legacy_mode_is_logged_and_alarmed_and_startup_goes_on(sync_engine, captured_logs):
    _break_the_sync(sync_engine)

    bootstrap.run_startup_steps()

    assert "acs_startup_steps_failed: mode=legacy, domain=acs" in _messages(captured_logs)
    assert STARTUP_FAILED_METRIC in metric_names(captured_logs)


def test_a_failed_sync_outside_legacy_mode_stops_startup(sync_engine, captured_logs):
    _break_the_sync(sync_engine, f"UPDATE acs_mode SET mode = '{AcsMode.SHADOW}'")

    with pytest.raises(ProgrammingError, match="acs_registry_revision"):
        bootstrap.run_startup_steps()

    assert STARTUP_FAILED_METRIC not in metric_names(captured_logs)


@pytest.mark.parametrize(
    ("statement", "cause"),
    [("DELETE FROM acs_mode", "mode row missing"), ("DROP TABLE acs_mode", "mode read failed")],
)
def test_a_failed_sync_with_an_unreadable_mode_is_treated_as_legacy(sync_engine, captured_logs, statement, cause):
    _break_the_sync(sync_engine, statement)

    bootstrap.run_startup_steps()

    assert f"acs_startup_mode_unreadable: cause={cause}, treated_as=legacy, domain=acs" in _messages(captured_logs)
    assert "acs_startup_steps_failed: mode=legacy, domain=acs" in _messages(captured_logs)


def test_each_legacy_list_filter_covers_a_registered_type():
    assert LIST_ACCESS.keys() <= SHIPPED_REGISTRY.typed
