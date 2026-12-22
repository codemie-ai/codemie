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

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from codemie_acs.service.errors import RegistryInvalidError
from codemie_acs.service.registry.acs_operations import ACS_OPERATIONS
from codemie_acs.service.registry.catalog import PERMISSIONS
from codemie_acs.service.registry.entries import OperationEntry, OperationKey, PermissionEntry
from codemie_acs.vocabulary import ObjectType, OperationVerb, PermissionClass

_ASSISTANT_READ: Final = "assistant:read"
_ASSISTANT_USE: Final = "assistant:use"
_DATA_SOURCE_READ: Final = "data-source:read"
_WORKFLOW_READ: Final = "workflow:read"
_INTEGRATION_READ: Final = "integration:read"
_SKILL_READ: Final = "skill:read"
_CONVERSATION_READ: Final = "conversation:read"
_CONVERSATION_UPDATE: Final = "conversation:update"
_TOOL_INVOKE: Final = "tool:invoke"
_PROJECT_MANAGE_ANY: Final = "project:manage-any"

_OBJECT_OPERATIONS: Final[tuple[OperationEntry, ...]] = (
    OperationEntry("assistant.read", _ASSISTANT_READ, ObjectType.ASSISTANT, OperationVerb.VIEW),
    OperationEntry("assistant.list", _ASSISTANT_READ, ObjectType.ASSISTANT, OperationVerb.ANY),
    OperationEntry("assistant.use", _ASSISTANT_USE, ObjectType.ASSISTANT, OperationVerb.USE),
    OperationEntry("assistant.manage-runs", _ASSISTANT_USE, ObjectType.ASSISTANT, OperationVerb.MANAGE),
    OperationEntry("assistant.update", "assistant:update", ObjectType.ASSISTANT, OperationVerb.EDIT),
    OperationEntry(
        "assistant.update.system-prompt", "assistant:update:system-prompt", ObjectType.ASSISTANT, OperationVerb.EDIT
    ),
    OperationEntry("assistant.update.model", "assistant:update:model", ObjectType.ASSISTANT, OperationVerb.EDIT),
    OperationEntry("assistant.update.tools", "assistant:update:tools", ObjectType.ASSISTANT, OperationVerb.EDIT),
    OperationEntry("assistant.update.skills", "assistant:update:skills", ObjectType.ASSISTANT, OperationVerb.EDIT),
    OperationEntry(
        "assistant.update.data-sources", "assistant:update:data-sources", ObjectType.ASSISTANT, OperationVerb.EDIT
    ),
    OperationEntry(
        "assistant.update.guardrails", "assistant:update:guardrails", ObjectType.ASSISTANT, OperationVerb.EDIT
    ),
    OperationEntry("assistant.delete", "assistant:delete", ObjectType.ASSISTANT, OperationVerb.MANAGE),
    OperationEntry("assistant.share", "assistant:share", ObjectType.ASSISTANT, OperationVerb.MANAGE),
    OperationEntry("assistant.a2a-send", _ASSISTANT_USE, ObjectType.ASSISTANT, OperationVerb.USE),
    OperationEntry("assistant.a2a-card", _ASSISTANT_USE, ObjectType.ASSISTANT, OperationVerb.USE),
    OperationEntry("a2a-task.read", _ASSISTANT_USE, ObjectType.ASSISTANT, OperationVerb.USE),
    OperationEntry("a2a-task.cancel", _ASSISTANT_USE, ObjectType.ASSISTANT, OperationVerb.USE),
    OperationEntry("export.assistant", _ASSISTANT_READ, ObjectType.ASSISTANT, OperationVerb.EDIT),
    OperationEntry("mapping.manage", "mapping:manage", ObjectType.ASSISTANT, OperationVerb.USE),
    OperationEntry("data-source.read", _DATA_SOURCE_READ, ObjectType.DATA_SOURCE, OperationVerb.VIEW),
    OperationEntry("data-source.list", _DATA_SOURCE_READ, ObjectType.DATA_SOURCE, OperationVerb.ANY),
    OperationEntry("data-source.use", "data-source:use", ObjectType.DATA_SOURCE, OperationVerb.USE),
    OperationEntry("data-source.manage-runs", "data-source:use", ObjectType.DATA_SOURCE, OperationVerb.MANAGE),
    OperationEntry("data-source.update", "data-source:update", ObjectType.DATA_SOURCE, OperationVerb.EDIT),
    OperationEntry(
        "data-source.update.integration", "data-source:update:integration", ObjectType.DATA_SOURCE, OperationVerb.EDIT
    ),
    OperationEntry("data-source.delete", "data-source:delete", ObjectType.DATA_SOURCE, OperationVerb.MANAGE),
    OperationEntry("data-source.share", "data-source:share", ObjectType.DATA_SOURCE, OperationVerb.MANAGE),
    OperationEntry("export.datasource", _DATA_SOURCE_READ, ObjectType.DATA_SOURCE, OperationVerb.VIEW),
    OperationEntry("workflow.read", _WORKFLOW_READ, ObjectType.WORKFLOW, OperationVerb.VIEW),
    OperationEntry("workflow.list", _WORKFLOW_READ, ObjectType.WORKFLOW, OperationVerb.ANY),
    OperationEntry("workflow.read-history", _WORKFLOW_READ, ObjectType.WORKFLOW, OperationVerb.EDIT),
    OperationEntry("workflow.use", "workflow:use", ObjectType.WORKFLOW, OperationVerb.USE),
    OperationEntry("workflow.manage-runs", "workflow:use", ObjectType.WORKFLOW, OperationVerb.MANAGE),
    OperationEntry("workflow.update", "workflow:update", ObjectType.WORKFLOW, OperationVerb.EDIT),
    OperationEntry("workflow.update.triggers", "workflow:update:triggers", ObjectType.WORKFLOW, OperationVerb.EDIT),
    OperationEntry("workflow.delete", "workflow:delete", ObjectType.WORKFLOW, OperationVerb.MANAGE),
    OperationEntry("workflow.share", "workflow:share", ObjectType.WORKFLOW, OperationVerb.MANAGE),
    OperationEntry("export.workflow", _WORKFLOW_READ, ObjectType.WORKFLOW, OperationVerb.EDIT),
    OperationEntry("integration.read", _INTEGRATION_READ, ObjectType.INTEGRATION, OperationVerb.VIEW),
    OperationEntry("integration.list", _INTEGRATION_READ, ObjectType.INTEGRATION, OperationVerb.ANY),
    OperationEntry("integration.use", "integration:use", ObjectType.INTEGRATION, OperationVerb.USE),
    OperationEntry("integration.update", "integration:update", ObjectType.INTEGRATION, OperationVerb.EDIT),
    OperationEntry(
        "integration.update.credentials", "integration:update:credentials", ObjectType.INTEGRATION, OperationVerb.MANAGE
    ),
    OperationEntry("integration.delete", "integration:delete", ObjectType.INTEGRATION, OperationVerb.MANAGE),
    OperationEntry("export.integration", _INTEGRATION_READ, ObjectType.INTEGRATION, OperationVerb.MANAGE),
    OperationEntry("skill.read", _SKILL_READ, ObjectType.SKILL, OperationVerb.VIEW),
    OperationEntry("skill.list", _SKILL_READ, ObjectType.SKILL, OperationVerb.ANY),
    OperationEntry("skill.use", "skill:use", ObjectType.SKILL, OperationVerb.USE),
    OperationEntry("skill.update", "skill:update", ObjectType.SKILL, OperationVerb.EDIT),
    OperationEntry("skill.delete", "skill:delete", ObjectType.SKILL, OperationVerb.MANAGE),
    OperationEntry("skill.share", "skill:share", ObjectType.SKILL, OperationVerb.MANAGE),
    OperationEntry("export.skill", _SKILL_READ, ObjectType.SKILL, OperationVerb.VIEW),
    OperationEntry(
        "hosted-application.read", "hosted-application:read", ObjectType.HOSTED_APPLICATION, OperationVerb.VIEW
    ),
    OperationEntry(
        "hosted-application.list", "hosted-application:read", ObjectType.HOSTED_APPLICATION, OperationVerb.ANY
    ),
    OperationEntry(
        "hosted-application.use", "hosted-application:use", ObjectType.HOSTED_APPLICATION, OperationVerb.USE
    ),
    OperationEntry(
        "hosted-application.update", "hosted-application:update", ObjectType.HOSTED_APPLICATION, OperationVerb.EDIT
    ),
    OperationEntry(
        "hosted-application.delete", "hosted-application:delete", ObjectType.HOSTED_APPLICATION, OperationVerb.MANAGE
    ),
    OperationEntry(
        "hosted-application.share", "hosted-application:share", ObjectType.HOSTED_APPLICATION, OperationVerb.MANAGE
    ),
    OperationEntry("conversation.read", _CONVERSATION_READ, ObjectType.CONVERSATION, OperationVerb.VIEW),
    OperationEntry("conversation.list", _CONVERSATION_READ, ObjectType.CONVERSATION, OperationVerb.ANY),
    OperationEntry("conversation.read-by-link", _CONVERSATION_READ, ObjectType.CONVERSATION),
    OperationEntry("conversation.use", "conversation:use", ObjectType.CONVERSATION, OperationVerb.USE),
    OperationEntry("conversation.rename", _CONVERSATION_UPDATE, ObjectType.CONVERSATION, OperationVerb.MANAGE),
    OperationEntry("conversation.pin", _CONVERSATION_UPDATE, ObjectType.CONVERSATION, OperationVerb.MANAGE),
    OperationEntry("conversation.set-folder", _CONVERSATION_UPDATE, ObjectType.CONVERSATION, OperationVerb.MANAGE),
    OperationEntry("conversation.set-tool-policy", _CONVERSATION_UPDATE, ObjectType.CONVERSATION, OperationVerb.MANAGE),
    OperationEntry(
        "conversation.decide-tool-call", _CONVERSATION_UPDATE, ObjectType.CONVERSATION, OperationVerb.MANAGE
    ),
    OperationEntry("conversation.set-model", _CONVERSATION_UPDATE, ObjectType.CONVERSATION, OperationVerb.MANAGE),
    OperationEntry("conversation.finish", _CONVERSATION_UPDATE, ObjectType.CONVERSATION, OperationVerb.MANAGE),
    OperationEntry("conversation.edit-history", _CONVERSATION_UPDATE, ObjectType.CONVERSATION, OperationVerb.MANAGE),
    OperationEntry("conversation.upsert-history", _CONVERSATION_UPDATE, ObjectType.CONVERSATION, OperationVerb.MANAGE),
    OperationEntry("conversation.final-feedback", _CONVERSATION_UPDATE, ObjectType.CONVERSATION, OperationVerb.MANAGE),
    OperationEntry("conversation.feedback-mark", _CONVERSATION_UPDATE, ObjectType.CONVERSATION, OperationVerb.MANAGE),
    OperationEntry("conversation.delete", "conversation:delete", ObjectType.CONVERSATION, OperationVerb.MANAGE),
    OperationEntry("conversation.share", "conversation:share", ObjectType.CONVERSATION, OperationVerb.MANAGE),
    OperationEntry("conversation.share-link", "conversation:share-link", ObjectType.CONVERSATION, OperationVerb.MANAGE),
    *(
        OperationEntry("marketplace.publish", "marketplace:publish", object_type, OperationVerb.MANAGE)
        for object_type in (ObjectType.ASSISTANT, ObjectType.WORKFLOW, ObjectType.SKILL, ObjectType.HOSTED_APPLICATION)
    ),
)

_NAMED_OPERATIONS: Final[tuple[OperationEntry, ...]] = (
    OperationEntry("tool.invoke-file", _TOOL_INVOKE),
    OperationEntry("tool.invoke-direct", _TOOL_INVOKE),
    OperationEntry("tool.invoke-integration", _TOOL_INVOKE),
    OperationEntry("workspace.script-tool", "workspace:execute-script"),
    OperationEntry("export.category", "category:read"),
    OperationEntry("export.personal-integration", "personal-integration:read"),
)

_NAMED_CLASSES: Final = frozenset(PermissionClass) - {PermissionClass.OBJECT, PermissionClass.ADMIN_SCOPE}
_NO_NAMED_OPERATION: Final = frozenset({"workflow:author-mcp", "skill:author-mcp", "mapping:manage"})
_NAMED_ADMIN_SCOPE: Final = frozenset({"integration:manage-llm-key"})


def _has_named_operation(entry: PermissionEntry) -> bool:
    if entry.code in _NO_NAMED_OPERATION:
        return False
    return entry.permission_class in _NAMED_CLASSES or entry.code in _NAMED_ADMIN_SCOPE


_ANY_PERMISSIONS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "background-task.read": "background-task:read-any",
        "conversation-folder.manage": "conversation-folder:manage-any",
        "feedback.read": "feedback:read-any",
        "guardrail.read": "guardrail:manage-any",
        "guardrail.manage": "guardrail:manage-any",
        "personal-integration.delete": "personal-integration:delete-any",
        "project.delete": _PROJECT_MANAGE_ANY,
        "project.transfer-ownership": _PROJECT_MANAGE_ANY,
        "project.manage-members": _PROJECT_MANAGE_ANY,
        "project.manage-model-overrides": _PROJECT_MANAGE_ANY,
        "role.assign-project-admin": _PROJECT_MANAGE_ANY,
        "trigger-setting.delete": "trigger-setting:manage-any",
        "user-preference.manage": "user-preference:manage-any",
    }
)

_PERMISSION_OPERATIONS: Final[tuple[OperationEntry, ...]] = tuple(
    OperationEntry(
        entry.code.replace(":", "."),
        entry.code,
        any_permission_code=_ANY_PERMISSIONS.get(entry.code.replace(":", ".")),
    )
    for entry in PERMISSIONS
    if _has_named_operation(entry)
)

NAMED_OPERATIONS: Final[Mapping[str, str]] = MappingProxyType(
    {entry.permission_code: entry.name for entry in _PERMISSION_OPERATIONS}
)

_ADMIN_LIST_PERMISSIONS: Final = ("conversation:admin-list",)

ADMIN_LIST_TYPES: Final[Mapping[str, ObjectType]] = MappingProxyType(
    {code.replace(":", "."): ObjectType(code.split(":")[0]) for code in _ADMIN_LIST_PERMISSIONS}
)

OPERATIONS: Final[tuple[OperationEntry, ...]] = (
    *_OBJECT_OPERATIONS,
    *_NAMED_OPERATIONS,
    *_PERMISSION_OPERATIONS,
    *ACS_OPERATIONS,
)


def _types_by_name() -> Mapping[str, frozenset[ObjectType | None]]:
    types: dict[str, set[ObjectType | None]] = {}
    for entry in OPERATIONS:
        types.setdefault(entry.name, set()).add(entry.type)
    return MappingProxyType({name: frozenset(found) for name, found in types.items()})


_TYPES_BY_NAME: Final = _types_by_name()


def operation_key(name: str) -> OperationKey:
    types = _TYPES_BY_NAME.get(name, frozenset())
    if len(types) > 1:
        choices = ", ".join(sorted(repr(type_.value) if type_ else "no type" for type_ in types))
        raise RegistryInvalidError(
            [f"the operation {name!r} is of several types, so name one of them with it: {choices}"]
        )
    return OperationKey(name, next(iter(types)) if types else None)
