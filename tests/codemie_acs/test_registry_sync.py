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

import threading
import time
from dataclasses import replace
from typing import Any

import pytest
from alembic import command
from sqlalchemy import Engine, text

from codemie_acs.service.registry.entries import (
    OperationEntry,
    OperationKey,
    PermissionEntry,
    Registry,
    RoleEntry,
    RolePermissionEntry,
    SystemAuthorityEntry,
)
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from codemie_acs.service.registry.type_rules import TYPE_RULES
from codemie_acs.vocabulary import ObjectType, OperationVerb, PermissionClass, Verb
from tests.codemie_acs.migration_steps import migrate, migration_module

LOCK_WAIT_SECONDS = 10
LOCK_POLL_SECONDS = 0.05
REGISTRY_TABLE_QUERIES = {
    "acs_permission": "SELECT code, class::text, parent_code, display_name, bypasses_sharing, retired_at, "
    "successor_code, type::text, verb::text, xmin::text FROM acs_permission ORDER BY code",
    "acs_type_rule": "SELECT type::text, use_implies_view, xmin::text FROM acs_type_rule ORDER BY type",
    "acs_operation": "SELECT id, name, type::text, permission_code, verb::text, xmin::text FROM acs_operation "
    "ORDER BY name, type",
    "acs_role": "SELECT code, display_name, assign_permission_code, confined, xmin::text FROM acs_role "
    "ORDER BY code",
    "acs_role_permission": "SELECT role_code, permission_code, source::text, xmin::text FROM acs_role_permission "
    "ORDER BY role_code, permission_code, source",
    "acs_system_authority": "SELECT label, operation_id, xmin::text FROM acs_system_authority "
    "ORDER BY label, operation_id",
    "acs_registry_revision": "SELECT revision, synced_at, xmin::text FROM acs_registry_revision",
}
PERMISSION_ROWS = text(
    "SELECT code, class::text, parent_code, display_name, bypasses_sharing, type::text, verb::text "
    "FROM acs_permission ORDER BY code"
)
TYPE_RULE_ROWS = text("SELECT type::text, use_implies_view FROM acs_type_rule ORDER BY type")
OPERATION_ROWS = text(
    "SELECT name, type::text, permission_code, verb::text FROM acs_operation ORDER BY name, type NULLS FIRST"
)
ROLE_ROWS = text("SELECT code, display_name, assign_permission_code, confined FROM acs_role ORDER BY code")
ROLE_PERMISSION_ROWS = text(
    "SELECT role_code, permission_code, source::text FROM acs_role_permission "
    "ORDER BY role_code, permission_code, source"
)
REVISION = text("SELECT revision FROM acs_registry_revision")
SYSTEM_AUTHORITY_ROWS = text(
    "SELECT a.label, o.name, o.type::text FROM acs_system_authority a "
    "JOIN acs_operation o ON o.id = a.operation_id ORDER BY a.label, o.name"
)
SYSTEM_AUTHORITY_TABLE = text("SELECT to_regclass('acs_system_authority')::text")
VIEW_ANY_TYPE_AND_VERB = text("SELECT type::text, verb::text FROM acs_permission WHERE code = 'assistant:view-any'")
INSERT_PROJECTLESS_CONVERSATION = text("INSERT INTO acs_object (type, id) VALUES ('CONVERSATION', 'conversation-1')")
MEMBER_PART_SCHEMA = text(
    "SELECT 'column', table_name || '.' || column_name, is_nullable FROM information_schema.columns "
    "WHERE table_schema = 'codemie' AND ((table_name = 'acs_object' AND column_name = 'project_key') "
    "OR (table_name = 'acs_permission' AND column_name = 'member_part')) "
    "UNION ALL SELECT 'constraint', conname::text, '' FROM pg_constraint "
    "WHERE conname = 'acs_object_project_unless_conversation' ORDER BY 1, 2"
)
ANY_PERMISSION_LINKS = text(
    "SELECT name, any_permission_code FROM acs_operation WHERE any_permission_code IS NOT NULL ORDER BY name"
)
SHIPPED_ANY_LINKS = {
    "background-task.read": "background-task:read-any",
    "conversation-folder.manage": "conversation-folder:manage-any",
    "feedback.read": "feedback:read-any",
    "guardrail.read": "guardrail:manage-any",
    "guardrail.manage": "guardrail:manage-any",
    "personal-integration.delete": "personal-integration:delete-any",
    "project.delete": "project:manage-any",
    "project.transfer-ownership": "project:manage-any",
    "project.manage-members": "project:manage-any",
    "project.manage-model-overrides": "project:manage-any",
    "role.assign-project-admin": "project:manage-any",
    "trigger-setting.delete": "trigger-setting:manage-any",
    "user-preference.manage": "user-preference:manage-any",
}
MEMBER_PART_CODES = text("SELECT code FROM acs_permission WHERE member_part ORDER BY code")
HOLD_REGISTRY_LOCK = text("SELECT pg_advisory_xact_lock(4277075, 1)")
WAITING_REGISTRY_LOCKS = text(
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = 4277075 AND objid = 1 AND NOT granted"
)
INSERT_PERMISSION = text(
    "INSERT INTO acs_permission (code, class, display_name, retired_at) VALUES (:code, 'OBJECT', :name, :retired_at)"
)
INSERT_TYPE_RULE = text("INSERT INTO acs_type_rule (type, use_implies_view) VALUES ('ASSISTANT', :use_implies_view)")
INSERT_OPERATION = text(
    "INSERT INTO acs_operation (name, type, permission_code, verb) VALUES (:name, :type, :permission, :verb)"
)
INSERT_ROLE = text("INSERT INTO acs_role (code, display_name, confined) VALUES (:code, :name, :confined)")
INSERT_ROLE_PERMISSION = text(
    "INSERT INTO acs_role_permission (role_code, permission_code, source) VALUES (:role, :permission, :source)"
)
INSERT_REVISION = text("INSERT INTO acs_registry_revision (revision, synced_at) VALUES (:revision, now())")
RETIRED_AT = "2026-01-01 00:00:00+00"

VIEW = PermissionEntry("p:view", PermissionClass.OBJECT, "View")
ASSISTANT_RULE = replace(
    next(entry for entry in TYPE_RULES if entry.type is ObjectType.ASSISTANT), use_implies_view=True
)
FIRST_REGISTRY = Registry(
    revision=1,
    permissions=(PermissionEntry("p:view:name", PermissionClass.OBJECT, "View name", parent_code="p:view"), VIEW),
    type_rules=(ASSISTANT_RULE,),
    operations=(OperationEntry("read", "p:view", ObjectType.ASSISTANT, OperationVerb.VIEW),),
    roles=(RoleEntry("viewer", "Viewer", assign_permission_code="p:view"),),
    role_permissions=(RolePermissionEntry("viewer", "p:view"),),
    resources=("p", "assistant"),
)
DIFFERENT_REGISTRY = Registry(
    revision=2,
    permissions=(
        PermissionEntry("p:view", PermissionClass.PROJECT, "Changed", bypasses_sharing=True),
        PermissionEntry("p:other", PermissionClass.OBJECT, "Other"),
    ),
    type_rules=(ASSISTANT_RULE,),
    operations=(OperationEntry("read", "p:other", ObjectType.ASSISTANT, OperationVerb.EDIT),),
    roles=(RoleEntry("viewer", "Changed", confined=True), RoleEntry("other", "Other")),
    role_permissions=(RolePermissionEntry("other", "p:other"),),
    resources=("p", "assistant"),
)
HIGHER_REGISTRY = Registry(
    revision=2,
    permissions=(
        PermissionEntry("p:view", PermissionClass.OBJECT, "View", bypasses_sharing=True),
        PermissionEntry("p:view:name", PermissionClass.OBJECT, "View name", parent_code="p:view"),
        PermissionEntry("p:edit", PermissionClass.PROJECT, "Edit all"),
        PermissionEntry("p:keep", PermissionClass.OBJECT, "Keep"),
        PermissionEntry("p:new", PermissionClass.OBJECT, "New"),
    ),
    type_rules=(ASSISTANT_RULE,),
    operations=(
        OperationEntry("read", "p:view", ObjectType.ASSISTANT, OperationVerb.USE),
        OperationEntry("export", "p:edit"),
        OperationEntry("list", "p:view", ObjectType.ASSISTANT, OperationVerb.ANY),
    ),
    roles=(
        RoleEntry("viewer", "Reader", confined=True),
        RoleEntry("editor", "Editor", assign_permission_code="p:edit"),
    ),
    role_permissions=(RolePermissionEntry("viewer", "p:view"), RolePermissionEntry("viewer", "p:new")),
    resources=("p", "assistant"),
)

TEST_LABEL = "test-authority"
READ_KEY = OperationKey("read", ObjectType.ASSISTANT)
EXPORT_KEY = OperationKey("export", None)
AUTHORITY_REGISTRY = replace(
    HIGHER_REGISTRY,
    system_authorities=(
        SystemAuthorityEntry(TEST_LABEL, ("tests/codemie_acs/test_registry_sync.py",), (READ_KEY, EXPORT_KEY)),
    ),
)


def _execute(engine: Engine, statement: Any, rows: list[dict[str, Any]]) -> None:
    with engine.begin() as connection:
        for row in rows:
            connection.execute(statement, row)


def _rows(engine: Engine, statement: Any) -> list[tuple]:
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(statement)]


def _snapshot(engine: Engine) -> dict[str, list[tuple]]:
    return {table: _rows(engine, text(query)) for table, query in REGISTRY_TABLE_QUERIES.items()}


def _seed_revision(engine: Engine, revision: int) -> None:
    _execute(engine, INSERT_REVISION, [{"revision": revision}])


def _seed_first_registry(engine: Engine) -> None:
    _execute(
        engine,
        INSERT_PERMISSION,
        [
            {"code": "p:view", "name": "View", "retired_at": None},
            {"code": "p:edit", "name": "Edit", "retired_at": None},
        ],
    )
    _execute(engine, INSERT_TYPE_RULE, [{"use_implies_view": False}])
    _execute(engine, INSERT_OPERATION, [{"name": "read", "type": "ASSISTANT", "permission": "p:view", "verb": "VIEW"}])
    _execute(engine, INSERT_ROLE, [{"code": "viewer", "name": "Viewer", "confined": False}])
    _execute(engine, INSERT_ROLE_PERMISSION, [{"role": "viewer", "permission": "p:view", "source": "REGISTRY"}])


def _seed_for_higher_revision(engine: Engine) -> None:
    _execute(
        engine,
        INSERT_PERMISSION,
        [
            {"code": "p:view", "name": "View", "retired_at": RETIRED_AT},
            {"code": "p:view:name", "name": "View name", "retired_at": None},
            {"code": "p:edit", "name": "Edit", "retired_at": None},
            {"code": "p:keep", "name": "Keep", "retired_at": None},
            {"code": "p:old", "name": "Old", "retired_at": None},
        ],
    )
    _execute(engine, INSERT_TYPE_RULE, [{"use_implies_view": False}])
    _execute(
        engine,
        INSERT_OPERATION,
        [
            {"name": "read", "type": "ASSISTANT", "permission": "p:view", "verb": "VIEW"},
            {"name": "export", "type": None, "permission": "p:view", "verb": None},
            {"name": "list", "type": "ASSISTANT", "permission": "p:view", "verb": "ANY"},
            {"name": "legacy", "type": "ASSISTANT", "permission": "p:old", "verb": "VIEW"},
        ],
    )
    _execute(
        engine,
        INSERT_ROLE,
        [
            {"code": "viewer", "name": "Viewer", "confined": False},
            {"code": "editor", "name": "Editor", "confined": False},
            {"code": "gone", "name": "Gone", "confined": False},
        ],
    )
    _execute(
        engine,
        INSERT_ROLE_PERMISSION,
        [
            {"role": "viewer", "permission": "p:view", "source": "REGISTRY"},
            {"role": "viewer", "permission": "p:old", "source": "REGISTRY"},
            {"role": "viewer", "permission": "p:edit", "source": "TRANSLATED"},
            {"role": "editor", "permission": "p:edit", "source": "REGISTRY"},
            {"role": "editor", "permission": "p:view", "source": "TRANSLATED"},
            {"role": "gone", "permission": "p:view", "source": "REGISTRY"},
        ],
    )
    _seed_revision(engine, 1)


def _sync_lines(records) -> list[str]:
    return [record.message for record in records if record.message.startswith("acs_registry_sync:")]


def _waiting_registry_locks(engine: Engine, expected: int) -> int:
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        waiting = _rows(engine, WAITING_REGISTRY_LOCKS)[0][0]
        if waiting >= expected or time.monotonic() >= deadline:
            return waiting
        time.sleep(LOCK_POLL_SECONDS)


def test_two_syncs_at_the_same_time_wait_for_the_registry_lock_and_write_once(sync_engine, captured_logs):
    errors: list[BaseException] = []

    def run() -> None:
        try:
            sync(FIRST_REGISTRY)
        except BaseException as error:
            errors.append(error)

    syncs = [threading.Thread(target=run) for _ in range(2)]
    with sync_engine.begin() as holder:
        holder.execute(HOLD_REGISTRY_LOCK)
        for thread in syncs:
            thread.start()
        waiting = _waiting_registry_locks(sync_engine, 2)
    for thread in syncs:
        thread.join(LOCK_WAIT_SECONDS)

    assert waiting == 2
    assert errors == []
    assert _rows(sync_engine, PERMISSION_ROWS) == [
        ("p:view", "OBJECT", None, "View", False, None, None),
        ("p:view:name", "OBJECT", "p:view", "View name", False, None, None),
    ]
    assert _rows(sync_engine, TYPE_RULE_ROWS) == [("ASSISTANT", True)]
    assert _rows(sync_engine, OPERATION_ROWS) == [("read", "ASSISTANT", "p:view", "VIEW")]
    assert _rows(sync_engine, ROLE_ROWS) == [("viewer", "Viewer", "p:view", False)]
    assert _rows(sync_engine, ROLE_PERMISSION_ROWS) == [("viewer", "p:view", "REGISTRY")]
    assert _rows(sync_engine, REVISION) == [(1,)]
    assert sorted(_sync_lines(captured_logs)) == [
        "acs_registry_sync: revision=1, database_revision=1, written=false, domain=acs",
        "acs_registry_sync: revision=1, database_revision=none, written=true, domain=acs",
    ]


def test_newer_database_revision_is_left_unchanged(sync_engine, captured_logs):
    _seed_first_registry(sync_engine)
    _seed_revision(sync_engine, 3)
    before = _snapshot(sync_engine)

    sync(DIFFERENT_REGISTRY)

    assert _snapshot(sync_engine) == before
    assert _sync_lines(captured_logs) == [
        "acs_registry_sync: revision=2, database_revision=3, written=false, domain=acs"
    ]


def test_equal_revision_changes_nothing_including_synced_at(sync_engine):
    _seed_first_registry(sync_engine)
    _seed_revision(sync_engine, 2)
    before = _snapshot(sync_engine)

    sync(DIFFERENT_REGISTRY)

    assert _snapshot(sync_engine) == before


def test_higher_revision_applies_the_differences(sync_engine):
    _seed_for_higher_revision(sync_engine)
    before = _snapshot(sync_engine)

    sync(HIGHER_REGISTRY)

    after = _snapshot(sync_engine)
    assert _rows(sync_engine, PERMISSION_ROWS) == [
        ("p:edit", "PROJECT", None, "Edit all", False, None, None),
        ("p:keep", "OBJECT", None, "Keep", False, None, None),
        ("p:new", "OBJECT", None, "New", False, None, None),
        ("p:old", "OBJECT", None, "Old", False, None, None),
        ("p:view", "OBJECT", None, "View", True, None, None),
        ("p:view:name", "OBJECT", "p:view", "View name", False, None, None),
    ]
    assert _rows(sync_engine, TYPE_RULE_ROWS) == [("ASSISTANT", True)]
    assert _rows(sync_engine, OPERATION_ROWS) == [
        ("export", None, "p:edit", None),
        ("legacy", "ASSISTANT", "p:old", "VIEW"),
        ("list", "ASSISTANT", "p:view", "ANY"),
        ("read", "ASSISTANT", "p:view", "USE"),
    ]
    assert _rows(sync_engine, ROLE_ROWS) == [
        ("editor", "Editor", "p:edit", False),
        ("gone", "Gone", None, False),
        ("viewer", "Reader", None, True),
    ]
    assert _rows(sync_engine, ROLE_PERMISSION_ROWS) == [
        ("editor", "p:view", "TRANSLATED"),
        ("gone", "p:view", "REGISTRY"),
        ("viewer", "p:edit", "TRANSLATED"),
        ("viewer", "p:new", "REGISTRY"),
        ("viewer", "p:view", "REGISTRY"),
    ]
    assert _rows(sync_engine, REVISION) == [(2,)]
    permissions_before = {row[0]: row for row in before["acs_permission"]}
    permissions_after = {row[0]: row for row in after["acs_permission"]}
    assert permissions_after["p:view"][5] == permissions_before["p:view"][5] is not None
    assert permissions_after["p:keep"] == permissions_before["p:keep"]
    operations_before = {(row[1], row[2]): row for row in before["acs_operation"]}
    operations_after = {(row[1], row[2]): row for row in after["acs_operation"]}
    assert operations_after[("list", "ASSISTANT")] == operations_before[("list", "ASSISTANT")]
    assert operations_after[("export", None)][0] == operations_before[("export", None)][0]


def test_permission_type_and_verb_are_written_and_updated(sync_engine):
    _seed_revision(sync_engine, 1)
    typed = PermissionEntry(
        "assistant:edit-any", PermissionClass.ADMIN_SCOPE, "Edit any", type=ObjectType.ASSISTANT, verb=Verb.EDIT
    )

    sync(Registry(revision=2, permissions=(typed,), resources=("assistant",)))

    assert _rows(sync_engine, PERMISSION_ROWS) == [
        ("assistant:edit-any", "ADMIN_SCOPE", None, "Edit any", False, "ASSISTANT", "EDIT")
    ]

    sync(
        Registry(
            revision=3,
            permissions=(replace(typed, verb=Verb.MANAGE, type=None),),
            operations=(OperationEntry("assistant.edit-any", "assistant:edit-any"),),
            resources=("assistant",),
        )
    )

    assert _rows(sync_engine, PERMISSION_ROWS) == [
        ("assistant:edit-any", "ADMIN_SCOPE", None, "Edit any", False, None, "MANAGE")
    ]


def test_a_downgrade_past_the_type_and_verb_columns_clears_the_revision_so_the_next_sync_writes_them(sync_engine):
    migration = migration_module("acs_permission_type_and_verb")
    latest = migration_module("acs_system_authority")
    sync(SHIPPED_REGISTRY)

    migrate(command.downgrade, migration.down_revision)
    revision_after_downgrade = _rows(sync_engine, REVISION)
    migrate(command.upgrade, latest.revision)
    sync(SHIPPED_REGISTRY)

    assert revision_after_downgrade == []
    assert _rows(sync_engine, VIEW_ANY_TYPE_AND_VERB) == [("ASSISTANT", "VIEW")]


def test_only_the_project_access_any_permission_carries_the_member_marker_after_a_sync(sync_engine):
    sync(SHIPPED_REGISTRY)

    assert _rows(sync_engine, MEMBER_PART_CODES) == [("project:access-any",)]


def test_a_downgrade_past_the_member_marker_clears_the_revision_so_the_next_sync_restores_it(sync_engine):
    migration = migration_module("acs_permission_member_part_and_projectless_conversation")
    latest = migration_module("acs_system_authority")
    sync(SHIPPED_REGISTRY)

    migrate(command.downgrade, migration.down_revision)
    revision_after_downgrade = _rows(sync_engine, REVISION)
    migrate(command.upgrade, latest.revision)
    sync(SHIPPED_REGISTRY)

    assert revision_after_downgrade == []
    assert _rows(sync_engine, MEMBER_PART_CODES) == [("project:access-any",)]


def test_a_downgrade_with_a_projectless_conversation_stops_and_changes_nothing(sync_engine):
    migration = migration_module("acs_permission_member_part_and_projectless_conversation")
    sync(SHIPPED_REGISTRY)
    _execute(sync_engine, INSERT_PROJECTLESS_CONVERSATION, [{}])

    with pytest.raises(RuntimeError, match="1 conversation rows in acs_object have no project"):
        migrate(command.downgrade, migration.down_revision)

    assert _rows(sync_engine, MEMBER_PART_SCHEMA) == [
        ("column", "acs_object.project_key", "YES"),
        ("column", "acs_permission.member_part", "NO"),
        ("constraint", "acs_object_project_unless_conversation", ""),
    ]
    assert _rows(sync_engine, REVISION) == [(SHIPPED_REGISTRY.revision,)]


def test_the_operations_with_an_any_permission_link_hold_exactly_the_shipped_links_after_a_sync(sync_engine):
    sync(SHIPPED_REGISTRY)

    assert dict(_rows(sync_engine, ANY_PERMISSION_LINKS)) == SHIPPED_ANY_LINKS


def test_a_downgrade_past_the_any_permission_column_clears_the_revision_so_the_next_sync_writes_the_links(sync_engine):
    migration = migration_module("acs_operation_any_permission_code")
    latest = migration_module("acs_system_authority")
    sync(SHIPPED_REGISTRY)

    migrate(command.downgrade, migration.down_revision)
    revision_after_downgrade = _rows(sync_engine, REVISION)
    migrate(command.upgrade, latest.revision)
    sync(SHIPPED_REGISTRY)

    assert revision_after_downgrade == []
    assert dict(_rows(sync_engine, ANY_PERMISSION_LINKS)) == SHIPPED_ANY_LINKS


def test_type_rule_absent_from_registry_is_kept(sync_engine):
    _execute(sync_engine, INSERT_TYPE_RULE, [{"use_implies_view": True}])
    _seed_revision(sync_engine, 1)

    sync(Registry(revision=2))

    assert _rows(sync_engine, TYPE_RULE_ROWS) == [("ASSISTANT", True)]
    assert _rows(sync_engine, REVISION) == [(2,)]


def test_held_role_with_no_registry_permissions_loses_its_registry_rows(sync_engine):
    _execute(sync_engine, INSERT_PERMISSION, [{"code": "p:view", "name": "View", "retired_at": None}])
    _execute(sync_engine, INSERT_PERMISSION, [{"code": "p:edit", "name": "Edit", "retired_at": None}])
    _execute(sync_engine, INSERT_ROLE, [{"code": "viewer", "name": "Viewer", "confined": False}])
    _execute(
        sync_engine,
        INSERT_ROLE_PERMISSION,
        [
            {"role": "viewer", "permission": "p:view", "source": "REGISTRY"},
            {"role": "viewer", "permission": "p:edit", "source": "TRANSLATED"},
        ],
    )
    _seed_revision(sync_engine, 1)

    sync(Registry(revision=2, permissions=(VIEW,), roles=(RoleEntry("viewer", "Viewer"),), resources=("p",)))

    assert _rows(sync_engine, ROLE_PERMISSION_ROWS) == [("viewer", "p:edit", "TRANSLATED")]
    assert _rows(sync_engine, REVISION) == [(2,)]


def test_a_second_revision_of_the_shipped_registry_fills_the_type_and_verb_of_the_any_permissions(sync_engine):
    sync(replace(SHIPPED_REGISTRY, revision=1))
    _execute(sync_engine, text("UPDATE acs_permission SET type = NULL, verb = NULL"), [{}])

    sync(SHIPPED_REGISTRY)

    rows = _rows(
        sync_engine,
        text("SELECT code, type::text, verb::text FROM acs_permission WHERE type IS NOT NULL ORDER BY code"),
    )
    assert len(rows) == 24
    assert ("assistant:edit-any", "ASSISTANT", "EDIT") in rows
    assert ("hosted-application:manage-any", "HOSTED_APPLICATION", "MANAGE") in rows
    assert set(rows) == {
        (entry.code, entry.type.name, entry.verb.name) for entry in SHIPPED_REGISTRY.permissions if entry.type
    }


def test_a_system_authority_label_writes_one_row_per_listed_operation_and_a_second_sync_changes_no_row(sync_engine):
    sync(AUTHORITY_REGISTRY)
    before = _snapshot(sync_engine)

    sync(AUTHORITY_REGISTRY)

    assert _rows(sync_engine, SYSTEM_AUTHORITY_ROWS) == [
        (TEST_LABEL, "export", None),
        (TEST_LABEL, "read", "ASSISTANT"),
    ]
    assert _snapshot(sync_engine) == before


def test_a_higher_revision_with_the_same_system_authority_links_leaves_their_rows_untouched(sync_engine):
    sync(AUTHORITY_REGISTRY)
    before = _snapshot(sync_engine)["acs_system_authority"]

    sync(replace(AUTHORITY_REGISTRY, revision=3))

    assert _snapshot(sync_engine)["acs_system_authority"] == before
    assert _rows(sync_engine, REVISION) == [(3,)]


def test_a_higher_revision_deletes_a_dropped_operation_and_then_the_links_of_a_dropped_label(sync_engine):
    sync(AUTHORITY_REGISTRY)

    sync(
        replace(
            AUTHORITY_REGISTRY,
            revision=3,
            system_authorities=(
                SystemAuthorityEntry(TEST_LABEL, ("tests/codemie_acs/test_registry_sync.py",), (READ_KEY,)),
            ),
        )
    )
    after_dropped_operation = _rows(sync_engine, SYSTEM_AUTHORITY_ROWS)
    sync(replace(AUTHORITY_REGISTRY, revision=4, system_authorities=()))

    assert after_dropped_operation == [(TEST_LABEL, "read", "ASSISTANT")]
    assert _rows(sync_engine, SYSTEM_AUTHORITY_ROWS) == []
    assert _rows(sync_engine, REVISION) == [(4,)]


def test_a_downgrade_past_the_system_authority_table_drops_it_and_clears_the_revision_so_the_next_sync_writes_it(
    sync_engine,
):
    migration = migration_module("acs_system_authority")
    sync(AUTHORITY_REGISTRY)

    migrate(command.downgrade, migration.down_revision)
    table_after_downgrade = _rows(sync_engine, SYSTEM_AUTHORITY_TABLE)
    revision_after_downgrade = _rows(sync_engine, REVISION)
    migrate(command.upgrade, migration.revision)
    sync(AUTHORITY_REGISTRY)

    assert table_after_downgrade == [(None,)]
    assert revision_after_downgrade == []
    assert _rows(sync_engine, SYSTEM_AUTHORITY_ROWS) == [
        (TEST_LABEL, "export", None),
        (TEST_LABEL, "read", "ASSISTANT"),
    ]
