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
from typing import TYPE_CHECKING, Final

from codemie.rest_api.security.user import User
from codemie_acs.service.decision import HeldPermissions
from codemie_acs.service.registry import role_permission_codes, shipped_registry
from codemie_acs.service.registry.roles import (
    ADMIN,
    ADMIN_AND_MAINTAINER,
    BASELINE,
    DEFAULT_MEMBER,
    IDP_SYNC,
    LEGACY_AUDITOR,
    MAINTAINER,
    PROJECT_ADMIN,
)
from codemie_acs.vocabulary import PermissionClass

if TYPE_CHECKING:
    from codemie.configs.provisioning_clients_config import ProvisioningClient

AUTHOR_MCP_CODES: Final = frozenset({"assistant:author-mcp", "workflow:author-mcp", "skill:author-mcp"})
TUNE_CODE: Final = "usage-attribution:tune"
CREATE_LLM_KEY_CODE: Final = "personal-integration:create-llm-key"
MCP_SERVERS_DISABLED_COMPONENT: Final = "mcpCustomServersDisabled"
TUNING_ROLES: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {"admin": ADMIN_AND_MAINTAINER, "maintainer": (MAINTAINER,), "auditor": (LEGACY_AUDITOR,)}
)


def held_permissions(user: User, project_name: str | None) -> HeldPermissions:
    from codemie.configs.customer_config import customer_config
    from codemie.configs.provisioning_clients_config import provisioning_clients_config
    from codemie.rest_api.routers.user_settings import PERSONAL_LITELLM_FEATURE
    from codemie.rest_api.security.idp_sync_access import is_idp_sync_account
    from codemie.service.usage_attribution.handler import load_defaults

    confined = _confined_roles(provisioning_clients_config.find_client(user.id), is_idp_sync_account(user))
    roles = confined if confined is not None else _roles(user)
    translated = _translated_codes(
        mcp_servers_disabled=customer_config.is_component_enabled(MCP_SERVERS_DISABLED_COMPONENT),
        personal_llm_keys=customer_config.is_feature_enabled(PERSONAL_LITELLM_FEATURE),
        tuning=load_defaults().values.get("tuning") or {},
    )
    return _held(roles, translated, user.admin_project_names, project_name)


def _roles(user: User) -> frozenset[str]:
    roles = {BASELINE, DEFAULT_MEMBER}
    roles.update(role for flag, role in ((user.is_admin, ADMIN), (user.is_maintainer, MAINTAINER)) if flag)
    if user.is_auditor:
        roles.add(LEGACY_AUDITOR)
    if user.admin_project_names:
        roles.add(PROJECT_ADMIN)
    return frozenset(roles)


def _confined_roles(client: ProvisioningClient | None, is_sync_account: bool) -> frozenset[str] | None:
    if client is None and not is_sync_account:
        return None
    roles = {IDP_SYNC} if is_sync_account else set()
    if client is not None:
        roles.update(_confined_role(permission.value) for permission in client.permissions)
    return frozenset(roles)


def _confined_role(permission_code: str) -> str:
    return next(
        role.code
        for role in shipped_registry().roles
        if role.confined and permission_code in role_permission_codes(role.code)
    )


def _translated_codes(
    *, mcp_servers_disabled: bool, personal_llm_keys: bool, tuning: Mapping[str, object]
) -> Mapping[str, frozenset[str]]:
    by_role: dict[str, set[str]] = {}
    if not mcp_servers_disabled:
        by_role.setdefault(DEFAULT_MEMBER, set()).update(AUTHOR_MCP_CODES)
    if personal_llm_keys:
        by_role.setdefault(DEFAULT_MEMBER, set()).add(CREATE_LLM_KEY_CODE)
    if tuning.get("enabled"):
        for name in set(tuning.get("roles") or []):
            for role in TUNING_ROLES.get(name, ()):
                by_role.setdefault(role, set()).add(TUNE_CODE)
    return {role: frozenset(codes) for role, codes in by_role.items()}


def _held(
    roles: frozenset[str], translated: Mapping[str, frozenset[str]], admin_projects: list[str], project_name: str | None
) -> HeldPermissions:
    platform: set[str] = set()
    for role in roles - {PROJECT_ADMIN}:
        platform |= role_permission_codes(role) | translated.get(role, frozenset())
    if PROJECT_ADMIN not in roles:
        return HeldPermissions(frozenset(platform), {})
    project_codes = {
        code
        for code in role_permission_codes(PROJECT_ADMIN)
        if shipped_registry().permission_classes[code] is not PermissionClass.PLATFORM
    }
    names = frozenset(admin_projects)
    permissions = platform | project_codes if project_name in names else platform
    scoped = dict.fromkeys(project_codes - platform, names)
    return HeldPermissions(frozenset(permissions), scoped)
