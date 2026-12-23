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


from codemie_acs.service.registry import named_operation, operation_class
from codemie_acs.service.registry.entries import OperationEntry
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import ObjectType, OperationVerb, PermissionClass, Verb

OPERATIONS = SHIPPED_REGISTRY.operations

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


def _is_list_operation(entry: OperationEntry) -> bool:
    return entry.type is not None and entry.verb is OperationVerb.ANY and entry.name == f"{entry.type.value}.list"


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
    assert [verb.value for verb in OperationVerb if verb is not OperationVerb.ANY] == [verb.value for verb in Verb]


def test_a_permission_code_gives_the_name_of_its_named_operation():
    assert named_operation("acs-mode:read") == "acs-mode.read"
    assert named_operation("category:read") == "category.read"
    assert named_operation("integration:manage-llm-key") == "integration.manage-llm-key"
    assert named_operation("workflow:author-mcp") == "workflow.author-mcp"
    assert named_operation("skill:author-mcp") == "skill.author-mcp"


def test_a_permission_with_no_named_operation_gives_none():
    assert named_operation("mapping:manage") is None
    assert named_operation("assistant:read") is None
    assert named_operation("project:manage-any") is None
    assert named_operation("nope:nope") is None


def test_an_operation_gives_the_class_of_its_permission():
    assert operation_class("assistant.read", ObjectType.ASSISTANT) is PermissionClass.OBJECT
    assert operation_class("acs-mode.read", None) is PermissionClass.PLATFORM
    assert operation_class("project.delete", None) is PermissionClass.OWNED_RECORD
    assert operation_class("integration.manage-llm-key", None) is PermissionClass.ADMIN_SCOPE


def test_an_operation_that_the_registry_does_not_hold_gives_no_class():
    assert operation_class("nope.nope", None) is None
    assert operation_class("assistant.read", ObjectType.DATA_SOURCE) is None
    assert operation_class("assistant.read", None) is None
