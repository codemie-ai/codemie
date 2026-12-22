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

from sqlalchemy import Engine, text

from codemie_acs.service.registry.entries import (
    OperationEntry,
    PermissionEntry,
    Registry,
    RoleEntry,
    RolePermissionEntry,
)
from codemie_acs.service.registry.sync import sync
from codemie_acs.service.registry.type_rules import TYPE_RULES
from codemie_acs.vocabulary import ObjectType, OperationVerb, PermissionClass

LOCK_WAIT_SECONDS = 10
LOCK_POLL_SECONDS = 0.05
REGISTRY_TABLE_QUERIES = {
    "acs_permission": "SELECT code, class::text, parent_code, display_name, bypasses_sharing, retired_at, "
    "successor_code, xmin::text FROM acs_permission ORDER BY code",
    "acs_type_rule": "SELECT type::text, use_implies_view, xmin::text FROM acs_type_rule ORDER BY type",
    "acs_operation": "SELECT id, name, type::text, permission_code, verb::text, xmin::text FROM acs_operation "
    "ORDER BY name, type",
    "acs_role": "SELECT code, display_name, assign_permission_code, confined, xmin::text FROM acs_role "
    "ORDER BY code",
    "acs_role_permission": "SELECT role_code, permission_code, source::text, xmin::text FROM acs_role_permission "
    "ORDER BY role_code, permission_code, source",
    "acs_registry_revision": "SELECT revision, synced_at, xmin::text FROM acs_registry_revision",
}
PERMISSION_ROWS = text(
    "SELECT code, class::text, parent_code, display_name, bypasses_sharing FROM acs_permission ORDER BY code"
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
        ("p:view", "OBJECT", None, "View", False),
        ("p:view:name", "OBJECT", "p:view", "View name", False),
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
        ("p:edit", "PROJECT", None, "Edit all", False),
        ("p:keep", "OBJECT", None, "Keep", False),
        ("p:new", "OBJECT", None, "New", False),
        ("p:old", "OBJECT", None, "Old", False),
        ("p:view", "OBJECT", None, "View", True),
        ("p:view:name", "OBJECT", "p:view", "View name", False),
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
