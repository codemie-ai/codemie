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

from dataclasses import dataclass, replace
from typing import Final

from codemie_acs.service.registry.checks import any_code
from codemie_acs.service.registry.entries import PermissionEntry, RolePermissionEntry
from codemie_acs.service.registry.roles import (
    ACCESS_AUDITOR,
    ADMIN_AND_MAINTAINER,
    BASELINE,
    DEFAULT_MEMBER,
    IDP_SYNC,
    LEGACY_AUDITOR,
    MAINTAINER,
    PROJECT_ADMIN,
    PROVISIONING_MANAGE_BUDGETS,
    PROVISIONING_MANAGE_PROJECTS,
    PROVISIONING_READ_PROJECTS,
)
from codemie_acs.vocabulary import ObjectType, PermissionClass, Verb

_FIELD_LEVEL_SEPARATORS: Final = 2
_BYPASSING_CLASSES: Final = frozenset({PermissionClass.ADMIN_SCOPE, PermissionClass.CONVERSATION_ADMIN})


@dataclass(frozen=True)
class _CatalogLine:
    permission: PermissionEntry
    holders: tuple[str, ...]


def _permission(
    code: str,
    permission_class: PermissionClass,
    holders: tuple[str, ...] = (),
    display_name: str | None = None,
    bypasses_sharing: bool = False,
) -> _CatalogLine:
    permission = PermissionEntry(
        code=code,
        permission_class=permission_class,
        display_name=display_name or code,
        parent_code=code.rsplit(":", 1)[0] if code.count(":") == _FIELD_LEVEL_SEPARATORS else None,
        bypasses_sharing=bypasses_sharing or permission_class in _BYPASSING_CLASSES,
    )
    return _CatalogLine(permission, holders)


def _any_permission(target_type: ObjectType, verb: Verb, holders: tuple[str, ...]) -> _CatalogLine:
    line = _permission(any_code(target_type, verb), PermissionClass.ADMIN_SCOPE, holders)
    return _CatalogLine(replace(line.permission, type=target_type, verb=verb), line.holders)


def _member_part_permission(code: str, permission_class: PermissionClass, holders: tuple[str, ...]) -> _CatalogLine:
    line = _permission(code, permission_class, holders)
    return _CatalogLine(replace(line.permission, member_part=True), line.holders)


_LINES: Final[tuple[_CatalogLine, ...]] = (
    _permission("assistant:create", PermissionClass.PROJECT, (DEFAULT_MEMBER,)),
    _permission("assistant:read", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("assistant:use", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("assistant:update", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("assistant:update:system-prompt", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("assistant:update:model", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("assistant:update:tools", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("assistant:update:skills", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("assistant:update:data-sources", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("assistant:update:guardrails", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("assistant:delete", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("assistant:share", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("assistant:author-mcp", PermissionClass.PROJECT),
    _any_permission(ObjectType.ASSISTANT, Verb.VIEW, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.ASSISTANT, Verb.USE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.ASSISTANT, Verb.EDIT, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.ASSISTANT, Verb.MANAGE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission("data-source:create", PermissionClass.PROJECT, (DEFAULT_MEMBER,)),
    _permission("data-source:read", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("data-source:use", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("data-source:update", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("data-source:update:integration", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("data-source:delete", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("data-source:share", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("data-source:read-app-settings", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER,)),
    _permission("data-source:import", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _any_permission(ObjectType.DATA_SOURCE, Verb.VIEW, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.DATA_SOURCE, Verb.USE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.DATA_SOURCE, Verb.EDIT, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.DATA_SOURCE, Verb.MANAGE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission("workflow:create", PermissionClass.PROJECT, (DEFAULT_MEMBER,)),
    _permission("workflow:read", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("workflow:use", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("workflow:update", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("workflow:update:triggers", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("workflow:delete", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("workflow:share", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("workflow:author-mcp", PermissionClass.PROJECT),
    _any_permission(ObjectType.WORKFLOW, Verb.VIEW, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.WORKFLOW, Verb.USE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.WORKFLOW, Verb.EDIT, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.WORKFLOW, Verb.MANAGE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission("workflow:resync-mcp-rows", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("integration:create", PermissionClass.PROJECT, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission("integration:read", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("integration:use", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("integration:update", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("integration:update:credentials", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("integration:delete", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("integration:share", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("integration:transfer", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("integration:manage-llm-key", PermissionClass.ADMIN_SCOPE, ADMIN_AND_MAINTAINER),
    _any_permission(ObjectType.INTEGRATION, Verb.VIEW, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.INTEGRATION, Verb.USE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.INTEGRATION, Verb.EDIT, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.INTEGRATION, Verb.MANAGE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission("personal-integration:create", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("personal-integration:create-llm-key", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("personal-integration:read", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER,)),
    _permission("personal-integration:use", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER,)),
    _permission("personal-integration:update", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER,)),
    _permission("personal-integration:delete", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER,)),
    _permission("personal-integration:delete-any", PermissionClass.ADMIN_SCOPE, ADMIN_AND_MAINTAINER),
    _permission("skill:create", PermissionClass.PROJECT, (DEFAULT_MEMBER,)),
    _permission("skill:read", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("skill:use", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("skill:update", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("skill:delete", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("skill:share", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("skill:author-mcp", PermissionClass.PROJECT),
    _any_permission(ObjectType.SKILL, Verb.VIEW, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.SKILL, Verb.USE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.SKILL, Verb.EDIT, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.SKILL, Verb.MANAGE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission("hosted-application:create", PermissionClass.PROJECT, (DEFAULT_MEMBER,)),
    _permission("hosted-application:read", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("hosted-application:use", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("hosted-application:update", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("hosted-application:delete", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("hosted-application:share", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("hosted-application:open-invite-link", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("hosted-application:read-capabilities", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("hosted-application:self-service", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER,)),
    _permission("hosted-application:suspend", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _any_permission(ObjectType.HOSTED_APPLICATION, Verb.VIEW, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.HOSTED_APPLICATION, Verb.USE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.HOSTED_APPLICATION, Verb.EDIT, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _any_permission(ObjectType.HOSTED_APPLICATION, Verb.MANAGE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission("conversation:create", PermissionClass.PLATFORM, (BASELINE,)),
    _permission("conversation:read", PermissionClass.OBJECT, (BASELINE,)),
    _permission("conversation:use", PermissionClass.OBJECT, (BASELINE,)),
    _permission("conversation:update", PermissionClass.OBJECT, (BASELINE,)),
    _permission("conversation:delete", PermissionClass.OBJECT, (BASELINE,)),
    _permission("conversation:share", PermissionClass.OBJECT, (BASELINE,)),
    _permission("conversation:share-link", PermissionClass.OBJECT, (BASELINE,)),
    _permission("conversation:admin-read", PermissionClass.CONVERSATION_ADMIN, ADMIN_AND_MAINTAINER),
    _permission("conversation:admin-feedback", PermissionClass.CONVERSATION_ADMIN, ADMIN_AND_MAINTAINER),
    _permission("conversation:admin-list", PermissionClass.CONVERSATION_ADMIN, ADMIN_AND_MAINTAINER),
    _permission("conversation:admin-finish", PermissionClass.CONVERSATION_ADMIN, ADMIN_AND_MAINTAINER),
    _permission("conversation:admin-analyze", PermissionClass.CONVERSATION_ADMIN, ADMIN_AND_MAINTAINER),
    _permission("conversation:admin-read-raw", PermissionClass.CONVERSATION_ADMIN, ADMIN_AND_MAINTAINER),
    _permission("conversation-analysis:read-status", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("conversation-folder:manage", PermissionClass.OWNED_RECORD, (BASELINE,)),
    _permission("conversation-folder:manage-any", PermissionClass.ADMIN_SCOPE, ADMIN_AND_MAINTAINER),
    _permission("user-preference:manage", PermissionClass.OWNED_RECORD, (BASELINE,)),
    _permission("user-preference:manage-any", PermissionClass.ADMIN_SCOPE, ADMIN_AND_MAINTAINER),
    _permission("account:manage", PermissionClass.OWNED_RECORD, (BASELINE,)),
    _permission("workspace:create", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("workspace:use", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER,)),
    _permission("workspace:execute-script", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER,)),
    _permission("mapping:manage", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER,)),
    _permission("guardrail:read", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER, *ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission(
        "guardrail:manage", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER, *ADMIN_AND_MAINTAINER, PROJECT_ADMIN)
    ),
    _permission("guardrail:manage-any", PermissionClass.ADMIN_SCOPE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission(
        "trigger-setting:create", PermissionClass.PROJECT, (DEFAULT_MEMBER, *ADMIN_AND_MAINTAINER, PROJECT_ADMIN)
    ),
    _permission(
        "trigger-setting:read", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER, *ADMIN_AND_MAINTAINER, PROJECT_ADMIN)
    ),
    _permission(
        "trigger-setting:update", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER, *ADMIN_AND_MAINTAINER, PROJECT_ADMIN)
    ),
    _permission(
        "trigger-setting:delete", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER, *ADMIN_AND_MAINTAINER, PROJECT_ADMIN)
    ),
    _permission("trigger-setting:manage-any", PermissionClass.ADMIN_SCOPE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission("file:read", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("file:write", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("background-task:read", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER,)),
    _permission("background-task:read-any", PermissionClass.ADMIN_SCOPE, ADMIN_AND_MAINTAINER),
    _permission("project:create", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("project:admin-create", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("project:exceed-limit", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("project:read", PermissionClass.PROJECT, (DEFAULT_MEMBER,)),
    _permission(
        "project:read-all",
        PermissionClass.PLATFORM,
        (*ADMIN_AND_MAINTAINER, LEGACY_AUDITOR),
        display_name="Read all projects (admin project list)",
    ),
    _permission(
        "project:read:cli-analytics", PermissionClass.PROJECT_NO_MEMBER_RULE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)
    ),
    _permission(
        "project:read-spending",
        PermissionClass.PROJECT_NO_MEMBER_RULE,
        (*ADMIN_AND_MAINTAINER, LEGACY_AUDITOR, PROJECT_ADMIN),
    ),
    _permission("project:update", PermissionClass.PROJECT, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission("project:manage-repositories", PermissionClass.PROJECT, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission("project:update:allowed-models", PermissionClass.PROJECT, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission("project:update:cli-analytics", PermissionClass.PROJECT, ADMIN_AND_MAINTAINER),
    _permission("project:delete", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER, *ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission(
        "project:transfer-ownership",
        PermissionClass.OWNED_RECORD,
        (DEFAULT_MEMBER, *ADMIN_AND_MAINTAINER, PROJECT_ADMIN),
    ),
    _permission(
        "project:manage-members", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER, *ADMIN_AND_MAINTAINER, PROJECT_ADMIN)
    ),
    _permission(
        "project:manage-model-overrides",
        PermissionClass.OWNED_RECORD,
        (DEFAULT_MEMBER, *ADMIN_AND_MAINTAINER, PROJECT_ADMIN),
    ),
    _permission("project:manage-any", PermissionClass.ADMIN_SCOPE, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _member_part_permission("project:access-any", PermissionClass.ADMIN_SCOPE, ADMIN_AND_MAINTAINER),
    _permission(
        "user:read", PermissionClass.PROJECT_NO_MEMBER_RULE, (*ADMIN_AND_MAINTAINER, LEGACY_AUDITOR, PROJECT_ADMIN)
    ),
    _permission("user:create", PermissionClass.PLATFORM, (MAINTAINER,)),
    _permission("user:update", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("user:deactivate", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("user:set-password", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("user:remap", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("user:sync-read", PermissionClass.PLATFORM, (IDP_SYNC,)),
    _permission("user:sync", PermissionClass.PLATFORM, (IDP_SYNC,)),
    _permission("budget:read", PermissionClass.PLATFORM, (*ADMIN_AND_MAINTAINER, LEGACY_AUDITOR)),
    _permission("budget:manage", PermissionClass.PLATFORM, (MAINTAINER,)),
    _permission(
        "project-budget:read",
        PermissionClass.PROJECT_NO_MEMBER_RULE,
        (*ADMIN_AND_MAINTAINER, LEGACY_AUDITOR, PROJECT_ADMIN),
    ),
    _permission("project-budget:manage", PermissionClass.PLATFORM, (MAINTAINER,)),
    _permission("project-budget:override-member", PermissionClass.PROJECT, (MAINTAINER, PROJECT_ADMIN)),
    _permission(
        "budget-group:read",
        PermissionClass.PROJECT_NO_MEMBER_RULE,
        (*ADMIN_AND_MAINTAINER, LEGACY_AUDITOR, PROJECT_ADMIN),
    ),
    _permission("budget-group:update", PermissionClass.PROJECT, (*ADMIN_AND_MAINTAINER, PROJECT_ADMIN)),
    _permission("budget-group:update:limits", PermissionClass.PROJECT, (MAINTAINER,)),
    _permission("budget-group:manage", PermissionClass.PLATFORM, (MAINTAINER,)),
    _permission("cost-center:manage", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("cost-center:read", PermissionClass.PLATFORM, (*ADMIN_AND_MAINTAINER, LEGACY_AUDITOR)),
    _permission("provisioning:read-projects", PermissionClass.PLATFORM, (PROVISIONING_READ_PROJECTS,)),
    _permission("provisioning:manage-projects", PermissionClass.PLATFORM, (PROVISIONING_MANAGE_PROJECTS,)),
    _permission("provisioning:manage-budgets", PermissionClass.PLATFORM, (PROVISIONING_MANAGE_BUDGETS,)),
    _permission("customer-config:update", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("dynamic-config:manage", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("activity-event:read", PermissionClass.PLATFORM, (MAINTAINER,)),
    _permission("activity-event:read-all-projects", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("activity-event:read-project", PermissionClass.PROJECT_NO_MEMBER_RULE, (PROJECT_ADMIN,)),
    _permission("log:read", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("llm-model:read", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("llm-model:manage", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("llm-proxy:invoke", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("speech:read-config", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("speech:recognize", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("platform:read-info", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("metric:write", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("marketplace:publish", PermissionClass.OBJECT, (DEFAULT_MEMBER,)),
    _permission("marketplace:reindex", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("marketplace:review", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER, bypasses_sharing=True),
    _permission("category:read", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("category:manage", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("template:read", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("generator:use", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("tool:read", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("tool:invoke", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("virtual-assistant:use", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("provider:read", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("provider:manage", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("vendor:read", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("vendor:import", PermissionClass.PROJECT, (DEFAULT_MEMBER,)),
    _permission("mcp-catalog:read", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("mcp-catalog:read-connection", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("mcp-catalog:manage", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("mcp-catalog:test", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("oauth-connection:manage", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("analytics:read", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("analytics:read-project", PermissionClass.PROJECT_NO_MEMBER_RULE, (PROJECT_ADMIN,)),
    _permission("analytics:read-all", PermissionClass.PLATFORM, (*ADMIN_AND_MAINTAINER, LEGACY_AUDITOR)),
    _permission("platform-tool:read-all", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("cli-analytics:ingest", PermissionClass.PROJECT, (DEFAULT_MEMBER,)),
    _permission("leaderboard:read", PermissionClass.PLATFORM, (*ADMIN_AND_MAINTAINER, LEGACY_AUDITOR)),
    _permission("leaderboard:compute", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("usage-attribution:read", PermissionClass.PLATFORM, (*ADMIN_AND_MAINTAINER, LEGACY_AUDITOR)),
    _permission("usage-attribution:refresh", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("usage-attribution:tune", PermissionClass.PLATFORM),
    _permission("skill-event:write", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("skill-event:read", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("skill-event:read-all", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("ai-kata:read", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("ai-kata:take", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("ai-kata:manage", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("feedback:write", PermissionClass.PLATFORM, (DEFAULT_MEMBER,)),
    _permission("feedback:read", PermissionClass.OWNED_RECORD, (DEFAULT_MEMBER,)),
    _permission("feedback:read-any", PermissionClass.ADMIN_SCOPE, ADMIN_AND_MAINTAINER),
    _permission("role:read", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("role:manage", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("role:assign-admin", PermissionClass.PLATFORM, (MAINTAINER,)),
    _permission("role:assign-maintainer", PermissionClass.PLATFORM, (MAINTAINER,)),
    _permission("role:assign-legacy-auditor", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission(
        "role:assign-project-admin",
        PermissionClass.OWNED_RECORD,
        (DEFAULT_MEMBER, *ADMIN_AND_MAINTAINER, PROJECT_ADMIN),
    ),
    _permission("role:assign-default-member", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("role:assign-access-auditor", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("role:assign-custom", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission(
        "assignment:read",
        PermissionClass.PROJECT_NO_MEMBER_RULE,
        (*ADMIN_AND_MAINTAINER, ACCESS_AUDITOR, PROJECT_ADMIN),
    ),
    _permission("override:read", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("override:manage", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("effective-permission:read-self", PermissionClass.OWNED_RECORD, (BASELINE,)),
    _permission("effective-permission:read", PermissionClass.PLATFORM, (*ADMIN_AND_MAINTAINER, ACCESS_AUDITOR)),
    _permission("effective-permission:read-project", PermissionClass.PROJECT_NO_MEMBER_RULE, (PROJECT_ADMIN,)),
    _permission("access-history:read", PermissionClass.PLATFORM, (*ADMIN_AND_MAINTAINER, ACCESS_AUDITOR)),
    _permission("audit:read", PermissionClass.PLATFORM, (*ADMIN_AND_MAINTAINER, ACCESS_AUDITOR)),
    _permission("audit:export", PermissionClass.PLATFORM, (*ADMIN_AND_MAINTAINER, ACCESS_AUDITOR)),
    _permission("decision:read", PermissionClass.PLATFORM, (*ADMIN_AND_MAINTAINER, ACCESS_AUDITOR)),
    _permission("directory:search", PermissionClass.PLATFORM, (BASELINE,)),
    _permission("ownership:transfer", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("acs-mode:read", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("acs-mode:change", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("acs-record:repair", PermissionClass.PLATFORM, ADMIN_AND_MAINTAINER),
    _permission("a2a:discover", PermissionClass.ANONYMOUS),
    _permission("public:read", PermissionClass.ANONYMOUS),
    _permission("public:sign-in", PermissionClass.ANONYMOUS),
    _permission("public:invoke-webhook", PermissionClass.ANONYMOUS),
    _permission("public:index-callback", PermissionClass.ANONYMOUS),
    _permission("public:resolve-integration", PermissionClass.ANONYMOUS),
)

PERMISSIONS: Final[tuple[PermissionEntry, ...]] = tuple(line.permission for line in _LINES)

ROLE_PERMISSIONS: Final[tuple[RolePermissionEntry, ...]] = tuple(
    RolePermissionEntry(role_code, line.permission.code) for line in _LINES for role_code in line.holders
)
