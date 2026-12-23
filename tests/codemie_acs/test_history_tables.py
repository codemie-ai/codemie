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

from sqlalchemy import text
from sqlalchemy.engine import Engine

from codemie.configs import config
from codemie_acs.service.registry.event_types import TRIGGER_EVENT_TYPES

HISTORY_TABLES = frozenset(
    {
        "acs_mode",
        "acs_project",
        "acs_subject",
        "acs_member",
        "acs_object",
        "acs_grant",
        "acs_assignment",
        "acs_override",
        "acs_role",
        "acs_role_permission",
        "acs_permission",
        "acs_operation",
        "acs_type_rule",
        "acs_system_authority",
    }
)
TRIGGERS_ON_HISTORY_TABLES = text(
    "SELECT c.relname, t.tgname, t.tgenabled, t.tgdeferrable, t.tginitdeferred, t.tgtype & :row_events, p.proname, "
    "encode(t.tgargs, 'escape') "
    "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_proc p ON p.oid = t.tgfoid "
    "WHERE n.nspname = :s AND NOT t.tgisinternal AND t.tgname LIKE 'acs\\_%\\_history' ORDER BY c.relname, t.tgname"
)
ROW_INSERT_DELETE_UPDATE = 1 | 4 | 8 | 16
GAP_RULE_TABLES = ("acs_assignment", "acs_member", "acs_project", "acs_subject")
NO_ARGUMENT = ""
GAP_ARGUMENT = r"gap\000"


def test_history_trigger_sits_on_exactly_the_history_tables(sync_engine: Engine) -> None:
    with sync_engine.connect() as connection:
        triggers = [
            tuple(row)
            for row in connection.execute(
                TRIGGERS_ON_HISTORY_TABLES, {"s": config.DEFAULT_DB_SCHEMA, "row_events": ROW_INSERT_DELETE_UPDATE}
            )
        ]

    expected = [(table, f"{table}_history", NO_ARGUMENT) for table in HISTORY_TABLES] + [
        (table, f"{table}_gap_history", GAP_ARGUMENT) for table in GAP_RULE_TABLES
    ]
    assert triggers == [
        (table, name, "O", True, True, ROW_INSERT_DELETE_UPDATE, "acs_record_history", argument)
        for table, name, argument in sorted(expected)
    ]
    assert {f"acs_{event_type.split('.')[0]}" for event_type in TRIGGER_EVENT_TYPES} == HISTORY_TABLES
