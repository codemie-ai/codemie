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

from codemie_acs.service.registry import named_operation, operation_class
from codemie_acs.service.registry.entries import OperationEntry
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import ObjectType, OperationVerb, PermissionClass, Verb

A, DS, W, INTG, S, C, H = (
    ObjectType.ASSISTANT,
    ObjectType.DATA_SOURCE,
    ObjectType.WORKFLOW,
    ObjectType.INTEGRATION,
    ObjectType.SKILL,
    ObjectType.CONVERSATION,
    ObjectType.HOSTED_APPLICATION,
)
VIEW, USE, EDIT, MANAGE, ANY = (
    OperationVerb.VIEW,
    OperationVerb.USE,
    OperationVerb.EDIT,
    OperationVerb.MANAGE,
    OperationVerb.ANY,
)
OPERATIONS = SHIPPED_REGISTRY.operations
BY_KEY = {(entry.name, entry.type): entry for entry in OPERATIONS}
GOVERNED_TYPES = {
    A: "assistant",
    DS: "data-source",
    W: "workflow",
    INTG: "integration",
    S: "skill",
    C: "conversation",
    H: "hosted-application",
}

ONE_OPERATION_OF_EACH_SHAPE = (
    OperationEntry("assistant.list", "assistant:read", A, ANY),
    OperationEntry("workflow.read-history", "workflow:read", W, EDIT),
    OperationEntry("activity-event.read", "activity-event:read"),
    OperationEntry("mapping.manage", "mapping:manage", A, USE),
)
OWNER_CONTROLS = (
    OperationEntry("conversation.rename", "conversation:update", C, MANAGE),
    OperationEntry("conversation.pin", "conversation:update", C, MANAGE),
    OperationEntry("conversation.set-folder", "conversation:update", C, MANAGE),
    OperationEntry("conversation.set-tool-policy", "conversation:update", C, MANAGE),
    OperationEntry("conversation.decide-tool-call", "conversation:update", C, MANAGE),
    OperationEntry("conversation.set-model", "conversation:update", C, MANAGE),
    OperationEntry("conversation.finish", "conversation:update", C, MANAGE),
    OperationEntry("conversation.edit-history", "conversation:update", C, MANAGE),
    OperationEntry("conversation.upsert-history", "conversation:update", C, MANAGE),
    OperationEntry("conversation.final-feedback", "conversation:update", C, MANAGE),
    OperationEntry("conversation.feedback-mark", "conversation:update", C, MANAGE),
    OperationEntry("conversation.delete", "conversation:delete", C, MANAGE),
    OperationEntry("conversation.share", "conversation:share", C, MANAGE),
    OperationEntry("conversation.share-link", "conversation:share-link", C, MANAGE),
)
OTHER_CONVERSATION_OPERATIONS = (
    OperationEntry("conversation.use", "conversation:use", C, USE),
    OperationEntry("conversation.read", "conversation:read", C, VIEW),
    OperationEntry("conversation.read-by-link", "conversation:read", C),
)
ACS_PLATFORM_NAMES = (
    "role.read",
    "role.manage",
    "assignment.read",
    "override.read",
    "override.manage",
    "effective-permission.read-self",
    "effective-permission.read",
    "effective-permission.read-project",
    "access-history.read",
    "audit.read",
    "audit.export",
    "decision.read",
    "directory.search",
    "ownership.transfer",
    "acs-mode.read",
    "acs-mode.change",
    "acs-record.repair",
)
ROLE_ASSIGNMENTS = (
    "admin",
    "maintainer",
    "legacy-auditor",
    "access-auditor",
    "default-member",
    "custom",
    "project-admin",
)
RUN_RESOLVE_EXPORT_AND_GUARDRAIL_TARGET_OPERATIONS = (
    OperationEntry("workflow.manage-runs", "workflow:use", W, MANAGE),
    OperationEntry("assistant.manage-runs", "assistant:use", A, MANAGE),
    OperationEntry("data-source.manage-runs", "data-source:use", DS, MANAGE),
    OperationEntry("public.resolve-integration", "public:resolve-integration"),
    OperationEntry("project.update", "project:update"),
    OperationEntry("assistant.delete", "assistant:delete", A, MANAGE),
    OperationEntry("workflow.delete", "workflow:delete", W, MANAGE),
    OperationEntry("data-source.delete", "data-source:delete", DS, MANAGE),
)
FIELD_OPERATIONS = (
    OperationEntry("assistant.update.system-prompt", "assistant:update:system-prompt", A, EDIT),
    OperationEntry("assistant.update.model", "assistant:update:model", A, EDIT),
    OperationEntry("assistant.update.tools", "assistant:update:tools", A, EDIT),
    OperationEntry("assistant.update.skills", "assistant:update:skills", A, EDIT),
    OperationEntry("assistant.update.data-sources", "assistant:update:data-sources", A, EDIT),
    OperationEntry("assistant.update.guardrails", "assistant:update:guardrails", A, EDIT),
    OperationEntry("data-source.update.integration", "data-source:update:integration", DS, EDIT),
    OperationEntry("workflow.update.triggers", "workflow:update:triggers", W, EDIT),
    OperationEntry("integration.update.credentials", "integration:update:credentials", INTG, MANAGE),
    OperationEntry("project.update.allowed-models", "project:update:allowed-models"),
    OperationEntry("project.update.cli-analytics", "project:update:cli-analytics"),
    OperationEntry("budget-group.update.limits", "budget-group:update:limits"),
    OperationEntry("project.read.cli-analytics", "project:read:cli-analytics"),
)
NAMED_ACTIONS = frozenset(
    {
        "a2a-task.cancel",
        "a2a-task.read",
        "access-list.read",
        "access-list.write",
        "assistant.a2a-card",
        "assistant.a2a-send",
        "assistant.manage-runs",
        "conversation.decide-tool-call",
        "conversation.edit-history",
        "conversation.feedback-mark",
        "conversation.final-feedback",
        "conversation.finish",
        "conversation.pin",
        "conversation.read-by-link",
        "conversation.rename",
        "conversation.set-folder",
        "conversation.set-model",
        "conversation.set-tool-policy",
        "conversation.upsert-history",
        "data-source.manage-runs",
        "export.assistant",
        "export.category",
        "export.datasource",
        "export.integration",
        "export.personal-integration",
        "export.skill",
        "export.workflow",
        "tool.invoke-direct",
        "tool.invoke-file",
        "tool.invoke-integration",
        "workflow.manage-runs",
        "workflow.read-history",
        "workspace.script-tool",
    }
)


def _operation(entry: OperationEntry) -> OperationEntry | None:
    return BY_KEY.get((entry.name, entry.type))


@pytest.mark.parametrize("expected", ONE_OPERATION_OF_EACH_SHAPE, ids=lambda entry: entry.name)
def test_the_registry_holds_one_operation_of_each_shape(expected):
    assert _operation(expected) == expected


@pytest.mark.parametrize("expected", OWNER_CONTROLS + OTHER_CONVERSATION_OPERATIONS, ids=lambda entry: entry.name)
def test_the_conversation_operations_have_their_permission_and_verb(expected):
    assert _operation(expected) == expected


@pytest.mark.parametrize("target_type", [t for t in GOVERNED_TYPES if t is not H], ids=str)
def test_each_type_has_its_access_list_operations(target_type):
    resource = GOVERNED_TYPES[target_type]

    assert BY_KEY[("access-list.read", target_type)] == OperationEntry(
        "access-list.read", f"{resource}:read", target_type, VIEW
    )
    assert BY_KEY[("access-list.write", target_type)] == OperationEntry(
        "access-list.write", f"{resource}:share", target_type, MANAGE
    )


@pytest.mark.parametrize("target_type", [t for t in GOVERNED_TYPES if t not in (C, H)], ids=str)
def test_each_type_has_its_read_and_use_operations(target_type):
    resource = GOVERNED_TYPES[target_type]

    assert BY_KEY[(f"{resource}.read", target_type)] == OperationEntry(
        f"{resource}.read", f"{resource}:read", target_type, VIEW
    )
    assert BY_KEY[(f"{resource}.use", target_type)] == OperationEntry(
        f"{resource}.use", f"{resource}:use", target_type, USE
    )


@pytest.mark.parametrize("name", ACS_PLATFORM_NAMES)
def test_the_access_control_operations_have_no_type_and_no_verb(name):
    assert BY_KEY[(name, None)] == OperationEntry(name, name.replace(".", ":"))


@pytest.mark.parametrize("role", ROLE_ASSIGNMENTS)
def test_each_assign_permission_has_its_operation(role):
    any_permission_code = "project:manage-any" if role == "project-admin" else None
    assert BY_KEY[(f"role.assign-{role}", None)] == OperationEntry(
        f"role.assign-{role}", f"role:assign-{role}", any_permission_code=any_permission_code
    )


@pytest.mark.parametrize("expected", RUN_RESOLVE_EXPORT_AND_GUARDRAIL_TARGET_OPERATIONS, ids=lambda entry: entry.name)
def test_the_run_resolve_export_and_guardrail_target_operations_are_present(expected):
    assert _operation(expected) == expected


@pytest.mark.parametrize("expected", FIELD_OPERATIONS, ids=lambda entry: entry.name)
def test_each_field_level_permission_has_its_operation(expected):
    assert _operation(expected) == expected


@pytest.mark.parametrize("target_type", (A, W, S), ids=str)
def test_publish_is_one_operation_for_each_publishable_type(target_type):
    assert BY_KEY[("marketplace.publish", target_type)] == OperationEntry(
        "marketplace.publish", "marketplace:publish", target_type, MANAGE
    )


def test_the_hosted_application_operations_are_the_catalog_rows():
    assert {
        entry for entry in OPERATIONS if entry.type is H or entry.permission_code.startswith("hosted-application:")
    } == {
        OperationEntry("hosted-application.read", "hosted-application:read", H, VIEW),
        OperationEntry("hosted-application.list", "hosted-application:read", H, ANY),
        OperationEntry("hosted-application.use", "hosted-application:use", H, USE),
        OperationEntry("hosted-application.update", "hosted-application:update", H, EDIT),
        OperationEntry("hosted-application.delete", "hosted-application:delete", H, MANAGE),
        OperationEntry("hosted-application.share", "hosted-application:share", H, MANAGE),
        OperationEntry("marketplace.publish", "marketplace:publish", H, MANAGE),
        OperationEntry("hosted-application.create", "hosted-application:create"),
        OperationEntry("hosted-application.open-invite-link", "hosted-application:open-invite-link"),
        OperationEntry("hosted-application.read-capabilities", "hosted-application:read-capabilities"),
        OperationEntry("hosted-application.self-service", "hosted-application:self-service"),
        OperationEntry("hosted-application.suspend", "hosted-application:suspend"),
        OperationEntry("access-list.read", "hosted-application:read", H, VIEW),
        OperationEntry("access-list.write", "hosted-application:share", H, MANAGE),
    }


def _is_list_operation(entry: OperationEntry) -> bool:
    return entry.type is not None and entry.verb is ANY and entry.name == f"{entry.type.value}.list"


def test_operation_names_are_the_permission_code_with_dots_or_a_named_action():
    misnamed = [
        entry.name
        for entry in OPERATIONS
        if entry.name != entry.permission_code.replace(":", ".")
        and not _is_list_operation(entry)
        and entry.name not in NAMED_ACTIONS
    ]

    assert misnamed == []


def test_the_operation_verbs_but_any_are_the_grant_verbs():
    assert [verb.value for verb in OperationVerb if verb is not ANY] == [verb.value for verb in Verb]


def test_a_permission_code_gives_the_name_of_its_named_operation():
    assert named_operation("acs-mode:read") == "acs-mode.read"
    assert named_operation("category:read") == "category.read"
    assert named_operation("integration:manage-llm-key") == "integration.manage-llm-key"


def test_a_permission_with_no_named_operation_gives_none():
    assert named_operation("workflow:author-mcp") is None
    assert named_operation("assistant:read") is None
    assert named_operation("project:manage-any") is None
    assert named_operation("nope:nope") is None


def test_an_operation_gives_the_class_of_its_permission():
    assert operation_class("assistant.read", A) is PermissionClass.OBJECT
    assert operation_class("acs-mode.read", None) is PermissionClass.PLATFORM
    assert operation_class("project.delete", None) is PermissionClass.OWNED_RECORD
    assert operation_class("integration.manage-llm-key", None) is PermissionClass.ADMIN_SCOPE


def test_an_operation_that_the_registry_does_not_hold_gives_no_class():
    assert operation_class("nope.nope", None) is None
    assert operation_class("assistant.read", DS) is None
    assert operation_class("assistant.read", None) is None
