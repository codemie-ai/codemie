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

from collections import Counter

from codemie_acs.service.registry import is_anonymous_permission, system_authority
from codemie_acs.service.registry.entries import SystemAuthorityEntry
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import ObjectType, PermissionClass, TargetKind, Verb

PERMISSIONS = SHIPPED_REGISTRY.permissions
CODES = [entry.code for entry in PERMISSIONS]


def test_permissions_have_the_launch_class_counts_and_unique_codes():
    assert Counter(entry.permission_class for entry in PERMISSIONS) == {
        PermissionClass.PLATFORM: 97,
        PermissionClass.OBJECT: 46,
        PermissionClass.ADMIN_SCOPE: 34,
        PermissionClass.OWNED_RECORD: 25,
        PermissionClass.PROJECT: 20,
        PermissionClass.PROJECT_NO_MEMBER_RULE: 9,
        PermissionClass.CONVERSATION_ADMIN: 6,
        PermissionClass.ANONYMOUS: 6,
    }
    assert len(set(CODES)) == len(CODES) == 243


def test_only_field_level_codes_have_a_parent_and_the_parent_is_present():
    field_level = [entry for entry in PERMISSIONS if entry.code.count(":") == 2]

    assert len(field_level) == 13
    for entry in field_level:
        assert entry.parent_code == entry.code.rsplit(":", 1)[0]
        assert entry.parent_code in CODES
    assert all(entry.parent_code is None for entry in PERMISSIONS if entry.code.count(":") == 1)


def test_resources_are_the_distinct_resources_of_the_permissions():
    resources = SHIPPED_REGISTRY.resources

    assert len(resources) == len(set(resources)) == 65
    assert "hosted-application" in resources
    assert "servicenow" not in resources
    assert {code.split(":", 1)[0] for code in CODES} == set(resources)


def test_display_name_is_the_code_except_the_admin_project_list():
    names = {entry.code: entry.display_name for entry in PERMISSIONS}

    assert names.pop("project:read-all") == "Read all projects (admin project list)"
    assert all(name == code for code, name in names.items())


def test_admin_scope_conversation_admin_and_marketplace_review_bypass_sharing():
    bypassing = {entry.code for entry in PERMISSIONS if entry.bypasses_sharing}
    expected = {
        entry.code
        for entry in PERMISSIONS
        if entry.permission_class in (PermissionClass.ADMIN_SCOPE, PermissionClass.CONVERSATION_ADMIN)
    }

    assert bypassing == expected | {"marketplace:review"}
    assert len(bypassing) == 41


ROLES = SHIPPED_REGISTRY.roles
CONFINED_ROLES = {
    "provisioning-read-projects",
    "provisioning-manage-projects",
    "provisioning-manage-budgets",
    "idp-sync",
}


def _holders(permission_code: str) -> set[str]:
    return {entry.role_code for entry in SHIPPED_REGISTRY.role_permissions if entry.permission_code == permission_code}


def test_system_roles_have_the_catalog_codes_and_display_names():
    assert [(entry.code, entry.display_name) for entry in ROLES] == [
        ("baseline", "Baseline"),
        ("default-member", "Default member"),
        ("admin", "Admin"),
        ("maintainer", "Maintainer"),
        ("project-admin", "Project Admin"),
        ("legacy-auditor", "Legacy Auditor"),
        ("access-auditor", "Access Auditor"),
        ("provisioning-read-projects", "Provisioning: read projects"),
        ("provisioning-manage-projects", "Provisioning: manage projects"),
        ("provisioning-manage-budgets", "Provisioning: manage budgets"),
        ("idp-sync", "IdP sync"),
    ]


def test_assign_permission_is_the_role_assign_code_except_for_baseline_and_confined_roles():
    for entry in ROLES:
        if entry.code == "baseline" or entry.code in CONFINED_ROLES:
            assert entry.assign_permission_code is None
        else:
            assert entry.assign_permission_code == f"role:assign-{entry.code}"


def test_confined_roles_hold_only_their_provisioning_and_sync_permissions():
    held = {
        entry.code: {
            grant.permission_code for grant in SHIPPED_REGISTRY.role_permissions if grant.role_code == entry.code
        }
        for entry in ROLES
        if entry.confined
    }

    assert held == {
        "provisioning-read-projects": {"provisioning:read-projects"},
        "provisioning-manage-projects": {"provisioning:manage-projects"},
        "provisioning-manage-budgets": {"provisioning:manage-budgets"},
        "idp-sync": {"user:sync-read", "user:sync"},
    }


def test_only_anonymous_and_translated_permissions_have_no_system_role():
    held = {entry.permission_code for entry in SHIPPED_REGISTRY.role_permissions}

    assert set(CODES) - held == {
        "a2a:discover",
        "public:read",
        "public:sign-in",
        "public:invoke-webhook",
        "public:index-callback",
        "public:resolve-integration",
        "assistant:author-mcp",
        "workflow:author-mcp",
        "skill:author-mcp",
        "usage-attribution:tune",
    }


OBJECT_RESOURCES = {
    "assistant",
    "data-source",
    "workflow",
    "integration",
    "skill",
    "conversation",
    "hosted-application",
}
OBJECT_ACTIONS = {"read", "use", "update", "delete", "share", "share-link"}
AUDITOR_ACTIONS = ("read", "export", "search")


def _held(role_code: str) -> set[str]:
    return {entry.permission_code for entry in SHIPPED_REGISTRY.role_permissions if entry.role_code == role_code}


def _codes_of_class(*permission_classes: PermissionClass) -> set[str]:
    return {entry.code for entry in PERMISSIONS if entry.permission_class in permission_classes}


def test_baseline_holds_exactly_its_catalog_permissions():
    assert _held("baseline") == {
        "conversation:create",
        "conversation:read",
        "conversation:use",
        "conversation:update",
        "conversation:delete",
        "conversation:share",
        "conversation:share-link",
        "conversation-folder:manage",
        "user-preference:manage",
        "account:manage",
        "effective-permission:read-self",
        "directory:search",
    }


def test_auditors_hold_exactly_their_catalog_read_permissions():
    assert _held("legacy-auditor") == {
        "project:read-all",
        "project:read-spending",
        "user:read",
        "budget:read",
        "project-budget:read",
        "budget-group:read",
        "cost-center:read",
        "analytics:read-all",
        "leaderboard:read",
        "usage-attribution:read",
    }
    assert _held("access-auditor") == {
        "assignment:read",
        "effective-permission:read",
        "access-history:read",
        "audit:read",
        "audit:export",
        "decision:read",
    }
    for role in ("legacy-auditor", "access-auditor"):
        assert all(code.split(":", 1)[1].startswith(AUDITOR_ACTIONS) for code in _held(role))


def test_maintainer_holds_every_admin_permission_and_only_its_catalog_extras():
    assert _held("admin") <= _held("maintainer")
    assert _held("maintainer") - _held("admin") == {
        "user:create",
        "budget:manage",
        "project-budget:manage",
        "project-budget:override-member",
        "budget-group:update:limits",
        "budget-group:manage",
        "activity-event:read",
        "role:assign-admin",
        "role:assign-maintainer",
    }


def test_sharing_bypass_permissions_are_held_only_by_admin_roles():
    admin_scope = _codes_of_class(PermissionClass.ADMIN_SCOPE)
    conversation_admin = _codes_of_class(PermissionClass.CONVERSATION_ADMIN)

    for code in admin_scope:
        assert _holders(code) <= {"admin", "maintainer", "project-admin"}, code
    for code in conversation_admin | {"marketplace:review"}:
        assert _holders(code) == {"admin", "maintainer"}, code
    for role in ("baseline", "default-member", "legacy-auditor", "access-auditor"):
        assert _held(role).isdisjoint(admin_scope | conversation_admin | {"marketplace:review"}), role


DEFAULT_MEMBER_PERMISSIONS = frozenset(
    {
        "assistant:create",
        "assistant:read",
        "assistant:use",
        "assistant:update",
        "assistant:update:system-prompt",
        "assistant:update:model",
        "assistant:update:tools",
        "assistant:update:skills",
        "assistant:update:data-sources",
        "assistant:update:guardrails",
        "assistant:delete",
        "assistant:share",
        "data-source:create",
        "data-source:read",
        "data-source:use",
        "data-source:update",
        "data-source:update:integration",
        "data-source:delete",
        "data-source:share",
        "data-source:read-app-settings",
        "workflow:create",
        "workflow:read",
        "workflow:use",
        "workflow:update",
        "workflow:update:triggers",
        "workflow:delete",
        "workflow:share",
        "integration:read",
        "integration:use",
        "integration:update",
        "integration:update:credentials",
        "integration:delete",
        "integration:share",
        "personal-integration:create",
        "personal-integration:read",
        "personal-integration:use",
        "personal-integration:update",
        "personal-integration:delete",
        "skill:create",
        "skill:read",
        "skill:use",
        "skill:update",
        "skill:delete",
        "skill:share",
        "hosted-application:create",
        "hosted-application:read",
        "hosted-application:use",
        "hosted-application:update",
        "hosted-application:delete",
        "hosted-application:share",
        "hosted-application:open-invite-link",
        "hosted-application:read-capabilities",
        "hosted-application:self-service",
        "conversation-analysis:read-status",
        "workspace:create",
        "workspace:use",
        "workspace:execute-script",
        "mapping:manage",
        "guardrail:read",
        "guardrail:manage",
        "trigger-setting:create",
        "trigger-setting:read",
        "trigger-setting:update",
        "trigger-setting:delete",
        "file:read",
        "file:write",
        "background-task:read",
        "project:create",
        "project:read",
        "project:delete",
        "project:transfer-ownership",
        "project:manage-members",
        "project:manage-model-overrides",
        "llm-model:read",
        "llm-proxy:invoke",
        "speech:recognize",
        "platform:read-info",
        "metric:write",
        "marketplace:publish",
        "category:read",
        "template:read",
        "generator:use",
        "tool:read",
        "tool:invoke",
        "virtual-assistant:use",
        "provider:read",
        "vendor:read",
        "vendor:import",
        "mcp-catalog:read",
        "mcp-catalog:read-connection",
        "oauth-connection:manage",
        "analytics:read",
        "cli-analytics:ingest",
        "skill-event:write",
        "skill-event:read",
        "ai-kata:read",
        "ai-kata:take",
        "feedback:write",
        "feedback:read",
        "role:assign-project-admin",
    }
)

ADMIN_PERMISSIONS = frozenset(
    {
        "assistant:view-any",
        "assistant:use-any",
        "assistant:edit-any",
        "assistant:manage-any",
        "data-source:import",
        "data-source:view-any",
        "data-source:use-any",
        "data-source:edit-any",
        "data-source:manage-any",
        "workflow:view-any",
        "workflow:use-any",
        "workflow:edit-any",
        "workflow:manage-any",
        "workflow:resync-mcp-rows",
        "integration:create",
        "integration:transfer",
        "integration:manage-llm-key",
        "integration:view-any",
        "integration:use-any",
        "integration:edit-any",
        "integration:manage-any",
        "personal-integration:create-llm-key",
        "personal-integration:delete-any",
        "skill:view-any",
        "skill:use-any",
        "skill:edit-any",
        "skill:manage-any",
        "hosted-application:suspend",
        "hosted-application:view-any",
        "hosted-application:use-any",
        "hosted-application:edit-any",
        "hosted-application:manage-any",
        "conversation:admin-read",
        "conversation:admin-feedback",
        "conversation:admin-list",
        "conversation:admin-finish",
        "conversation:admin-analyze",
        "conversation:admin-read-raw",
        "conversation-folder:manage-any",
        "user-preference:manage-any",
        "guardrail:read",
        "guardrail:manage",
        "guardrail:manage-any",
        "trigger-setting:create",
        "trigger-setting:read",
        "trigger-setting:update",
        "trigger-setting:delete",
        "trigger-setting:manage-any",
        "background-task:read-any",
        "project:admin-create",
        "project:exceed-limit",
        "project:read-all",
        "project:read:cli-analytics",
        "project:read-spending",
        "project:update",
        "project:manage-repositories",
        "project:update:allowed-models",
        "project:update:cli-analytics",
        "project:delete",
        "project:transfer-ownership",
        "project:manage-members",
        "project:manage-model-overrides",
        "project:manage-any",
        "project:access-any",
        "user:read",
        "user:update",
        "user:deactivate",
        "user:set-password",
        "user:remap",
        "budget:read",
        "project-budget:read",
        "budget-group:read",
        "budget-group:update",
        "cost-center:manage",
        "cost-center:read",
        "customer-config:update",
        "dynamic-config:manage",
        "activity-event:read-all-projects",
        "log:read",
        "llm-model:manage",
        "speech:read-config",
        "marketplace:reindex",
        "marketplace:review",
        "category:manage",
        "provider:manage",
        "mcp-catalog:manage",
        "mcp-catalog:test",
        "analytics:read-all",
        "platform-tool:read-all",
        "leaderboard:read",
        "leaderboard:compute",
        "usage-attribution:read",
        "usage-attribution:refresh",
        "skill-event:read-all",
        "ai-kata:manage",
        "feedback:read-any",
        "role:read",
        "role:manage",
        "role:assign-legacy-auditor",
        "role:assign-project-admin",
        "role:assign-default-member",
        "role:assign-access-auditor",
        "role:assign-custom",
        "assignment:read",
        "override:read",
        "override:manage",
        "effective-permission:read",
        "access-history:read",
        "audit:read",
        "audit:export",
        "decision:read",
        "ownership:transfer",
        "acs-mode:read",
        "acs-mode:change",
        "acs-record:repair",
    }
)

PROJECT_ADMIN_PERMISSIONS = frozenset(
    {
        "assistant:view-any",
        "assistant:use-any",
        "assistant:edit-any",
        "assistant:manage-any",
        "data-source:view-any",
        "data-source:use-any",
        "data-source:edit-any",
        "data-source:manage-any",
        "workflow:view-any",
        "workflow:use-any",
        "workflow:edit-any",
        "workflow:manage-any",
        "integration:create",
        "integration:view-any",
        "integration:use-any",
        "integration:edit-any",
        "integration:manage-any",
        "skill:view-any",
        "skill:use-any",
        "skill:edit-any",
        "skill:manage-any",
        "hosted-application:view-any",
        "hosted-application:use-any",
        "hosted-application:edit-any",
        "hosted-application:manage-any",
        "guardrail:read",
        "guardrail:manage",
        "guardrail:manage-any",
        "trigger-setting:create",
        "trigger-setting:read",
        "trigger-setting:update",
        "trigger-setting:delete",
        "trigger-setting:manage-any",
        "project:read:cli-analytics",
        "project:read-spending",
        "project:update",
        "project:manage-repositories",
        "project:update:allowed-models",
        "project:delete",
        "project:transfer-ownership",
        "project:manage-members",
        "project:manage-model-overrides",
        "project:manage-any",
        "user:read",
        "project-budget:read",
        "project-budget:override-member",
        "budget-group:read",
        "budget-group:update",
        "activity-event:read-project",
        "analytics:read-project",
        "role:assign-project-admin",
        "assignment:read",
        "effective-permission:read-project",
    }
)


def test_default_member_admin_and_project_admin_hold_exactly_their_catalog_permissions():
    assert _held("default-member") == DEFAULT_MEMBER_PERMISSIONS
    assert _held("admin") == ADMIN_PERMISSIONS
    assert _held("project-admin") == PROJECT_ADMIN_PERMISSIONS


def test_sharing_sensitive_codes_have_the_class_their_name_gives():
    assert _codes_of_class(PermissionClass.ADMIN_SCOPE) == {
        code for code in CODES if code.endswith("-any") or code == "integration:manage-llm-key"
    }
    assert _codes_of_class(PermissionClass.CONVERSATION_ADMIN) == {
        code for code in CODES if code.startswith("conversation:admin-")
    }
    assert _codes_of_class(PermissionClass.OBJECT) == {
        code for code in CODES if code.split(":")[0] in OBJECT_RESOURCES and code.split(":")[1] in OBJECT_ACTIONS
    } | {"marketplace:publish"}


def test_the_shipped_revision_is_two():
    assert SHIPPED_REGISTRY.revision == 2


def test_the_shipped_admin_scope_any_permissions_carry_their_type_and_verb():
    expected = {
        ("assistant:view-any", ObjectType.ASSISTANT, Verb.VIEW),
        ("assistant:use-any", ObjectType.ASSISTANT, Verb.USE),
        ("assistant:edit-any", ObjectType.ASSISTANT, Verb.EDIT),
        ("assistant:manage-any", ObjectType.ASSISTANT, Verb.MANAGE),
        ("data-source:view-any", ObjectType.DATA_SOURCE, Verb.VIEW),
        ("data-source:use-any", ObjectType.DATA_SOURCE, Verb.USE),
        ("data-source:edit-any", ObjectType.DATA_SOURCE, Verb.EDIT),
        ("data-source:manage-any", ObjectType.DATA_SOURCE, Verb.MANAGE),
        ("workflow:view-any", ObjectType.WORKFLOW, Verb.VIEW),
        ("workflow:use-any", ObjectType.WORKFLOW, Verb.USE),
        ("workflow:edit-any", ObjectType.WORKFLOW, Verb.EDIT),
        ("workflow:manage-any", ObjectType.WORKFLOW, Verb.MANAGE),
        ("integration:view-any", ObjectType.INTEGRATION, Verb.VIEW),
        ("integration:use-any", ObjectType.INTEGRATION, Verb.USE),
        ("integration:edit-any", ObjectType.INTEGRATION, Verb.EDIT),
        ("integration:manage-any", ObjectType.INTEGRATION, Verb.MANAGE),
        ("skill:view-any", ObjectType.SKILL, Verb.VIEW),
        ("skill:use-any", ObjectType.SKILL, Verb.USE),
        ("skill:edit-any", ObjectType.SKILL, Verb.EDIT),
        ("skill:manage-any", ObjectType.SKILL, Verb.MANAGE),
        ("hosted-application:view-any", ObjectType.HOSTED_APPLICATION, Verb.VIEW),
        ("hosted-application:use-any", ObjectType.HOSTED_APPLICATION, Verb.USE),
        ("hosted-application:edit-any", ObjectType.HOSTED_APPLICATION, Verb.EDIT),
        ("hosted-application:manage-any", ObjectType.HOSTED_APPLICATION, Verb.MANAGE),
    }

    assert len(expected) == 24
    assert {(entry.code, entry.type, entry.verb) for entry in PERMISSIONS if entry.type is not None} == expected


def test_the_shipped_system_authorities_are_the_registry_sync_with_its_module_and_no_operation():
    assert SHIPPED_REGISTRY.system_authorities == (
        SystemAuthorityEntry("registry-sync", ("codemie_acs/service/registry/sync.py",)),
    )


def test_an_anonymous_permission_is_told_from_a_platform_permission_and_an_unknown_code():
    assert is_anonymous_permission("public:read") is True
    assert is_anonymous_permission("assistant:view") is False
    assert is_anonymous_permission("no:such-code") is False


def test_the_six_anonymous_operations_are_context_operations_with_no_target():
    anonymous = {
        entry.name
        for entry in SHIPPED_REGISTRY.operations
        if SHIPPED_REGISTRY.permission_classes[entry.permission_code] is PermissionClass.ANONYMOUS
    }

    assert anonymous == {
        "a2a.discover",
        "public.read",
        "public.sign-in",
        "public.invoke-webhook",
        "public.index-callback",
        "public.resolve-integration",
    }
    assert {name: SHIPPED_REGISTRY.context_targets.get(name) for name in anonymous} == dict.fromkeys(
        anonymous, TargetKind.NONE
    )


def test_a_system_authority_is_found_by_its_label():
    assert system_authority("registry-sync") is SHIPPED_REGISTRY.system_authorities[0]
    assert system_authority("no-such-label") is None
