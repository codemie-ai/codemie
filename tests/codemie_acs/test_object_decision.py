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
from sqlalchemy import select
from sqlalchemy.engine import Engine

from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.conversation import Conversation
from codemie_acs.repository import relation
from codemie_acs.service import statements
from codemie_acs.service.authorize import authorize
from codemie_acs.service.context import make_anonymous_context
from codemie_acs.service.decision import ObjectTarget
from codemie_acs.service.errors import AcsNotFoundError
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.registry import object_operation_names
from codemie_acs.service.registry.checks import any_code
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from codemie_acs.service.system_context import system_context
from codemie_acs.vocabulary import (
    Grade,
    ObjectType,
    OperationVerb,
    OverrideEffect,
    PermissionClass,
    PrincipalKind,
    SubjectType,
    Verb,
)
from tests.codemie_acs.acs_rows import (
    add_grant,
    add_lifetime,
    add_member,
    add_object,
    add_override,
    add_permission,
    add_subject,
    assign_permissions,
    delete_operation,
    end_lifetime,
    set_operation,
    set_permission_class,
)
from tests.codemie_acs.capture import set_mode
from tests.codemie_acs.legacy_rows import save_assistant, save_conversation
from tests.codemie_acs.system_labels import (
    LISTED_ASSISTANT_OPERATION,
    LISTED_CONVERSATION_OPERATION,
    LISTED_OPERATIONS,
    TEST_LABEL,
    declare_test_label,
    seed_label_subject_rows,
)

OWNER = "owner"
HOLDER = "holder"
ASSISTANT_ID = "assistant-1"
SKILL_ID = "skill-1"
CONVERSATION_ID = "conversation-1"
ASSISTANT = ObjectType.ASSISTANT
SKILL = ObjectType.SKILL
CONVERSATION = ObjectType.CONVERSATION
ALL_VERBS = ["EDIT", "MANAGE", "USE", "VIEW"]
TEST_PERMISSION = "decision-test:permission"
ANONYMOUS = "anonymous"
ANONYMOUS_ASSISTANT_ID = "assistant-of-anonymous"
STANDARD_NOT_FOUND = (404, "Not found", None, None)


class World(NamedTuple):
    engine: Engine
    project_key: int
    other_project_key: int


@pytest.fixture
def world(sync_engine) -> World:
    sync(SHIPPED_REGISTRY)
    add_subject(sync_engine, OWNER)
    add_subject(sync_engine, HOLDER)
    project_key = add_lifetime(sync_engine, (OWNER,))
    other_project_key = add_lifetime(sync_engine, ())
    add_object(sync_engine, ASSISTANT, ASSISTANT_ID, OWNER, project_key)
    add_object(sync_engine, SKILL, SKILL_ID, OWNER, project_key)
    add_object(sync_engine, CONVERSATION, CONVERSATION_ID, OWNER, None)
    return World(sync_engine, project_key, other_project_key)


def _run(
    world: World,
    decision: relation.ObjectStatement,
    subject_id: str,
    object_id: str,
    subject_type: SubjectType = SubjectType.USER,
) -> tuple:
    binds = {
        **relation.subject_binds(subject_id, subject_type),
        relation.OBJECT_PARAM: object_id,
        relation.TIME_PARAM: datetime.now(UTC),
    }
    with world.engine.connect() as connection:
        verbs, allowed = connection.execute(select(decision.verbs, decision.allowed), binds).one()
    return (None if verbs is None else sorted(verbs)), allowed


def _allowed(world: World, target_type: ObjectType, operation: str, subject_id: str, object_id: str) -> bool:
    return _run(world, statements.object_statement(target_type, operation), subject_id, object_id)[1]


def _assistant(world: World, operation: str, subject_id: str = HOLDER) -> bool:
    return _allowed(world, ASSISTANT, operation, subject_id, ASSISTANT_ID)


def _grant(world: World, grade: Grade, target_type: ObjectType = ASSISTANT, object_id: str = ASSISTANT_ID) -> None:
    add_grant(world.engine, object_id, PrincipalKind.USER, HOLDER, grade, target_type)


def _holds(world: World, *codes: str, project_key: int | None = None) -> None:
    assign_permissions(world.engine, HOLDER, codes, project_key)


def _deny(world: World, code: str) -> None:
    add_override(world.engine, HOLDER, code, OverrideEffect.DENY)


def test_a_holder_of_the_operation_permission_with_a_view_grant_is_allowed_to_read(world):
    _grant(world, Grade.VIEW)
    _holds(world, "assistant:read", project_key=world.project_key)

    assert _assistant(world, "assistant.read") is True


def test_a_view_grant_without_the_operation_permission_is_denied(world):
    _grant(world, Grade.VIEW)

    assert _run(world, statements.object_statement(ASSISTANT, "assistant.read"), HOLDER, ASSISTANT_ID) == (
        ["VIEW"],
        False,
    )


def test_the_operation_permission_of_another_project_is_not_held_for_the_object(world):
    _grant(world, Grade.VIEW)
    _holds(world, "assistant:read", project_key=world.other_project_key)

    assert _assistant(world, "assistant.read") is False


def test_the_owner_of_a_conversation_with_its_permission_only_project_scoped_is_denied(world):
    assign_permissions(world.engine, OWNER, ["conversation:read"], world.project_key)

    assert _allowed(world, CONVERSATION, "conversation.read", OWNER, CONVERSATION_ID) is False


def test_no_admin_scope_or_conversation_administration_permission_shares_another_users_conversation(world):
    codes = [
        entry.code
        for entry in SHIPPED_REGISTRY.permissions
        if entry.permission_class in (PermissionClass.ADMIN_SCOPE, PermissionClass.CONVERSATION_ADMIN)
    ]
    _holds(world, *codes)
    _holds(world, *codes, project_key=world.project_key)

    for operation in ("conversation.share", "conversation.share-link"):
        decision = statements.object_statement(CONVERSATION, operation)
        assert _run(world, decision, HOLDER, CONVERSATION_ID) == (None, False), operation


CONVERSATION_PERMISSIONS = ("conversation:read", "conversation:use", "conversation:update")


@pytest.mark.parametrize("operation", ["conversation.read", "conversation.use", "conversation.rename"])
def test_the_owner_of_a_conversation_with_no_project_is_allowed_with_platform_scoped_permissions(world, operation):
    assign_permissions(world.engine, OWNER, CONVERSATION_PERMISSIONS)

    assert _allowed(world, CONVERSATION, operation, OWNER, CONVERSATION_ID) is True


@pytest.mark.parametrize(
    ("operation", "expected"),
    [("conversation.read", True), ("conversation.use", True), ("conversation.rename", False)],
)
def test_a_view_use_grantee_of_a_conversation_with_no_project_gets_the_operations_of_its_grade(
    world, operation, expected
):
    _grant(world, Grade.VIEW_USE, CONVERSATION, CONVERSATION_ID)
    _holds(world, *CONVERSATION_PERMISSIONS)

    assert _allowed(world, CONVERSATION, operation, HOLDER, CONVERSATION_ID) is expected


def test_a_use_grant_on_a_skill_with_its_read_permission_is_allowed_to_read(world):
    _grant(world, Grade.USE, SKILL, SKILL_ID)
    _holds(world, "skill:read", project_key=world.project_key)

    assert _allowed(world, SKILL, "skill.read", HOLDER, SKILL_ID) is True


def test_skill_use_any_alone_in_the_skill_project_is_allowed_to_read_the_skill(world):
    _holds(world, any_code(SKILL, Verb.USE), project_key=world.project_key)

    assert _allowed(world, SKILL, "skill.read", HOLDER, SKILL_ID) is True


def test_assistant_use_any_alone_is_denied_reading_the_assistant(world):
    _holds(world, any_code(ASSISTANT, Verb.USE), project_key=world.project_key)

    assert _run(world, statements.object_statement(ASSISTANT, "assistant.read"), HOLDER, ASSISTANT_ID) == (
        ["USE"],
        False,
    )


def test_a_use_grant_on_a_conversation_with_no_project_and_its_read_permission_is_allowed_to_read(world):
    _grant(world, Grade.USE, CONVERSATION, CONVERSATION_ID)
    _holds(world, "conversation:read")

    assert _allowed(world, CONVERSATION, "conversation.read", HOLDER, CONVERSATION_ID) is True


@pytest.mark.parametrize("grade", [Grade.VIEW, Grade.USE, Grade.EDIT, Grade.MANAGE])
def test_any_verb_with_the_list_permission_allows_the_list(world, grade):
    _grant(world, grade)
    _holds(world, "assistant:read", project_key=world.project_key)

    assert _assistant(world, "assistant.list") is True


def test_view_any_in_the_object_project_allows_the_list(world):
    _holds(world, any_code(ASSISTANT, Verb.VIEW), project_key=world.project_key)

    assert _assistant(world, "assistant.list") is True


def test_the_list_permission_without_a_verb_is_denied_the_list(world):
    _holds(world, "assistant:read", project_key=world.project_key)

    assert _assistant(world, "assistant.list") is False


def test_edit_any_alone_is_allowed_a_field_update_on_another_users_assistant(world):
    _holds(world, any_code(ASSISTANT, Verb.EDIT), project_key=world.project_key)

    assert _assistant(world, "assistant.update.system-prompt") is True


def test_a_member_of_an_ended_project_is_denied_a_project_operation_on_its_object(world):
    add_permission(world.engine, TEST_PERMISSION, PermissionClass.PROJECT)
    set_operation(world.engine, "assistant.read", ASSISTANT, permission_code=TEST_PERMISSION)
    _holds(world, TEST_PERMISSION)
    add_member(world.engine, world.project_key, HOLDER)
    decision = statements.object_statement(ASSISTANT, "assistant.read")
    assert _run(world, decision, HOLDER, ASSISTANT_ID) == (None, True)

    end_lifetime(world.engine, world.project_key)

    assert _run(world, decision, HOLDER, ASSISTANT_ID) == (None, False)


def test_a_platform_scoped_any_holder_is_denied_on_an_object_of_an_ended_project_or_a_missing_id(world):
    _holds(world, any_code(ASSISTANT, Verb.EDIT))
    set_operation(world.engine, "assistant.update", ASSISTANT, permission_code=any_code(ASSISTANT, Verb.EDIT))
    decision = statements.object_statement(ASSISTANT, "assistant.update")
    assert _run(world, decision, HOLDER, ASSISTANT_ID)[1] is True

    assert _run(world, decision, HOLDER, "missing-assistant") == (None, False)

    end_lifetime(world.engine, world.project_key)

    assert _run(world, decision, HOLDER, ASSISTANT_ID) == (None, False)


@pytest.mark.parametrize("denied", ["assistant:update", "assistant:update:system-prompt"])
def test_edit_any_with_a_deny_on_the_field_permission_or_its_parent_is_denied_the_field_update(world, denied):
    _holds(world, any_code(ASSISTANT, Verb.EDIT), project_key=world.project_key)
    _deny(world, denied)

    assert _assistant(world, "assistant.update.system-prompt") is False


@pytest.mark.parametrize(
    ("verb", "expected"),
    [
        (Verb.MANAGE, ALL_VERBS),
        (Verb.EDIT, ["EDIT", "USE", "VIEW"]),
        (Verb.VIEW, ["VIEW"]),
        (Verb.USE, ["USE"]),
    ],
)
def test_each_any_permission_gives_the_verbs_it_implies(world, verb, expected):
    _holds(world, any_code(ASSISTANT, verb), project_key=world.project_key)
    operations = {
        "assistant.read": "VIEW",
        "assistant.use": "USE",
        "assistant.update": "EDIT",
        "assistant.delete": "MANAGE",
    }

    for operation, verb_name in operations.items():
        decision = statements.object_statement(ASSISTANT, operation)
        assert _run(world, decision, HOLDER, ASSISTANT_ID) == (expected, verb_name in expected), operation


SHARE_AND_PUBLISH = ("assistant.share", "marketplace.publish")


@pytest.mark.parametrize(("grade", "expected"), [(Grade.EDIT, False), (Grade.MANAGE, True)])
def test_share_and_publish_need_manage(world, grade, expected):
    _grant(world, grade)
    _holds(world, "assistant:share", "marketplace:publish", project_key=world.project_key)

    assert {operation: _assistant(world, operation) for operation in SHARE_AND_PUBLISH} == dict.fromkeys(
        SHARE_AND_PUBLISH, expected
    )


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        (("assistant:update:system-prompt",), False),
        (("assistant:update",), False),
        (("assistant:update", "assistant:update:system-prompt"), True),
    ],
)
def test_a_field_update_needs_the_field_permission_and_its_parent(world, codes, expected):
    _grant(world, Grade.EDIT)
    _holds(world, *codes, project_key=world.project_key)

    assert _assistant(world, "assistant.update.system-prompt") is expected


def test_a_field_update_needs_its_parent_in_the_same_project(world):
    _grant(world, Grade.EDIT)
    _holds(world, "assistant:update:system-prompt", project_key=world.project_key)
    _holds(world, "assistant:update", project_key=world.other_project_key)

    assert _assistant(world, "assistant.update.system-prompt") is False


def test_a_deny_on_the_operation_permission_stops_the_verb_path(world):
    _grant(world, Grade.VIEW)
    _holds(world, "assistant:read", project_key=world.project_key)
    _deny(world, "assistant:read")

    assert _assistant(world, "assistant.read") is False


def test_a_deny_on_the_operation_permission_stops_the_any_path(world):
    _holds(world, any_code(ASSISTANT, Verb.VIEW), project_key=world.project_key)
    _deny(world, "assistant:read")

    assert _assistant(world, "assistant.read") is False


def test_a_deny_on_an_any_permission_stops_only_the_any_path(world):
    _holds(world, any_code(ASSISTANT, Verb.EDIT), project_key=world.project_key)
    _deny(world, any_code(ASSISTANT, Verb.EDIT))
    assert _assistant(world, "assistant.update") is False

    _grant(world, Grade.EDIT)
    _holds(world, "assistant:update", project_key=world.project_key)
    assert _assistant(world, "assistant.update") is True


def test_an_operation_missing_from_the_table_is_denied(world):
    _grant(world, Grade.VIEW)
    _holds(world, "assistant:read", project_key=world.project_key)
    decision = statements.object_statement(ASSISTANT, "assistant.read")
    assert _run(world, decision, HOLDER, ASSISTANT_ID) == (["VIEW"], True)

    delete_operation(world.engine, "assistant.read", ASSISTANT)

    assert _run(world, decision, HOLDER, ASSISTANT_ID) == (["VIEW"], False)


def test_the_same_statement_follows_a_new_verb_of_its_operation(world):
    _grant(world, Grade.EDIT)
    _holds(world, "assistant:update", project_key=world.project_key)
    decision = statements.object_statement(ASSISTANT, "assistant.update")
    assert _run(world, decision, HOLDER, ASSISTANT_ID)[1] is True

    set_operation(world.engine, "assistant.update", ASSISTANT, verb=OperationVerb.MANAGE)

    assert _run(world, decision, HOLDER, ASSISTANT_ID)[1] is False


def test_the_same_statement_follows_a_new_class_of_its_permission(world):
    _grant(world, Grade.EDIT)
    _holds(world, "assistant:update", project_key=world.project_key)
    decision = statements.object_statement(ASSISTANT, "assistant.update")
    assert _run(world, decision, HOLDER, ASSISTANT_ID)[1] is True

    set_permission_class(world.engine, "assistant:update", PermissionClass.PLATFORM)

    assert _run(world, decision, HOLDER, ASSISTANT_ID)[1] is False


def test_the_same_statement_follows_a_new_permission_of_its_operation(world):
    _grant(world, Grade.VIEW)
    _holds(world, "assistant:read", project_key=world.project_key)
    decision = statements.object_statement(ASSISTANT, "assistant.read")
    assert _run(world, decision, HOLDER, ASSISTANT_ID)[1] is True

    set_operation(world.engine, "assistant.read", ASSISTANT, permission_code="assistant:update")

    assert _run(world, decision, HOLDER, ASSISTANT_ID)[1] is False


@pytest.mark.parametrize(("verb", "expected"), [(Verb.VIEW, False), (Verb.MANAGE, True)])
def test_an_operation_moved_to_an_any_permission_takes_its_verb_from_that_permission(world, verb, expected):
    _holds(world, any_code(ASSISTANT, verb), project_key=world.project_key)
    decision = statements.object_statement(ASSISTANT, "assistant.delete")

    set_operation(world.engine, "assistant.delete", ASSISTANT, permission_code=any_code(ASSISTANT, verb))

    assert _run(world, decision, HOLDER, ASSISTANT_ID)[1] is expected


def test_an_operation_moved_to_an_any_permission_of_another_type_is_denied(world):
    _holds(world, any_code(SKILL, Verb.MANAGE), project_key=world.project_key)

    set_operation(world.engine, "assistant.delete", ASSISTANT, permission_code=any_code(SKILL, Verb.MANAGE))

    assert _assistant(world, "assistant.delete") is False


class ClassCase(NamedTuple):
    permission_class: PermissionClass
    scope: str
    member: bool
    access_any: bool
    expected: bool


PLATFORM_SCOPE = "platform"
OBJECT_PROJECT = "object project"
OTHER_PROJECT = "other project"


@pytest.mark.parametrize(
    "case",
    [
        ClassCase(PermissionClass.PROJECT, OBJECT_PROJECT, True, False, True),
        ClassCase(PermissionClass.PROJECT, OBJECT_PROJECT, False, False, False),
        ClassCase(PermissionClass.PROJECT, OBJECT_PROJECT, False, True, True),
        ClassCase(PermissionClass.PROJECT, OTHER_PROJECT, True, False, False),
        ClassCase(PermissionClass.PROJECT_NO_MEMBER_RULE, OBJECT_PROJECT, False, False, True),
        ClassCase(PermissionClass.PROJECT_NO_MEMBER_RULE, OTHER_PROJECT, False, False, False),
        ClassCase(PermissionClass.ADMIN_SCOPE, OBJECT_PROJECT, False, False, True),
        ClassCase(PermissionClass.ADMIN_SCOPE, OTHER_PROJECT, False, False, False),
        ClassCase(PermissionClass.PLATFORM, PLATFORM_SCOPE, False, False, True),
        ClassCase(PermissionClass.PLATFORM, OBJECT_PROJECT, True, False, False),
        ClassCase(PermissionClass.CONVERSATION_ADMIN, PLATFORM_SCOPE, False, False, True),
        ClassCase(PermissionClass.CONVERSATION_ADMIN, OBJECT_PROJECT, True, False, False),
        ClassCase(PermissionClass.OWNED_RECORD, PLATFORM_SCOPE, True, False, False),
        ClassCase(PermissionClass.ANONYMOUS, PLATFORM_SCOPE, True, False, False),
    ],
    ids=lambda case: f"{case.permission_class}-{case.scope}-member={case.member}-access_any={case.access_any}",
)
def test_the_class_of_the_operation_permission_picks_its_rule(world, case):
    scopes = {PLATFORM_SCOPE: None, OBJECT_PROJECT: world.project_key, OTHER_PROJECT: world.other_project_key}
    add_permission(world.engine, TEST_PERMISSION, case.permission_class)
    set_operation(world.engine, "assistant.read", ASSISTANT, permission_code=TEST_PERMISSION)
    _holds(world, TEST_PERMISSION, project_key=scopes[case.scope])
    if case.member:
        add_member(world.engine, world.project_key, HOLDER)
        add_member(world.engine, world.other_project_key, HOLDER)
    if case.access_any:
        _holds(world, "project:access-any", project_key=world.project_key)

    assert _assistant(world, "assistant.read") is case.expected


def test_an_object_operation_of_an_anonymous_permission_allows_the_anonymous_subject_and_no_user(world):
    add_permission(world.engine, TEST_PERMISSION, PermissionClass.ANONYMOUS)
    set_operation(world.engine, "assistant.read", ASSISTANT, permission_code=TEST_PERMISSION)
    _holds(world, TEST_PERMISSION)
    _holds(world, TEST_PERMISSION, project_key=world.project_key)
    decision = statements.object_statement(ASSISTANT, "assistant.read")

    assert _run(world, decision, ANONYMOUS, ASSISTANT_ID, SubjectType.ANONYMOUS)[1] is True
    assert _run(world, decision, HOLDER, ASSISTANT_ID)[1] is False


def test_a_conversation_ignores_a_project_scoped_conversation_administration_permission(world):
    add_permission(world.engine, TEST_PERMISSION, PermissionClass.CONVERSATION_ADMIN)
    set_operation(world.engine, "conversation.read", CONVERSATION, permission_code=TEST_PERMISSION)
    _holds(world, TEST_PERMISSION, project_key=world.project_key)
    assert _allowed(world, CONVERSATION, "conversation.read", HOLDER, CONVERSATION_ID) is False

    _holds(world, TEST_PERMISSION)
    assert _allowed(world, CONVERSATION, "conversation.read", HOLDER, CONVERSATION_ID) is True


def test_the_service_builds_each_statement_one_time():
    assert statements.object_statement(ASSISTANT, "assistant.read") is statements.object_statement(
        ASSISTANT, "assistant.read"
    )


def test_an_operation_name_outside_the_shipped_registry_stops_the_builder():
    with pytest.raises(relation.NotARuleConstantError):
        relation.operation_literal(statements.operation_ref("x'; DROP TABLE codemie.acs_grant; --", ASSISTANT))


ANONYMOUS_READS = [
    pytest.param(CONVERSATION, CONVERSATION_ID, "conversation.read", id="conversation"),
    pytest.param(ASSISTANT, ASSISTANT_ID, "assistant.read", id="assistant"),
    pytest.param(ASSISTANT, ANONYMOUS_ASSISTANT_ID, "assistant.read", id="assistant-owned-by-the-subject-id"),
]


def _share_with_everyone(world: World) -> None:
    add_object(world.engine, ASSISTANT, ANONYMOUS_ASSISTANT_ID, ANONYMOUS, world.project_key)
    for target_type, object_id in ((CONVERSATION, CONVERSATION_ID), (ASSISTANT, ASSISTANT_ID)):
        add_grant(world.engine, object_id, PrincipalKind.EVERYONE, None, Grade.MANAGE, target_type)


def _active_anonymous_subject_row(world: World) -> None:
    add_subject(world.engine, ANONYMOUS)
    add_member(world.engine, world.project_key, ANONYMOUS)
    add_grant(world.engine, ASSISTANT_ID, PrincipalKind.PROJECT, None, Grade.MANAGE, ASSISTANT)
    assign_permissions(world.engine, ANONYMOUS, ["assistant:read", "conversation:read"])
    assign_permissions(world.engine, ANONYMOUS, [any_code(ASSISTANT, Verb.MANAGE)], world.project_key)


@pytest.mark.parametrize("subject_row", [False, True], ids=["no-subject-row", "active-subject-row"])
@pytest.mark.parametrize(("target_type", "object_id", "operation"), ANONYMOUS_READS)
def test_the_anonymous_subject_gets_no_verb_and_no_read_whatever_the_subject_table_holds_for_its_id(
    world, subject_row, target_type, object_id, operation
):
    _share_with_everyone(world)
    if subject_row:
        _active_anonymous_subject_row(world)

    decision = statements.object_statement(target_type, operation)
    assert _run(world, decision, ANONYMOUS, object_id, SubjectType.ANONYMOUS) == (None, False)


@pytest.mark.parametrize(("target_type", "object_id", "operation"), ANONYMOUS_READS)
def test_a_user_subject_holding_the_rows_of_the_anonymous_id_reads_each_object(
    world, target_type, object_id, operation
):
    _share_with_everyone(world)
    _active_anonymous_subject_row(world)

    verbs, allowed = _run(world, statements.object_statement(target_type, operation), ANONYMOUS, object_id)
    assert (verbs is not None and "VIEW" in verbs, allowed) == (True, True)


@pytest.mark.parametrize("subject_row", [False, True], ids=["no-subject-row", "active-subject-row"])
@pytest.mark.parametrize(
    ("model", "object_id", "operation"),
    [
        pytest.param(Conversation, CONVERSATION_ID, "conversation.read", id="conversation"),
        pytest.param(Assistant, ASSISTANT_ID, "assistant.read", id="assistant"),
    ],
)
def test_authorize_refuses_the_anonymous_read_of_an_object_shared_with_everyone_with_the_standard_404(
    world, subject_row, model, object_id, operation
):
    set_mode(world.engine, AcsMode.ENFORCE)
    save_conversation(id=CONVERSATION_ID)
    save_assistant(id=ASSISTANT_ID)
    _share_with_everyone(world)
    if subject_row:
        _active_anonymous_subject_row(world)

    with pytest.raises(AcsNotFoundError) as caught:
        authorize(make_anonymous_context("corr", stream=False), operation, ObjectTarget(model, object_id))

    assert (caught.value.code, caught.value.message, caught.value.details, caught.value.help) == STANDARD_NOT_FOUND


LABEL_OBJECTS = {ASSISTANT: ASSISTANT_ID, CONVERSATION: CONVERSATION_ID}


def _label_run(world: World, target_type: ObjectType, operation: str) -> tuple:
    decision = statements.object_statement(target_type, operation)
    return _run(world, decision, TEST_LABEL, LABEL_OBJECTS[target_type], SubjectType.SYSTEM)


def _label_verdicts(world: World) -> dict[tuple[ObjectType, str], tuple]:
    return {
        (target_type, operation): _label_run(world, target_type, operation)
        for target_type in LABEL_OBJECTS
        for operation in object_operation_names(target_type)
    }


def _listed_verdicts() -> dict[tuple[ObjectType, str], tuple]:
    return {
        (target_type, operation): (None, (operation, target_type) in LISTED_OPERATIONS)
        for target_type in LABEL_OBJECTS
        for operation in object_operation_names(target_type)
    }


@pytest.mark.parametrize(
    ("model", "object_id", "operation"),
    [
        pytest.param(Assistant, ASSISTANT_ID, LISTED_ASSISTANT_OPERATION.name, id="assistant"),
        pytest.param(Conversation, CONVERSATION_ID, LISTED_CONVERSATION_OPERATION.name, id="conversation"),
    ],
)
def test_in_enforce_a_system_label_is_allowed_each_object_operation_it_lists_with_no_verb(
    world, monkeypatch, model, object_id, operation
):
    declare_test_label(monkeypatch)
    set_mode(world.engine, AcsMode.ENFORCE)
    save_conversation(id=CONVERSATION_ID)
    save_assistant(id=ASSISTANT_ID)

    with system_context(TEST_LABEL) as context:
        decision = authorize(context, operation, ObjectTarget(model, object_id))

    assert (decision.allowed, decision.found, decision.verbs, decision.mode) == (
        True,
        True,
        frozenset(),
        AcsMode.ENFORCE,
    )


def test_an_everyone_grant_gives_a_system_label_no_verb_and_no_other_object_operation(world, monkeypatch):
    declare_test_label(monkeypatch)
    for target_type, object_id in LABEL_OBJECTS.items():
        add_grant(world.engine, object_id, PrincipalKind.EVERYONE, None, Grade.MANAGE, target_type)

    assert _label_verdicts(world) == _listed_verdicts()


def test_the_rows_an_acs_subject_with_the_label_id_holds_give_the_label_no_other_object_operation(world, monkeypatch):
    declare_test_label(monkeypatch)
    add_grant(world.engine, CONVERSATION_ID, PrincipalKind.EVERYONE, None, Grade.MANAGE, CONVERSATION)
    seed_label_subject_rows(world.engine, world.project_key, (ASSISTANT, ASSISTANT_ID))
    codes = [entry.code for entry in SHIPPED_REGISTRY.permissions]
    assign_permissions(world.engine, TEST_LABEL, codes)
    assign_permissions(world.engine, TEST_LABEL, codes, world.project_key)

    assert _label_verdicts(world) == _listed_verdicts()


def test_a_listed_object_operation_on_an_object_of_an_ended_project_is_denied_to_the_label(world, monkeypatch):
    declare_test_label(monkeypatch)
    assert _label_run(world, ASSISTANT, LISTED_ASSISTANT_OPERATION.name) == (None, True)

    end_lifetime(world.engine, world.project_key)

    assert _label_run(world, ASSISTANT, LISTED_ASSISTANT_OPERATION.name) == (None, False)
