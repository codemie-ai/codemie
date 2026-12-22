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

import pytest
from sqlalchemy import or_, select, text
from sqlalchemy.exc import ProgrammingError

from codemie.configs import config
from codemie_acs import bootstrap
from codemie_acs.legacy import adapter
from codemie_acs.bootstrap import STARTUP_FAILED_METRIC, is_acs_name
from codemie_acs.models import acs_operation, acs_permission, acs_role_permission
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import ObjectType, OperationVerb, PermissionClass
from tests.codemie_acs.capture import statements
from tests.codemie_acs.test_mode_table import LEGACY_TABLE_TRIGGERS
from tests.codemie_acs.test_registry_wait import _metric_names

REGISTRY_TABLES = (
    "acs_permission",
    "acs_type_rule",
    "acs_operation",
    "acs_role",
    "acs_role_permission",
    "acs_system_authority",
)
WRITE_VERBS = ("INSERT", "UPDATE", "DELETE")
HOSTED = "hosted-application"
H = ObjectType.HOSTED_APPLICATION
MEMBER = ("default-member",)
ADMINS = ("admin", "maintainer")
ADMINS_AND_PROJECT_ADMIN = ("admin", "maintainer", "project-admin")
HOSTED_PERMISSIONS = {
    f"{HOSTED}:create": (PermissionClass.PROJECT, MEMBER),
    f"{HOSTED}:read": (PermissionClass.OBJECT, MEMBER),
    f"{HOSTED}:use": (PermissionClass.OBJECT, MEMBER),
    f"{HOSTED}:update": (PermissionClass.OBJECT, MEMBER),
    f"{HOSTED}:delete": (PermissionClass.OBJECT, MEMBER),
    f"{HOSTED}:share": (PermissionClass.OBJECT, MEMBER),
    f"{HOSTED}:open-invite-link": (PermissionClass.PLATFORM, MEMBER),
    f"{HOSTED}:read-capabilities": (PermissionClass.PLATFORM, MEMBER),
    f"{HOSTED}:self-service": (PermissionClass.OWNED_RECORD, MEMBER),
    f"{HOSTED}:suspend": (PermissionClass.PLATFORM, ADMINS),
    f"{HOSTED}:view-any": (PermissionClass.ADMIN_SCOPE, ADMINS_AND_PROJECT_ADMIN),
    f"{HOSTED}:use-any": (PermissionClass.ADMIN_SCOPE, ADMINS_AND_PROJECT_ADMIN),
    f"{HOSTED}:edit-any": (PermissionClass.ADMIN_SCOPE, ADMINS_AND_PROJECT_ADMIN),
    f"{HOSTED}:manage-any": (PermissionClass.ADMIN_SCOPE, ADMINS_AND_PROJECT_ADMIN),
}
HOSTED_OPERATIONS = {
    (f"{HOSTED}.read", f"{HOSTED}:read", H, OperationVerb.VIEW),
    (f"{HOSTED}.list", f"{HOSTED}:read", H, OperationVerb.ANY),
    (f"{HOSTED}.use", f"{HOSTED}:use", H, OperationVerb.USE),
    (f"{HOSTED}.update", f"{HOSTED}:update", H, OperationVerb.EDIT),
    (f"{HOSTED}.delete", f"{HOSTED}:delete", H, OperationVerb.MANAGE),
    (f"{HOSTED}.share", f"{HOSTED}:share", H, OperationVerb.MANAGE),
    ("marketplace.publish", "marketplace:publish", H, OperationVerb.MANAGE),
    ("access-list.read", f"{HOSTED}:read", H, OperationVerb.VIEW),
    ("access-list.write", f"{HOSTED}:share", H, OperationVerb.MANAGE),
    (f"{HOSTED}.create", f"{HOSTED}:create", None, None),
    (f"{HOSTED}.open-invite-link", f"{HOSTED}:open-invite-link", None, None),
    (f"{HOSTED}.read-capabilities", f"{HOSTED}:read-capabilities", None, None),
    (f"{HOSTED}.self-service", f"{HOSTED}:self-service", None, None),
    (f"{HOSTED}.suspend", f"{HOSTED}:suspend", None, None),
}


def _writes(executed: list[str]) -> list[str]:
    return [statement for statement in executed if statement.lstrip().upper().startswith(WRITE_VERBS)]


def test_startup_steps_write_the_shipped_registry_and_keep_legacy_mode(sync_engine):
    with statements() as first_executed:
        bootstrap.run_startup_steps()

    with sync_engine.connect() as connection:
        counts = {
            table: connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() for table in REGISTRY_TABLES
        }
        revisions = connection.execute(text("SELECT revision FROM acs_registry_revision")).scalars().all()
        modes = connection.execute(text("SELECT mode FROM acs_mode")).scalars().all()
        type_rules = connection.execute(
            text("SELECT type::text, use_implies_view FROM acs_type_rule ORDER BY acs_type_rule.type")
        ).all()
        triggers = connection.execute(LEGACY_TABLE_TRIGGERS, {"s": config.DEFAULT_DB_SCHEMA}).all()

    assert counts == {
        "acs_permission": 243,
        "acs_type_rule": 7,
        "acs_operation": len(SHIPPED_REGISTRY.operations),
        "acs_role": 11,
        "acs_role_permission": 425,
        "acs_system_authority": 0,
    }
    assert [tuple(row) for row in type_rules] == [
        ("ASSISTANT", False),
        ("DATA_SOURCE", False),
        ("WORKFLOW", False),
        ("INTEGRATION", False),
        ("SKILL", True),
        ("CONVERSATION", True),
        ("HOSTED_APPLICATION", False),
    ]
    assert revisions == [SHIPPED_REGISTRY.revision]
    assert [statement.split()[:3] for statement in _writes(first_executed)] == [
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

    assert _writes(executed) == []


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
    assert STARTUP_FAILED_METRIC in _metric_names(captured_logs)


def test_a_failed_sync_outside_legacy_mode_stops_startup(sync_engine, captured_logs):
    _break_the_sync(sync_engine, f"UPDATE acs_mode SET mode = '{AcsMode.SHADOW}'")

    with pytest.raises(ProgrammingError, match="acs_registry_revision"):
        bootstrap.run_startup_steps()

    assert STARTUP_FAILED_METRIC not in _metric_names(captured_logs)


@pytest.mark.parametrize(
    ("statement", "cause"),
    [("DELETE FROM acs_mode", "mode row missing"), ("DROP TABLE acs_mode", "mode read failed")],
)
def test_a_failed_sync_with_an_unreadable_mode_is_treated_as_legacy(sync_engine, captured_logs, statement, cause):
    _break_the_sync(sync_engine, statement)

    bootstrap.run_startup_steps()

    assert f"acs_startup_mode_unreadable: cause={cause}, treated_as=legacy, domain=acs" in _messages(captured_logs)
    assert "acs_startup_steps_failed: mode=legacy, domain=acs" in _messages(captured_logs)


def test_the_sync_writes_the_hosted_application_rows(sync_engine):
    bootstrap.run_startup_steps()

    with sync_engine.connect() as connection:
        permissions = connection.execute(
            select(acs_permission.c.code, acs_permission.c["class"]).where(acs_permission.c.code.startswith(HOSTED))
        ).all()
        role_rows = connection.execute(
            select(acs_role_permission.c.role_code, acs_role_permission.c.permission_code).where(
                acs_role_permission.c.permission_code.startswith(HOSTED)
            )
        ).all()
        operations = connection.execute(
            select(
                acs_operation.c.name, acs_operation.c.permission_code, acs_operation.c.type, acs_operation.c.verb
            ).where(or_(acs_operation.c.type == H, acs_operation.c.permission_code.startswith(HOSTED)))
        ).all()

    assert dict(permissions) == {code: permission_class for code, (permission_class, _) in HOSTED_PERMISSIONS.items()}
    assert sorted(role_rows) == sorted(
        (role, code) for code, (_, roles) in HOSTED_PERMISSIONS.items() for role in roles
    )
    assert {tuple(row) for row in operations} == HOSTED_OPERATIONS


def test_install_stops_a_legacy_list_filter_of_an_unregistered_type(monkeypatch):
    monkeypatch.setattr(bootstrap._state, "installed", False)
    monkeypatch.setattr(adapter, "LIST_ACCESS", {**adapter.LIST_ACCESS, "widget": lambda user: None})

    with pytest.raises(RuntimeError, match="unregistered types"):
        bootstrap.install()


def test_install_accepts_the_legacy_list_filters_of_the_registered_types(monkeypatch):
    monkeypatch.setattr(bootstrap._state, "installed", False)

    bootstrap.install()

    assert bootstrap._state.installed
