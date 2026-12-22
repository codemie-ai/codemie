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
from sqlalchemy import column, literal_column, table
from sqlalchemy.dialects.postgresql import JSONB

from codemie_acs.repository.legacy_tables import assistants, workflows
from codemie_acs.service.registry import owned_class_for
from codemie_acs.service.registry.entries import (
    FieldProjection,
    GovernedHost,
    MethodTableEntry,
    OperationEntry,
    OperationKey,
    OwnedClassEntry,
    PermissionEntry,
    ProjectHost,
    Registry,
    RoleEntry,
    RolePermissionEntry,
    RouteLink,
    SystemAuthorityEntry,
)
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.type_rules import TYPE_RULES
from codemie_acs.vocabulary import ObjectType, OperationVerb, PermissionClass, TargetKind, Verb
from tests.codemie_acs.owned_classes import declare_owned_classes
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
OWN = OperationEntry("p.own", "p:own")
OWN_ON_ASSISTANT = OperationEntry("p.own-mapping", "p:own", ObjectType.ASSISTANT, OperationVerb.USE)


def _registry(**parts) -> Registry:
    return Registry(
        revision=1,
        permissions=(VIEW, PLATFORM, OWNED, FIELD, ASSISTANT_FIELD),
        **{
            "resources": ("p", "assistant"),
            "operations": (READ, RUN, OWN, OWN_ON_ASSISTANT),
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


@pytest.mark.parametrize(
    "type_or_verb",
    ({"type": ObjectType.ASSISTANT}, {"verb": Verb.EDIT}),
    ids=("no-verb", "no-type"),
)
def test_an_admin_scope_permission_of_a_type_rule_type_with_no_type_or_no_verb_is_rejected(type_or_verb):
    permission = PermissionEntry(
        "assistant:edit-any", PermissionClass.ADMIN_SCOPE, "assistant:edit-any", **type_or_verb
    )

    with pytest.raises(ValueError) as error:
        Registry(
            revision=1,
            permissions=(permission,),
            operations=(OperationEntry("assistant.edit-any", "assistant:edit-any"),),
            resources=("assistant",),
            type_rules=(ASSISTANT_RULE,),
        )

    assert str(error.value).splitlines()[1:] == [
        "- the admin-scope permission 'assistant:edit-any' has no type or no verb"
    ]


@pytest.mark.parametrize(
    ("permission", "problem"),
    [
        (
            PermissionEntry(
                "assistant:view-any",
                PermissionClass.ADMIN_SCOPE,
                "assistant:view-any",
                type=ObjectType.ASSISTANT,
                verb=Verb.MANAGE,
            ),
            "- the permission 'assistant:view-any' has the type and verb of 'assistant:manage-any'",
        ),
        (
            PermissionEntry(
                "assistant:manage-llm-key",
                PermissionClass.ADMIN_SCOPE,
                "assistant:manage-llm-key",
                type=ObjectType.ASSISTANT,
                verb=Verb.MANAGE,
            ),
            "- the permission 'assistant:manage-llm-key' has the type and verb of 'assistant:manage-any'",
        ),
        (
            PermissionEntry(
                "assistant:view-any",
                PermissionClass.OBJECT,
                "assistant:view-any",
                type=ObjectType.ASSISTANT,
                verb=Verb.VIEW,
            ),
            "- the permission 'assistant:view-any' has a type or a verb but is not admin-scope",
        ),
    ],
    ids=("other-any-code", "not-an-any-code", "not-admin-scope"),
)
def test_a_permission_whose_type_and_verb_do_not_give_its_admin_scope_any_code_is_rejected(permission, problem):
    with pytest.raises(ValueError) as error:
        Registry(
            revision=1,
            permissions=(permission,),
            resources=("assistant",),
            type_rules=(ASSISTANT_RULE,),
        )

    assert str(error.value).splitlines()[1:] == [problem]


MEMBER_MARKER_PROBLEM = "- permission {code} has the member marker but is not admin-scope with no type and no verb"


@pytest.mark.parametrize(
    "permission",
    [
        PermissionEntry(
            "assistant:edit-any",
            PermissionClass.ADMIN_SCOPE,
            "assistant:edit-any",
            type=ObjectType.ASSISTANT,
            verb=Verb.EDIT,
            member_part=True,
        ),
        PermissionEntry("user:update", PermissionClass.PLATFORM, "user:update", member_part=True),
    ],
    ids=("typed-any", "platform"),
)
def test_the_member_marker_on_a_typed_or_non_admin_scope_permission_is_rejected(permission):
    with pytest.raises(ValueError) as error:
        Registry(
            revision=1,
            permissions=(permission,),
            resources=("assistant", "user"),
            type_rules=(ASSISTANT_RULE,),
        )

    assert str(error.value).splitlines()[1:] == [MEMBER_MARKER_PROBLEM.format(code=repr(permission.code))]


def test_an_admin_scope_permission_outside_the_type_rule_types_needs_no_type_or_verb():
    permissions = (
        PermissionEntry("workflow:edit-any", PermissionClass.ADMIN_SCOPE, "workflow:edit-any"),
        PermissionEntry("assistant:manage-llm-key", PermissionClass.ADMIN_SCOPE, "assistant:manage-llm-key"),
    )

    registry = Registry(
        revision=1,
        permissions=permissions,
        operations=tuple(OperationEntry(entry.code.replace(":", "."), entry.code) for entry in permissions),
        resources=("assistant", "workflow"),
        type_rules=(ASSISTANT_RULE,),
    )

    assert registry.permissions == permissions


TYPED_ADMIN = PermissionEntry(
    "assistant:edit-any", PermissionClass.ADMIN_SCOPE, "assistant:edit-any", type=ObjectType.ASSISTANT, verb=Verb.EDIT
)


def test_the_context_operations_are_the_untyped_operations_of_a_project_platform_administration_or_anonymous_class():
    classes = {
        "p:platform": PermissionClass.PLATFORM,
        "p:project": PermissionClass.PROJECT,
        "p:no-member-rule": PermissionClass.PROJECT_NO_MEMBER_RULE,
        "p:conversation-admin": PermissionClass.CONVERSATION_ADMIN,
        "p:untyped-admin": PermissionClass.ADMIN_SCOPE,
        "p:owned": PermissionClass.OWNED_RECORD,
        "p:anonymous": PermissionClass.ANONYMOUS,
    }
    registry = Registry(
        revision=1,
        permissions=(
            VIEW,
            TYPED_ADMIN,
            *(PermissionEntry(code, permission_class, code) for code, permission_class in classes.items()),
        ),
        operations=(
            READ,
            OperationEntry("p.typed-admin", TYPED_ADMIN.code),
            *(OperationEntry(f"p.{code.removeprefix('p:')}", code) for code in classes),
        ),
        resources=("p", "assistant"),
        type_rules=(ASSISTANT_RULE,),
    )

    assert registry.context_operations == (
        "p.anonymous",
        "p.conversation-admin",
        "p.no-member-rule",
        "p.platform",
        "p.project",
        "p.untyped-admin",
    )
    assert registry.context_targets["p.anonymous"] is TargetKind.NONE


ANY_SCOPE = PermissionEntry("p:manage-any", PermissionClass.ADMIN_SCOPE, "Manage any")
OWN_OPERATION = OperationEntry("p.own", "p:own", any_permission_code="p:manage-any")


def _any_link_registry(*, permissions=(), operations=()) -> Registry:
    return Registry(
        revision=1,
        permissions=(OWNED, PLATFORM, *permissions),
        operations=operations,
        resources=("p", "assistant"),
        type_rules=(ASSISTANT_RULE,),
    )


def _any_link_problems(*, permissions=(), operations=()) -> list[str]:
    with pytest.raises(ValueError) as error:
        _any_link_registry(permissions=permissions, operations=operations)
    return str(error.value).splitlines()[1:]


def test_an_owned_record_operation_linked_to_an_untyped_admin_scope_permission_loads():
    registry = _any_link_registry(permissions=(ANY_SCOPE,), operations=(OWN_OPERATION,))

    assert registry.operations == (OWN_OPERATION,)


def test_an_any_link_from_an_operation_that_is_not_an_owned_record_operation_is_rejected():
    assert _any_link_problems(
        permissions=(ANY_SCOPE,),
        operations=(OperationEntry("p.run", "p:run", any_permission_code="p:manage-any"),),
    ) == ["- the operation 'p.run' names the any permission 'p:manage-any' but its permission 'p:run' is not own"]


def test_an_any_link_to_a_typed_any_permission_is_rejected():
    typed = PermissionEntry(
        "assistant:edit-any",
        PermissionClass.ADMIN_SCOPE,
        "Edit any",
        type=ObjectType.ASSISTANT,
        verb=Verb.EDIT,
    )

    assert _any_link_problems(
        permissions=(typed,),
        operations=(OperationEntry("p.own", "p:own", any_permission_code="assistant:edit-any"),),
    ) == ["- the operation 'p.own' names the any permission 'assistant:edit-any', which has a type or a verb"]


def test_an_any_link_to_a_member_marker_permission_is_rejected():
    member = PermissionEntry("p:access-any", PermissionClass.ADMIN_SCOPE, "Access any", member_part=True)

    assert _any_link_problems(
        permissions=(member,),
        operations=(OperationEntry("p.own", "p:own", any_permission_code="p:access-any"),),
    ) == ["- the operation 'p.own' names the any permission 'p:access-any', which has the member marker"]


def test_an_any_link_to_a_permission_that_is_not_admin_scope_is_rejected():
    assert _any_link_problems(
        operations=(OperationEntry("p.own", "p:own", any_permission_code="p:run"),),
    ) == ["- the operation 'p.own' names the any permission 'p:run', which is not admin-scope"]


def test_an_any_link_to_an_unknown_permission_is_rejected():
    assert _any_link_problems(
        operations=(OperationEntry("p.own", "p:own", any_permission_code="p:nope-any"),),
    ) == ["- the operation 'p.own' names the any permission 'p:nope-any', which the registry does not hold"]


def test_an_admin_scope_permission_with_no_reader_is_rejected():
    assert _any_link_problems(permissions=(ANY_SCOPE,)) == [
        "- the admin-scope permission 'p:manage-any' has no reader: no type and verb, no member marker, "
        "and no operation names it"
    ]


def test_an_admin_scope_permission_that_is_the_own_permission_of_an_operation_has_a_reader():
    registry = _any_link_registry(
        permissions=(ANY_SCOPE,), operations=(OperationEntry("p.manage-any", "p:manage-any"),)
    )

    assert registry.permission_classes["p:manage-any"] is PermissionClass.ADMIN_SCOPE


def test_an_admin_scope_permission_with_the_member_marker_has_a_reader():
    member = PermissionEntry("p:access-any", PermissionClass.ADMIN_SCOPE, "Access any", member_part=True)

    registry = _any_link_registry(permissions=(member,))

    assert registry.permission_classes["p:access-any"] is PermissionClass.ADMIN_SCOPE


WORKFLOW_OWNED_CLASS = OwnedClassEntry(
    table=workflows,
    id_column=workflows.c.id,
    owner=workflows.c.created_by["id"].astext == "u",
    operations=(OWN.name,),
)
OTHER_WORKFLOWS = table("workflows", column("missing"), column("project"))


class WorkflowModel:
    __table__ = workflows


class UnmappedModel:
    pass


def test_an_owned_class_over_columns_of_its_own_table_loads():
    registry = _registry(owned_classes=(WORKFLOW_OWNED_CLASS,))

    assert registry.owned_classes == (WORKFLOW_OWNED_CLASS,)


def test_an_owner_of_an_owned_class_over_a_column_of_another_table_is_rejected():
    owned_class = replace(WORKFLOW_OWNED_CLASS, owner=assistants.c.created_by["id"].astext == "u")

    problems = _problems(owned_classes=(owned_class,))

    assert problems == [
        "- the owned class of the table 'workflows' has the owner over the column 'assistants.created_by', "
        "which is not of its table 'workflows'"
    ]


def test_an_owner_of_an_owned_class_over_a_column_of_no_table_is_rejected():
    problems = _problems(owned_classes=(replace(WORKFLOW_OWNED_CLASS, owner=column("x") == "u"),))

    assert problems == [
        "- the owned class of the table 'workflows' has the owner over the column 'x', "
        "which is not of its table 'workflows'"
    ]


SAME_NAMED_ASSISTANTS = table("assistants", column("created_by", JSONB))
SAME_NAMED_WORKFLOWS = table("workflows", column("created_by", JSONB))


@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        (
            {"type_rules": (replace(ASSISTANT_RULE, owner=SAME_NAMED_ASSISTANTS.c.created_by["id"].astext == "u"),)},
            "- the type rule of the type 'assistant' has the owner over the column 'assistants.created_by', "
            "which is not of its table 'assistants'",
        ),
        (
            {
                "owned_classes": (
                    replace(WORKFLOW_OWNED_CLASS, owner=SAME_NAMED_WORKFLOWS.c.created_by["id"].astext == "u"),
                )
            },
            "- the owned class of the table 'workflows' has the owner over the column 'workflows.created_by', "
            "which is not of its table 'workflows'",
        ),
    ],
    ids=["type rule", "owned class"],
)
def test_an_owner_over_a_same_named_column_of_another_table_object_is_rejected(parts, expected):
    assert expected in _problems(**parts)


def test_an_owned_class_with_a_governed_host_of_a_type_with_no_type_rule_is_rejected():
    owned_class = replace(WORKFLOW_OWNED_CLASS, host=GovernedHost(ObjectType.WORKFLOW, workflows.c.id))

    problems = _problems(owned_classes=(owned_class,))

    assert "- the owned class of the table 'workflows' has a host of the type 'workflow', which has no type rule" in (
        problems
    )


def test_an_owned_class_with_hosts_over_columns_of_its_own_table_loads():
    governed = replace(
        WORKFLOW_OWNED_CLASS,
        operations=(OWN_ON_ASSISTANT.name,),
        host=GovernedHost(ObjectType.ASSISTANT, workflows.c.project),
    )
    project = replace(WORKFLOW_OWNED_CLASS, host=ProjectHost(workflows.c.project))

    assert _registry(owned_classes=(governed,)).owned_classes == (governed,)
    assert _registry(owned_classes=(project,)).owned_classes == (project,)


@pytest.mark.parametrize(
    ("owned_class", "name"),
    [
        (replace(WORKFLOW_OWNED_CLASS, id_column=OTHER_WORKFLOWS.c.missing), "id column"),
        (
            replace(
                WORKFLOW_OWNED_CLASS,
                operations=(OWN_ON_ASSISTANT.name,),
                host=GovernedHost(ObjectType.ASSISTANT, OTHER_WORKFLOWS.c.missing),
            ),
            "host id column",
        ),
        (replace(WORKFLOW_OWNED_CLASS, host=ProjectHost(OTHER_WORKFLOWS.c.missing)), "host project column"),
    ],
)
def test_an_owned_class_naming_a_column_its_table_lacks_is_rejected(owned_class, name):
    problems = _problems(owned_classes=(owned_class,))

    assert problems == [
        f"- the owned class of the table 'workflows' has the {name} over the column 'workflows.missing', "
        "which is not of its table 'workflows'"
    ]


def test_two_owned_classes_on_one_table_are_rejected():
    problems = _problems(owned_classes=(WORKFLOW_OWNED_CLASS, WORKFLOW_OWNED_CLASS))

    assert "- it holds the owned class 'workflows' more than once" in problems


def test_an_owned_class_that_names_no_operation_is_rejected():
    problems = _problems(owned_classes=(replace(WORKFLOW_OWNED_CLASS, operations=()),))

    assert problems == ["- the owned class of the table 'workflows' names no operation"]


@pytest.mark.parametrize(
    ("operations", "host", "expected"),
    [
        (("p.nope",), None, "the operation 'p.nope'"),
        ((RUN.name,), None, "the operation 'p.run'"),
        (
            (OWN.name,),
            GovernedHost(ObjectType.ASSISTANT, workflows.c.project),
            "the operation 'p.own' of the type 'assistant'",
        ),
        ((OWN_ON_ASSISTANT.name,), None, "the operation 'p.own-mapping'"),
    ],
    ids=["unknown", "not own", "own of no host type", "own of another host type"],
)
def test_an_owned_class_naming_an_operation_that_is_not_an_own_operation_of_its_host_type_is_rejected(
    operations, host, expected
):
    problems = _problems(owned_classes=(replace(WORKFLOW_OWNED_CLASS, operations=operations, host=host),))

    assert problems == [
        f"- the owned class of the table 'workflows' names {expected}, "
        "which is not an owned-record operation of its host type"
    ]


def test_an_own_operation_named_by_two_owned_classes_is_rejected():
    other = OwnedClassEntry(
        table=assistants, id_column=assistants.c.id, owner=assistants.c.project == "u", operations=(OWN.name,)
    )

    problems = _problems(owned_classes=(WORKFLOW_OWNED_CLASS, other))

    assert problems == ["- the operation 'p.own' is named by more than one owned class"]


def test_the_shipped_registry_holds_no_owned_class():
    assert SHIPPED_REGISTRY.owned_classes == ()
    assert owned_class_for(WorkflowModel) is None


def test_an_owned_class_is_found_by_the_table_of_its_model_only_under_a_registry_that_holds_it(monkeypatch):
    owned_class = replace(WORKFLOW_OWNED_CLASS, operations=("user-preference.manage",))
    declare_owned_classes(monkeypatch, replace(SHIPPED_REGISTRY, owned_classes=(owned_class,)))

    assert owned_class_for(WorkflowModel) is owned_class
    assert owned_class_for(UnmappedModel) is None


FIELD_UPDATE = OperationEntry(
    "assistant.update.name", "assistant:update:name", ObjectType.ASSISTANT, OperationVerb.EDIT
)
OTHER_FIELD_UPDATE = OperationEntry(
    "assistant.update.name-again", "assistant:update:name", ObjectType.ASSISTANT, OperationVerb.EDIT
)
NAME_PROJECTION = FieldProjection(ObjectType.ASSISTANT, "name", Verb.EDIT, "assistant:update:name")


def test_a_projection_naming_an_update_permission_that_no_object_operation_carries_is_rejected():
    problems = _problems(projections=(NAME_PROJECTION,))

    assert problems == [
        "- the projection 'name' of the type 'assistant' names the update permission 'assistant:update:name', "
        "which no object operation of the type 'assistant' carries"
    ]


def test_a_projection_naming_an_update_permission_that_two_object_operations_carry_is_rejected():
    problems = _problems(
        operations=(READ, RUN, OWN, OWN_ON_ASSISTANT, FIELD_UPDATE, OTHER_FIELD_UPDATE), projections=(NAME_PROJECTION,)
    )

    assert problems == [
        "- the projection 'name' of the type 'assistant' names the update permission 'assistant:update:name', "
        "which more than one object operation of the type 'assistant' carries"
    ]


def test_a_projection_naming_an_update_permission_that_one_object_operation_carries_is_accepted():
    registry = _registry(operations=(READ, RUN, OWN, OWN_ON_ASSISTANT, FIELD_UPDATE), projections=(NAME_PROJECTION,))

    assert registry.projections == (NAME_PROJECTION,)


RUN_OPERATION = OperationEntry("p.run", "p:run")
RUN_KEY = OperationKey("p.run", None)


def _system_authority_problems(*authorities, operations=(RUN_OPERATION,)) -> list[str]:
    with pytest.raises(ValueError) as error:
        Registry(
            revision=1,
            permissions=(PLATFORM,),
            operations=operations,
            resources=("p",),
            system_authorities=authorities,
        )
    return str(error.value).splitlines()[1:]


def test_a_system_authority_with_operations_and_modules_loads():
    authority = SystemAuthorityEntry("syncer", ("pkg/sync.py",), (RUN_KEY,))

    registry = Registry(
        revision=1,
        permissions=(PLATFORM,),
        operations=(RUN_OPERATION,),
        resources=("p",),
        system_authorities=(authority,),
    )

    assert registry.system_authorities == (authority,)


def test_a_repeated_system_authority_label_is_rejected():
    assert _system_authority_problems(
        SystemAuthorityEntry("syncer", ("pkg/a.py",)), SystemAuthorityEntry("syncer", ("pkg/b.py",))
    ) == ["- it holds the system authority label 'syncer' more than once"]


def test_a_system_authority_listing_an_operation_the_registry_lacks_is_rejected():
    assert _system_authority_problems(SystemAuthorityEntry("syncer", ("pkg/sync.py",), (RUN_KEY,)), operations=()) == [
        "- the system authority 'syncer' lists the operation 'p.run', which the registry does not hold"
    ]


def test_a_system_authority_with_no_module_is_rejected():
    assert _system_authority_problems(SystemAuthorityEntry("syncer", ())) == [
        "- the system authority 'syncer' names no module"
    ]


def test_a_projection_naming_an_update_operation_that_is_no_object_operation_of_its_type_is_rejected():
    problems = _problems(
        projections=(FieldProjection(ObjectType.ASSISTANT, "name", Verb.EDIT, update_operation="assistant.update"),)
    )

    assert problems == [
        "- the projection 'name' of the type 'assistant' names the update operation 'assistant.update', "
        "which is not an object operation of the type 'assistant'"
    ]
