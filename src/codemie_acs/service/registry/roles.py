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

from typing import Final

from codemie_acs.service.registry.entries import RoleEntry

BASELINE: Final = "baseline"
DEFAULT_MEMBER: Final = "default-member"
ADMIN: Final = "admin"
MAINTAINER: Final = "maintainer"
PROJECT_ADMIN: Final = "project-admin"
LEGACY_AUDITOR: Final = "legacy-auditor"
ACCESS_AUDITOR: Final = "access-auditor"
PROVISIONING_READ_PROJECTS: Final = "provisioning-read-projects"
PROVISIONING_MANAGE_PROJECTS: Final = "provisioning-manage-projects"
PROVISIONING_MANAGE_BUDGETS: Final = "provisioning-manage-budgets"
IDP_SYNC: Final = "idp-sync"
ADMIN_AND_MAINTAINER: Final = (ADMIN, MAINTAINER)

ROLES: Final[tuple[RoleEntry, ...]] = (
    RoleEntry(BASELINE, "Baseline"),
    RoleEntry(DEFAULT_MEMBER, "Default member", assign_permission_code="role:assign-default-member"),
    RoleEntry(ADMIN, "Admin", assign_permission_code="role:assign-admin"),
    RoleEntry(MAINTAINER, "Maintainer", assign_permission_code="role:assign-maintainer"),
    RoleEntry(PROJECT_ADMIN, "Project Admin", assign_permission_code="role:assign-project-admin"),
    RoleEntry(LEGACY_AUDITOR, "Legacy Auditor", assign_permission_code="role:assign-legacy-auditor"),
    RoleEntry(ACCESS_AUDITOR, "Access Auditor", assign_permission_code="role:assign-access-auditor"),
    RoleEntry(PROVISIONING_READ_PROJECTS, "Provisioning: read projects", confined=True),
    RoleEntry(PROVISIONING_MANAGE_PROJECTS, "Provisioning: manage projects", confined=True),
    RoleEntry(PROVISIONING_MANAGE_BUDGETS, "Provisioning: manage budgets", confined=True),
    RoleEntry(IDP_SYNC, "IdP sync", confined=True),
)
