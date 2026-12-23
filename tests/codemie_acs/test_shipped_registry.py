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

from codemie.configs.provisioning_clients_config import ProvisioningPermission
from codemie_acs.legacy.capabilities import AUTHOR_MCP_CODES, CREATE_LLM_KEY_CODE, TUNE_CODE
from codemie_acs.service.registry import is_anonymous_permission, system_authority
from codemie_acs.service.registry.entries import SystemAuthorityEntry
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import PermissionClass, TargetKind
from tests.codemie_acs.registry_snapshot import SNAPSHOT_PATH, snapshot_text

PERMISSIONS = SHIPPED_REGISTRY.permissions
CODES = [entry.code for entry in PERMISSIONS]


def test_the_snapshot_shows_every_synced_row_of_the_shipped_registry():
    assert SNAPSHOT_PATH.read_text() == snapshot_text(
        SHIPPED_REGISTRY
    ), "run tests/codemie_acs/registry_snapshot.py and review the diff"


def test_only_field_level_codes_have_a_parent_and_the_parent_is_present():
    for entry in PERMISSIONS:
        if entry.code.count(":") == 2:
            assert entry.parent_code == entry.code.rsplit(":", 1)[0]
            assert entry.parent_code in CODES
        else:
            assert entry.parent_code is None


def test_resources_are_the_distinct_resources_of_the_permissions():
    assert {code.split(":", 1)[0] for code in CODES} == set(SHIPPED_REGISTRY.resources)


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


ROLES = SHIPPED_REGISTRY.roles
CONFINED_ROLES = {
    "provisioning-read-projects",
    "provisioning-manage-projects",
    "provisioning-manage-budgets",
    "idp-sync",
}


def _holders(permission_code: str) -> set[str]:
    return {entry.role_code for entry in SHIPPED_REGISTRY.role_permissions if entry.permission_code == permission_code}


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


def test_auditors_hold_only_read_permissions():
    for role in ("legacy-auditor", "access-auditor"):
        assert all(code.split(":", 1)[1].startswith(AUDITOR_ACTIONS) for code in _held(role))


def test_maintainer_holds_every_admin_permission():
    assert _held("admin") <= _held("maintainer")


def test_sharing_bypass_permissions_are_held_only_by_admin_roles():
    admin_scope = _codes_of_class(PermissionClass.ADMIN_SCOPE)
    conversation_admin = _codes_of_class(PermissionClass.CONVERSATION_ADMIN)

    for code in admin_scope:
        assert _holders(code) <= {"admin", "maintainer", "project-admin"}, code
    for code in conversation_admin | {"marketplace:review"}:
        assert _holders(code) == {"admin", "maintainer"}, code
    for role in ("baseline", "default-member", "legacy-auditor", "access-auditor"):
        assert _held(role).isdisjoint(admin_scope | conversation_admin | {"marketplace:review"}), role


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


def test_the_shipped_system_authorities_are_the_registry_sync_and_the_acs_jobs_with_their_modules_and_no_operation():
    assert SHIPPED_REGISTRY.system_authorities == (
        SystemAuthorityEntry("registry-sync", ("codemie_acs/service/registry/sync.py",)),
        SystemAuthorityEntry("acs-jobs", ("codemie_acs/service/background_jobs.py",)),
    )


def test_an_anonymous_permission_is_told_from_a_platform_permission_and_an_unknown_code():
    assert is_anonymous_permission("public:read") is True
    assert is_anonymous_permission("assistant:view") is False
    assert is_anonymous_permission("no:such-code") is False


def test_an_anonymous_operation_is_a_context_operation_with_no_target():
    anonymous = [
        entry.name
        for entry in SHIPPED_REGISTRY.operations
        if SHIPPED_REGISTRY.permission_classes[entry.permission_code] is PermissionClass.ANONYMOUS
    ]

    assert {SHIPPED_REGISTRY.context_targets.get(name) for name in anonymous} == {TargetKind.NONE}


def test_a_system_authority_is_found_by_its_label():
    assert system_authority("registry-sync") is SHIPPED_REGISTRY.system_authorities[0]
    assert system_authority("no-such-label") is None


def test_every_translated_capability_code_is_shipped():
    assert {*AUTHOR_MCP_CODES, TUNE_CODE, CREATE_LLM_KEY_CODE} <= set(CODES)


def test_no_retirement_names_a_provisioning_permission():
    retired = {entry.code for entry in SHIPPED_REGISTRY.retirements}

    assert retired.isdisjoint(ProvisioningPermission)
