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

from dataclasses import replace

import pytest
from sqlalchemy import column, literal_column

from codemie_acs.repository.legacy_tables import workflows
from codemie_acs.service.registry.entries import (
    FieldProjection,
    MethodTableEntry,
    OperationEntry,
    PermissionEntry,
    Registry,
    RoleEntry,
    RolePermissionEntry,
    RouteLink,
)
from codemie_acs.service.registry.type_rules import TYPE_RULES
from codemie_acs.vocabulary import ObjectType, OperationVerb, PermissionClass, Verb
from tests.codemie_acs.test_role_tables import MALFORMED_PERMISSION_CODES

VIEW = PermissionEntry("p:view", PermissionClass.OBJECT, "View")
FULL_RULES = {entry.type: entry for entry in TYPE_RULES}
ASSISTANT_RULE = FULL_RULES[ObjectType.ASSISTANT]
WORKFLOW_RULE = FULL_RULES[ObjectType.WORKFLOW]
CONVERSATION_RULE = FULL_RULES[ObjectType.CONVERSATION]


def test_duplicate_operation_key_is_rejected():
    with pytest.raises(ValueError, match="operation"):
        Registry(
            revision=1,
            permissions=(VIEW,),
            type_rules=(ASSISTANT_RULE,),
            operations=(
                OperationEntry("read", "p:view", ObjectType.ASSISTANT, OperationVerb.VIEW),
                OperationEntry("read", "p:view", ObjectType.ASSISTANT, OperationVerb.USE),
            ),
            resources=("p", "assistant"),
        )


@pytest.mark.parametrize("code", MALFORMED_PERMISSION_CODES)
def test_malformed_permission_code_is_rejected(code):
    with pytest.raises(ValueError, match="code format"):
        Registry(
            revision=1,
            permissions=(PermissionEntry(code, PermissionClass.OBJECT, "Malformed"),),
            resources=("p", "assistant", "Assistant", "assistant_x", "аssistant"),
        )


def test_role_permission_of_an_unknown_permission_is_rejected():
    with pytest.raises(ValueError, match="'p:nope'"):
        Registry(
            revision=1,
            permissions=(VIEW,),
            roles=(RoleEntry("viewer", "Viewer"),),
            role_permissions=(RolePermissionEntry("viewer", "p:view"), RolePermissionEntry("viewer", "p:nope")),
            resources=("p",),
        )


def test_parent_absent_from_the_registry_is_rejected():
    with pytest.raises(ValueError, match="parent"):
        Registry(
            revision=1,
            permissions=(PermissionEntry("p:view:name", PermissionClass.OBJECT, "View name", parent_code="p:view"),),
            resources=("p",),
        )


def test_one_error_names_every_problem():
    with pytest.raises(ValueError) as error:
        Registry(
            revision=1,
            permissions=(
                VIEW,
                VIEW,
                PermissionEntry("assitant:read", PermissionClass.OBJECT, "Read"),
                PermissionEntry("Bad", PermissionClass.OBJECT, "Bad"),
            ),
            roles=(RoleEntry("viewer", "Viewer", assign_permission_code="p:nope"),),
            role_permissions=(RolePermissionEntry("db_role", "p:view"),),
            resources=("p",),
        )

    problems = str(error.value).splitlines()[1:]
    assert problems == [
        "- it holds the permission 'p:view' more than once",
        "- the permission 'assitant:read' is of the resource 'assitant', which it does not list",
        "- the permission 'Bad' breaks the code format",
        "- it gives a permission to the role 'db_role', which it does not hold",
        "- it makes 'p:nope' the assign permission of the role 'viewer' but does not hold it",
    ]


PLATFORM = PermissionEntry("p:run", PermissionClass.PLATFORM, "Run")
OWNED = PermissionEntry("p:own", PermissionClass.OWNED_RECORD, "Own")
FIELD = PermissionEntry("p:view:name", PermissionClass.OBJECT, "View name", parent_code="p:view")
ASSISTANT_FIELD = PermissionEntry("assistant:update:name", PermissionClass.OBJECT, "Update name")
READ = OperationEntry("p.read", "p:view", ObjectType.ASSISTANT, OperationVerb.VIEW)
RUN = OperationEntry("p.run", "p:run")


def _registry(**parts) -> Registry:
    return Registry(
        revision=1,
        permissions=(VIEW, PLATFORM, OWNED, FIELD, ASSISTANT_FIELD),
        **{
            "resources": ("p", "assistant"),
            "operations": (READ, RUN),
            "type_rules": (ASSISTANT_RULE,),
            **parts,
        },
    )


def _problems(**parts) -> list[str]:
    with pytest.raises(ValueError) as error:
        _registry(**parts)
    return str(error.value).splitlines()[1:]


def test_an_operation_of_an_unknown_permission_is_rejected():
    assert _problems(operations=(READ, OperationEntry("p.nope", "p:nope"))) == [
        "- the operation 'p.nope' names the permission 'p:nope', which the registry does not hold"
    ]


def test_an_operation_of_a_type_with_no_type_rule_is_rejected():
    problems = _problems(operations=(OperationEntry("p.read", "p:view", ObjectType.WORKFLOW, OperationVerb.VIEW),))

    assert problems == ["- the operation 'p.read' of the type 'workflow' is of a type with no type rule"]


@pytest.mark.parametrize(
    "operation",
    (
        OperationEntry("p.own", "p:own", ObjectType.ASSISTANT, None),
        OperationEntry("p.own", "p:own", None, OperationVerb.USE),
    ),
)
def test_an_operation_with_only_one_of_type_and_verb_is_rejected(operation):
    assert "'p.own'" in "\n".join(_problems(operations=(operation,)))
    assert any("a type and a verb, or neither" in problem for problem in _problems(operations=(operation,)))


@pytest.mark.parametrize(
    "operation",
    (
        OperationEntry("p.bare", "p:view"),
        OperationEntry("p.bare", "p:view", ObjectType.ASSISTANT, None),
    ),
)
def test_an_object_operation_with_no_type_or_no_verb_is_rejected(operation):
    problems = _problems(operations=(operation,))

    assert any("'p.bare'" in problem and "object permission" in problem for problem in problems)


def _share_link_registry(operation: OperationEntry) -> Registry:
    return Registry(
        revision=1,
        permissions=(VIEW, PermissionEntry("conversation:read", PermissionClass.OBJECT, "Read")),
        resources=("p", "assistant", "conversation"),
        type_rules=(ASSISTANT_RULE, CONVERSATION_RULE),
        operations=(operation,),
    )


@pytest.mark.parametrize(
    "operation",
    (
        OperationEntry("conversation.read-by-link", "p:view", ObjectType.CONVERSATION),
        OperationEntry("conversation.read-by-link", "conversation:read", ObjectType.ASSISTANT),
        OperationEntry("conversation.read-by-link", "conversation:read"),
    ),
    ids=("another permission", "another type", "no type"),
)
def test_the_share_link_name_on_another_row_with_no_verb_is_rejected(operation):
    with pytest.raises(ValueError, match="read-by-link"):
        _share_link_registry(operation)


def test_a_platform_operation_with_a_type_is_rejected():
    problems = _problems(operations=(OperationEntry("p.run", "p:run", ObjectType.ASSISTANT, OperationVerb.USE),))

    assert any("'p.run'" in problem and "platform permission" in problem for problem in problems)


def test_a_route_link_to_an_unknown_operation_is_rejected():
    problems = _problems(route_links=(RouteLink("POST", "/p", (("p.read", ObjectType.ASSISTANT), ("p.nope", None))),))

    assert problems == ["- the route 'POST /p' names the operation 'p.nope', which the registry does not hold"]


def test_a_route_link_to_a_known_name_of_another_type_is_rejected():
    problems = _problems(route_links=(RouteLink("GET", "/p", (("p.read", None),)),))

    assert problems == ["- the route 'GET /p' names the operation 'p.read', which the registry does not hold"]


def test_a_method_table_key_of_an_unknown_operation_is_rejected():
    problems = _problems(method_tables=(MethodTableEntry("calls", "run", (("p.nope", ObjectType.ASSISTANT),)),))

    assert problems == [
        "- the key 'run' of the method table 'calls' names the operation 'p.nope' of the type 'assistant', "
        "which the registry does not hold"
    ]


def test_a_projection_of_a_type_with_no_type_rule_is_rejected():
    problems = _problems(projections=(FieldProjection(ObjectType.SKILL, "content", Verb.VIEW),))

    assert problems == ["- the projection 'content' of the type 'skill' is of a type with no type rule"]


def test_a_projection_of_an_unknown_update_permission_is_rejected():
    problems = _problems(projections=(FieldProjection(ObjectType.ASSISTANT, "name", Verb.EDIT, "p:update:name"),))

    assert problems == [
        "- the projection 'name' of the type 'assistant' names the update permission 'p:update:name', "
        "which the registry does not hold"
    ]


@pytest.mark.parametrize("permission", ("p:view:name", "p:run"))
def test_a_projection_naming_no_field_update_permission_of_its_type_is_rejected(permission):
    problems = _problems(projections=(FieldProjection(ObjectType.ASSISTANT, "name", Verb.EDIT, permission),))

    assert problems == [
        f"- the projection 'name' of the type 'assistant' names the update permission {permission!r}, "
        "which is not a field update permission of the type 'assistant'"
    ]


def test_a_route_a_table_key_and_a_projection_twice_are_rejected():
    link = RouteLink("GET", "/p/{id}", (("p.read", ObjectType.ASSISTANT),))
    key = MethodTableEntry("calls", "run", (("p.run", None),))
    projection = FieldProjection(ObjectType.ASSISTANT, "name", Verb.VIEW)

    problems = _problems(route_links=(link, link), method_tables=(key, key), projections=(projection, projection))

    assert problems == [
        "- it holds the route ('GET', '/p/{id}') more than once",
        "- it holds the method table key ('calls', 'run') more than once",
        "- it holds the projection ('assistant', 'name') more than once",
    ]


def test_a_type_rule_with_no_verbs_is_rejected():
    problems = _problems(type_rules=(replace(ASSISTANT_RULE, verbs=frozenset()),))

    assert problems == ["- the type rule of the type 'assistant' has no verbs"]


def test_an_owner_over_a_column_of_another_declared_table_is_rejected():
    problems = _problems(
        type_rules=(replace(ASSISTANT_RULE, owner=workflows.c.created_by), WORKFLOW_RULE),
        resources=("p", "assistant", "workflow"),
    )

    assert problems == [
        "- the type rule of the type 'assistant' has the owner over the column 'workflows.created_by', "
        "which is not of its table 'assistants'"
    ]


@pytest.mark.parametrize("part", ("id_column", "project", "row_condition"))
def test_every_expression_of_a_type_rule_is_held_to_its_own_table(part):
    problems = _problems(type_rules=(replace(ASSISTANT_RULE, **{part: workflows.c.project == "x"}),))

    assert len(problems) == 1
    assert "'assistant'" in problems[0]
    assert "'workflows.project'" in problems[0]


def test_an_owner_over_a_column_of_no_table_is_rejected():
    problems = _problems(type_rules=(replace(ASSISTANT_RULE, owner=column("x")),))

    assert problems == [
        "- the type rule of the type 'assistant' has the owner over the column 'x', "
        "which is not of its table 'assistants'"
    ]


def test_two_type_rules_on_one_table_are_rejected_and_each_names_its_type():
    shared = replace(ASSISTANT_RULE, type=ObjectType.WORKFLOW)

    problems = _problems(type_rules=(ASSISTANT_RULE, shared), resources=("p", "assistant", "workflow"))

    assert problems == [
        "- the type rule of the type 'assistant' shares the table 'assistants' with another type rule",
        "- the type rule of the type 'workflow' shares the table 'assistants' with another type rule",
    ]


def test_a_type_rule_of_an_unregistered_resource_is_rejected():
    problems = _problems(type_rules=(replace(ASSISTANT_RULE, type=ObjectType.WORKFLOW),), operations=())

    assert problems == [
        "- the type rule of the type 'workflow' names the resource 'workflow', which the registry does not list"
    ]


def test_a_suspended_flag_over_another_table_is_rejected():
    problems = _problems(type_rules=(replace(ASSISTANT_RULE, suspended_flag=column("x") == literal_column("'y'")),))

    assert len(problems) == 1
    assert "the suspended flag over the column 'x'" in problems[0]
