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

from datetime import UTC, datetime
from typing import NamedTuple

import pytest
from sqlalchemy import Select
from sqlalchemy.engine import Engine

from codemie_acs.repository import relation
from codemie_acs.service import statements
from codemie_acs.service.authorize import authorize
from codemie_acs.service.context import make_anonymous_context
from codemie_acs.service.decision import ProjectTarget
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.system_context import system_context
from codemie_acs.vocabulary import ObjectType, OverrideEffect, PermissionClass, SubjectType
from tests.codemie_acs.acs_rows import (
    add_assignment,
    add_lifetime,
    add_member,
    add_object,
    add_override,
    add_permission,
    add_project_name,
    add_subject,
    assign_permissions,
    delete_operation,
    set_operation,
    set_permission_class,
)
from tests.codemie_acs.capture import set_mode
from tests.codemie_acs.conftest import seed_shipped_registry
from tests.codemie_acs.system_labels import (
    DROPPED_OPERATION,
    LISTED_CONTEXT_OPERATION,
    LISTED_OPERATIONS,
    LISTED_PROJECT_OPERATION,
    TEST_LABEL,
    declare_test_label,
    drop_test_label_operation,
    seed_label_subject_rows,
)

HOLDER = "holder"
PROJECT = "alpha"
OTHER_PROJECT = "beta"
UNKNOWN_PROJECT = "no-such-project"
ACCESS_ANY = "project:access-any"
MEMBER_RULE_OPERATION = ("assistant.create", "assistant:create")
NO_MEMBER_RULE_OPERATION = ("user.read", "user:read")
PLATFORM_OPERATION = ("data-source.import", "data-source:import")
CONVERSATION_ADMIN_OPERATION = ("conversation.admin-read", "conversation:admin-read")
LLM_KEY_OPERATION = ("integration.manage-llm-key", "integration:manage-llm-key")
FIELD_OPERATION = "project.update.allowed-models"
ANONYMOUS = "anonymous"
RETIRED_PERMISSION = "anonymous:retired"
ANONYMOUS_PERMISSIONS = tuple(
    entry.code for entry in SHIPPED_REGISTRY.permissions if entry.permission_class is PermissionClass.ANONYMOUS
)
ANONYMOUS_OPERATIONS = tuple(
    entry.name for entry in SHIPPED_REGISTRY.operations if entry.permission_code in ANONYMOUS_PERMISSIONS
)
OTHER_CLASS_PERMISSIONS = {
    permission_class: next(
        entry.code for entry in SHIPPED_REGISTRY.permissions if entry.permission_class is permission_class
    )
    for permission_class in PermissionClass
    if permission_class is not PermissionClass.ANONYMOUS
}


class World(NamedTuple):
    engine: Engine
    project_key: int
    other_project_key: int


@pytest.fixture
def world(sync_engine) -> World:
    seed_shipped_registry()
    add_subject(sync_engine, HOLDER)
    project_key = add_lifetime(sync_engine, ())
    other_project_key = add_lifetime(sync_engine, ())
    add_project_name(sync_engine, project_key, PROJECT)
    add_project_name(sync_engine, other_project_key, OTHER_PROJECT)
    return World(sync_engine, project_key, other_project_key)


def _run(
    world: World,
    statement: Select,
    project_name: str = PROJECT,
    subject: tuple[str, SubjectType] = (HOLDER, SubjectType.USER),
) -> bool:
    binds = {
        **relation.subject_binds(*subject),
        relation.TIME_PARAM: datetime.now(UTC),
        relation.PROJECT_NAME_PARAM: project_name,
    }
    with world.engine.connect() as connection:
        return connection.execute(statement, binds).scalar_one()


def _allowed(world: World, operation: str, project_name: str = PROJECT) -> bool:
    return _run(world, statements.context_statement(operation), project_name)


def _holds(world: World, *codes: str, project_key: int | None = None) -> None:
    assign_permissions(world.engine, HOLDER, codes, project_key)


def _member(world: World) -> None:
    add_member(world.engine, world.project_key, HOLDER)


def _deny(world: World, code: str) -> None:
    add_override(world.engine, HOLDER, code, OverrideEffect.DENY)


def test_a_member_holding_a_project_permission_in_the_project_is_allowed(world):
    operation, code = MEMBER_RULE_OPERATION
    _member(world)
    _holds(world, code, project_key=world.project_key)

    assert _allowed(world, operation) is True


def test_a_non_member_holding_a_project_permission_in_the_project_is_denied(world):
    operation, code = MEMBER_RULE_OPERATION
    _holds(world, code, project_key=world.project_key)

    assert _allowed(world, operation) is False


def test_a_non_member_holding_project_access_any_and_the_project_permission_in_the_project_is_allowed(world):
    operation, code = MEMBER_RULE_OPERATION
    _holds(world, code, ACCESS_ANY, project_key=world.project_key)

    assert _allowed(world, operation) is True


def test_project_access_any_in_another_project_does_not_replace_the_membership(world):
    operation, code = MEMBER_RULE_OPERATION
    _holds(world, code, project_key=world.project_key)
    _holds(world, ACCESS_ANY, project_key=world.other_project_key)

    assert _allowed(world, operation) is False


def test_project_access_any_alone_is_denied_a_project_operation(world):
    operation, _ = MEMBER_RULE_OPERATION
    _member(world)
    _holds(world, ACCESS_ANY, project_key=world.project_key)

    assert _allowed(world, operation) is False


def test_a_member_holding_a_project_permission_in_another_project_is_denied(world):
    operation, code = MEMBER_RULE_OPERATION
    _member(world)
    _holds(world, code, project_key=world.other_project_key)

    assert _allowed(world, operation) is False


@pytest.mark.parametrize(("project_key", "expected"), [("platform", True), ("project", False)])
def test_in_an_unknown_project_a_project_operation_needs_the_permission_and_project_access_any_platform_wide(
    world, project_key, expected
):
    operation, code = MEMBER_RULE_OPERATION
    _holds(world, code, ACCESS_ANY, project_key=None if project_key == "platform" else world.project_key)

    assert _allowed(world, operation, UNKNOWN_PROJECT) is expected


def test_a_non_member_holding_a_permission_with_no_member_rule_in_the_project_is_allowed(world):
    operation, code = NO_MEMBER_RULE_OPERATION
    _holds(world, code, project_key=world.project_key)

    assert _allowed(world, operation) is True


def test_a_permission_with_no_member_rule_held_in_another_project_is_denied(world):
    operation, code = NO_MEMBER_RULE_OPERATION
    _holds(world, code, project_key=world.other_project_key)

    assert _allowed(world, operation) is False


@pytest.mark.parametrize("operation_and_code", [PLATFORM_OPERATION, CONVERSATION_ADMIN_OPERATION])
def test_a_project_scoped_platform_or_conversation_administration_permission_is_denied(world, operation_and_code):
    operation, code = operation_and_code
    _member(world)
    _holds(world, code, project_key=world.project_key)

    assert _allowed(world, operation) is False


@pytest.mark.parametrize("operation_and_code", [PLATFORM_OPERATION, CONVERSATION_ADMIN_OPERATION])
def test_a_platform_scoped_platform_or_conversation_administration_permission_is_allowed(world, operation_and_code):
    operation, code = operation_and_code
    _holds(world, code)

    assert _allowed(world, operation) is True


@pytest.mark.parametrize("project_name", [PROJECT, OTHER_PROJECT, UNKNOWN_PROJECT])
def test_a_platform_scoped_holder_manages_the_llm_key_in_any_project(world, project_name):
    operation, code = LLM_KEY_OPERATION
    _holds(world, code)

    assert _allowed(world, operation, project_name) is True


@pytest.mark.parametrize(
    ("project_name", "expected"), [(PROJECT, True), (OTHER_PROJECT, False), (UNKNOWN_PROJECT, False)]
)
def test_a_project_scoped_holder_manages_the_llm_key_only_in_its_own_project(world, project_name, expected):
    operation, code = LLM_KEY_OPERATION
    _holds(world, code, project_key=world.project_key)

    assert _allowed(world, operation, project_name) is expected


def test_a_field_operation_without_its_parent_permission_is_denied(world):
    _member(world)
    _holds(world, "project:update:allowed-models", project_key=world.project_key)

    assert _allowed(world, FIELD_OPERATION) is False


def test_a_field_operation_with_its_parent_permission_is_allowed(world):
    _member(world)
    _holds(world, "project:update:allowed-models", "project:update", project_key=world.project_key)

    assert _allowed(world, FIELD_OPERATION) is True


def test_a_deny_on_the_parent_permission_denies_the_field_operation(world):
    _member(world)
    _holds(world, "project:update:allowed-models", "project:update", project_key=world.project_key)
    _deny(world, "project:update")

    assert _allowed(world, FIELD_OPERATION) is False


class DenyCase(NamedTuple):
    operation: str
    code: str
    platform_scoped: bool
    member: bool


@pytest.mark.parametrize(
    "case",
    [
        DenyCase(*MEMBER_RULE_OPERATION, platform_scoped=False, member=True),
        DenyCase(*NO_MEMBER_RULE_OPERATION, platform_scoped=False, member=False),
        DenyCase(*PLATFORM_OPERATION, platform_scoped=True, member=False),
        DenyCase(*CONVERSATION_ADMIN_OPERATION, platform_scoped=True, member=False),
        DenyCase(*LLM_KEY_OPERATION, platform_scoped=True, member=False),
    ],
    ids=lambda case: case.operation,
)
def test_a_deny_on_the_operation_permission_denies_a_subject_who_otherwise_passes(world, case):
    if case.member:
        _member(world)
    _holds(world, case.code, project_key=None if case.platform_scoped else world.project_key)
    assert _allowed(world, case.operation) is True

    _deny(world, case.code)

    assert _allowed(world, case.operation) is False


@pytest.mark.parametrize(("member", "expected"), [(True, True), (False, False)])
def test_a_deny_on_project_access_any_removes_only_its_member_part(world, member, expected):
    operation, code = MEMBER_RULE_OPERATION
    if member:
        _member(world)
    _holds(world, code, ACCESS_ANY, project_key=world.project_key)
    _deny(world, ACCESS_ANY)

    assert _allowed(world, operation) is expected


def test_the_same_context_statement_follows_a_new_class_of_its_permission(world):
    operation, code = MEMBER_RULE_OPERATION
    statement = statements.context_statement(operation)
    _member(world)
    _holds(world, code, project_key=world.project_key)
    assert _run(world, statement) is True

    set_permission_class(world.engine, code, PermissionClass.PLATFORM)

    assert _run(world, statement) is False


def test_the_same_context_statement_follows_a_new_permission_of_its_operation(world):
    operation, _ = MEMBER_RULE_OPERATION
    _, other_code = NO_MEMBER_RULE_OPERATION
    statement = statements.context_statement(operation)
    _holds(world, other_code, project_key=world.project_key)
    assert _run(world, statement) is False

    set_operation(world.engine, operation, None, permission_code=other_code)

    assert _run(world, statement) is True


def test_the_same_context_statement_denies_an_operation_whose_row_is_deleted(world):
    operation, code = MEMBER_RULE_OPERATION
    statement = statements.context_statement(operation)
    _member(world)
    _holds(world, code, project_key=world.project_key)
    assert _run(world, statement) is True

    delete_operation(world.engine, operation, None)

    assert _run(world, statement) is False


def test_a_context_statement_of_an_operation_outside_the_shipped_registry_stops_the_builder():
    with pytest.raises(relation.NotARuleConstantError):
        statements.context_statement("x'; DROP TABLE codemie.acs_grant; --")


def test_in_enforce_the_anonymous_subject_is_allowed_an_anonymous_operation(world):
    set_mode(world.engine, AcsMode.ENFORCE)

    decision = authorize(make_anonymous_context("corr", stream=False), ANONYMOUS_OPERATIONS[0], None, refuse=False)

    assert (decision.allowed, decision.mode) == (True, AcsMode.ENFORCE)


def _anonymous_id_holds_every_permission(world: World) -> None:
    codes = [entry.code for entry in SHIPPED_REGISTRY.permissions]
    add_subject(world.engine, ANONYMOUS)
    add_member(world.engine, world.project_key, ANONYMOUS)
    assign_permissions(world.engine, ANONYMOUS, codes)
    assign_permissions(world.engine, ANONYMOUS, codes, world.project_key)


@pytest.mark.parametrize("permission_class", list(OTHER_CLASS_PERMISSIONS), ids=str)
def test_the_anonymous_subject_is_denied_an_operation_of_each_other_class_whatever_its_id_holds(
    world, permission_class
):
    operation = ANONYMOUS_OPERATIONS[0]
    statement = statements.context_statement(operation)
    _anonymous_id_holds_every_permission(world)
    assert _run(world, statement, subject=(ANONYMOUS, SubjectType.ANONYMOUS)) is True

    set_operation(world.engine, operation, None, permission_code=OTHER_CLASS_PERMISSIONS[permission_class])

    assert _run(world, statement, subject=(ANONYMOUS, SubjectType.ANONYMOUS)) is False


def test_a_retired_anonymous_permission_gives_the_anonymous_subject_no_operation_and_no_provenance_row(world):
    operation, *others = ANONYMOUS_OPERATIONS
    add_permission(world.engine, RETIRED_PERMISSION, PermissionClass.ANONYMOUS, retired=True)
    set_operation(world.engine, operation, None, permission_code=RETIRED_PERMISSION)
    binds = {
        **relation.subject_binds(ANONYMOUS, SubjectType.ANONYMOUS),
        relation.PROJECT_NAME_PARAM: PROJECT,
        relation.TIME_PARAM: datetime.now(UTC),
    }
    with world.engine.connect() as connection:
        rows = connection.execute(relation.permission_provenance(), binds).mappings().all()

    allowed = {
        name
        for name in ANONYMOUS_OPERATIONS
        if _run(world, statements.context_statement(name), subject=(ANONYMOUS, SubjectType.ANONYMOUS))
    }
    assert allowed == set(others)
    assert len(rows) == len(others)
    assert RETIRED_PERMISSION not in {row["permission_code"] for row in rows}


def test_a_user_holding_every_system_role_and_the_anonymous_permissions_is_denied_each_anonymous_operation(world):
    _member(world)
    for role in SHIPPED_REGISTRY.roles:
        add_assignment(world.engine, HOLDER, role.code)
        add_assignment(world.engine, HOLDER, role.code, world.project_key)
    _holds(world, *ANONYMOUS_PERMISSIONS)
    _holds(world, *ANONYMOUS_PERMISSIONS, project_key=world.project_key)

    assert {operation for operation in ANONYMOUS_OPERATIONS if _allowed(world, operation)} == set()


LABEL_SUBJECT = (TEST_LABEL, SubjectType.SYSTEM)
SHARED_ASSISTANT_ID = "assistant-1"
LISTED_CONTEXT_NAMES = frozenset(key.name for key in LISTED_OPERATIONS if key.type is None)


def _label_allowed(world: World, operation: str) -> bool:
    return _run(world, statements.context_statement(operation), subject=LABEL_SUBJECT)


def _context_operations_allowed_to_the_label(world: World) -> set[str]:
    return {operation for operation in SHIPPED_REGISTRY.context_operations if _label_allowed(world, operation)}


@pytest.mark.parametrize(
    ("operation", "target"),
    [(LISTED_CONTEXT_OPERATION.name, None), (LISTED_PROJECT_OPERATION.name, ProjectTarget(PROJECT))],
    ids=["no-target", "project-target"],
)
def test_in_enforce_a_system_label_is_allowed_each_context_operation_it_lists(world, monkeypatch, operation, target):
    declare_test_label(monkeypatch)
    set_mode(world.engine, AcsMode.ENFORCE)

    with system_context(TEST_LABEL) as context:
        decision = authorize(context, operation, target, refuse=False)

    assert (decision.allowed, decision.mode) == (True, AcsMode.ENFORCE)


def test_a_system_label_is_refused_the_context_operations_only_another_label_lists(world, monkeypatch):
    declare_test_label(monkeypatch)
    other = (SHIPPED_REGISTRY.system_authorities[0].label, SubjectType.SYSTEM)
    names = (LISTED_CONTEXT_OPERATION.name, LISTED_PROJECT_OPERATION.name)

    listed = [_label_allowed(world, name) for name in names]
    unlisted = [_run(world, statements.context_statement(name), subject=other) for name in names]

    assert (listed, unlisted) == ([True, True], [False, False])


def test_a_context_operation_a_higher_revision_registry_drops_from_the_label_is_denied_after_the_sync(
    world, monkeypatch
):
    labelled = declare_test_label(monkeypatch)
    assert _label_allowed(world, DROPPED_OPERATION.name) is True

    drop_test_label_operation(monkeypatch, labelled)

    assert _label_allowed(world, DROPPED_OPERATION.name) is False
    assert _label_allowed(world, LISTED_PROJECT_OPERATION.name) is True


def test_the_rows_an_acs_subject_with_the_label_id_holds_give_the_label_no_other_context_operation(world, monkeypatch):
    declare_test_label(monkeypatch)
    add_object(world.engine, ObjectType.ASSISTANT, SHARED_ASSISTANT_ID, HOLDER, world.project_key)
    seed_label_subject_rows(world.engine, world.project_key, (ObjectType.ASSISTANT, SHARED_ASSISTANT_ID))
    codes = [entry.code for entry in SHIPPED_REGISTRY.permissions]
    assign_permissions(world.engine, TEST_LABEL, codes)
    assign_permissions(world.engine, TEST_LABEL, codes, world.project_key)

    allowed = _context_operations_allowed_to_the_label(world)

    assert allowed == {name for name in LISTED_CONTEXT_NAMES if name in SHIPPED_REGISTRY.context_targets}


def test_in_enforce_the_anonymous_context_is_denied_an_operation_listed_only_for_a_system_label(world, monkeypatch):
    declare_test_label(monkeypatch)
    set_mode(world.engine, AcsMode.ENFORCE)

    decision = authorize(
        make_anonymous_context("corr", stream=False), LISTED_CONTEXT_OPERATION.name, None, refuse=False
    )

    assert (decision.allowed, decision.mode) == (False, AcsMode.ENFORCE)
